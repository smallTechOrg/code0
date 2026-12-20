"""The build session driver (spec/agent.md §4.5) — one worker process drives one build.

Phase 4 (slice 4B, B3 structural fix; spec/agent.md §4.9): the behaviour below is the Phases 1–3
worker's, unchanged; only **how it touches state** changed. The worker holds no database URL, no
storage credentials and no secrets — ``code0.db.engine``, ``code0.builds.queue``, ``code0.questions``
are never imported here. Everything goes through ``worker/api.py`` (the service's internal API, with
the per-build bridge token from the claim):

- the build itself → ``WorkerBuild`` from the claim (``retry`` = the hint & retry hand-over; the
  service cleared ``retry_pending`` when it handed it over);
- highlights → ``POST …/events`` (one batch per stream line, idempotency key
  ``<execution>:<run-uuid>:<n>`` — the uuid4 is drawn once per worker run, so two executions of the
  same build can never collide even when the OS reuses a pid for ``local:<pid>``; a
  batch that can't be delivered within the API's retry budget stays in memory, bounded at 1000,
  oldest ``progress``/``note`` dropped first, and is re-sent with the same keys);
- resume seeding → ``GET …/events?since=0``; ``state.json`` values → ``GET …/state``;
- session id → ``POST …/session``; near-limit warnings → ``POST …/claude-status``;
- pause / resume / succeed / fail / cancel → ``POST …/transition`` (the rules live in
  ``builds/worker_ops.py``);
- liveness + cancel → ``POST …/heartbeat`` every 5 s (``{status, cancel_requested}``);
- storage → ``ServiceBucket`` (short-lived signed URLs for ``builds/<id>/`` keys only);
- Claude credentials → ``cli.child_env(tenant, credential_env=claim.claude_env)``.

**Phase 5 (H5, slice 5G — §4.9 "Non-blocking I/O"):** the CLI's stdout reader (``_on_line``) never
waits on the network. Highlights, the session id and Claude-status signals go to ``worker/sender.py``'s
thread (bounded buffer, latest-wins slots, 10 s per-call budget, back-off); a checkpoint (commit, or
every 120 s) is submitted to ``worker/uploader.py``'s latest-wins thread with its ``state.json`` values
captured at submit, and registered with ``POST …/checkpoint {head}`` after the bundle upload. A
background checkpoint that failed 3× is raised on the next line / after the turn → ``storage_error``.
Before every transition the main thread flushes the sender (≤ 300 s); before the final snapshot (which
runs synchronously after the CLI has exited) it drains the uploader (≤ 600 s; ≤ 30 s on a cancel, and
on the cancel / failure paths an upload still running after the drain is left alone and the final
snapshot skipped). A background checkpoint that already failed does not skip the final snapshot: it
is its own attempt.

A 401/409 from any call (the build ended server-side: its token is retired) stops the worker like a
cancel. A transition or heartbeat streak failing for longer than the API retry budget (5 min) stops
the CLI and exits 1 without touching the build — the service's watchdog then treats it as interrupted
and resumes it from the checkpoint (§4.6).

``BuildWorker(claim, api).run()``:

1. prepares the workspace (``workspace.prepare``; an iterate revision without a checkpoint of its own:
   ``worker.iterate.prepare_workspace`` from ``base.bundle``, §4.8) and starts the heartbeat thread;
2. runs ``claude -p`` (``cli.run_stream``) with ``build.md`` (an iterate revision:
   ``worker.iterate.render_prompt``) or ``resume_after_limit.md`` with ``--resume`` when the build
   already has a session id. **Resume from checkpoint** (§4.6): when storage holds a checkpoint
   (``state.json`` + ``repo.bundle``) the workspace is rebuilt from the bundle, the session transcript
   snapshot is restored under the new cwd's project dir, a ``resumed`` "Resumed from checkpoint"
   highlight is written, the highlight extractor is seeded from the build's events, and the CLI runs
   ``--resume <session_id>`` with ``resume_from_checkpoint.md`` — or, without a usable snapshot, a
   fresh session with the build prompt + ``resume_from_checkpoint.md`` (once more as a fresh session
   if ``--resume`` dies before its ``init``); every stream line goes verbatim to storage, into the
   readable output tail, through ``limits.detect`` and the highlight ``Extractor``; each highlight
   becomes an event, a ``commit`` highlight triggers a checkpoint;
   **Hint & retry** (§4.7): a claim carrying ``retry`` restores the checkpoint (or reuses / starts an
   empty workspace when the build failed before its first commit), writes ``resumed`` "Retrying with
   your hint" and runs — CLI call kind ``retry`` — ``--resume <session_id>`` with
   ``retry_with_hint.md`` for a session-level failure kind with a usable transcript, else a fresh
   session with the build prompt followed by ``retry_with_hint.md``;
3. acts on the outcome:
   - usage limit → ``pause_and_exit`` (Phase 5, §4.10): transition ``paused`` (server: status,
     ``paused`` highlight, tenant Claude status limited; answer ``exit: true``), save the uncommitted
     work as ``refs/code0/wip`` (``worker/wip.py``), final checkpoint (bundle incl. the wip ref,
     session snapshot, ``state.json``), flush the log and events, transition ``parked`` and return
     ``"parked"`` — the process exits 0 without ``/finished``. More than 24 h paused in total (the
     answer's budget can't cover the pause) → ``usage_limit_stuck``. The dispatcher later starts a
     new worker whose claim says ``after_limit``: the §4.6 restore, ``wip.restore``, then
     ``--resume`` with ``resume_after_limit.md`` (no transcript: build prompt + it);
   - transient (overloaded/5xx) → up to 3 retries after 2, 4, 8 min, then ``transient_exhausted``;
   - success → ``manifest.check`` → snapshot → ``demos.launcher.verify_snapshot`` (reading the bundle
     back through the grants); on a problem up to 2 repair resumes with ``repair_demo.md``, then
     ``no_manifest`` / ``demo_boot_failed``; ok → transition ``succeeded``;
   - anything else → ``failures.classify`` → transition ``failed`` with the sentence + output tail.

Cancel: ``run_stream`` terminates the CLI's process group, the snapshot so far is kept and the build is
marked ``cancelled``. SIGTERM (the server stopping the worker) raises ``WorkerTerminated`` in the main
thread: the CLI group is killed by ``run_stream`` and — unless a cancel was requested — the server
records the outcome.
"""

from __future__ import annotations

import shutil
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from code0 import prompts
from code0.claude import cli, limits, onboarding
from code0.config import Settings, get_settings
from code0.db.models import SLOT_STATUSES, TERMINAL_STATUSES, EventKind, FailureKind, utcnow
from code0.demos import manifest
from code0.logging import get_logger
from code0.storage import Storage, StorageError, get_storage
from code0.usertext import HINT_MAX, clean_hint, strip_user_tags
from code0.worker import checkpoint, claude_session, failures, wip, workspace
from code0.worker import iterate as worker_iterate
from code0.worker.api import (ApiError, ApiGone, ApiUnavailable, Claim, RetryInfo, WorkerApi,
                              WorkerBuild, current_execution)
from code0.worker.checkpoint import Checkpointer
from code0.worker.highlights import Extractor, Highlight
from code0.worker.sender import FLUSH_BUDGET_S, PENDING_EVENTS_MAX, EventSender  # noqa: F401
from code0.worker.uploader import DRAIN_S, LatestWinsUploader

log = get_logger("code0.worker")

HEARTBEAT_S = 5.0                 # spec/api.md: heartbeat every 5 s (cancel latency ≤ 5 s)
CANCEL_POLL_S = 2.0
PAUSE_GRACE_S = 60.0
TRANSIENT_BASE_S = 60.0
MAX_TRANSIENT = 3
MAX_REPAIRS = 2
FINAL_FLUSH_S = 30.0              # what the worker still tries to deliver on its way out
REGISTER_BUDGET_S = 60.0          # POST …/checkpoint from the uploader thread (5G)
CANCEL_DRAIN_S = 30.0             # a cancel waits at most this long for in-flight uploads (5G)

SCOPE_RULES = {
    "phase1": "Then STOP: end the session after Phase 1 is committed and its gate is green.",
    "full": "Treat each phase as approved and continue until every roadmap phase is done.",
}

__all__ = ["BuildWorker", "WorkerTerminated", "RetryInfo", "retry_info", "render_build_prompt",
           "render_retry_prompt", "resume_label"]


class WorkerTerminated(BaseException):
    """SIGTERM/SIGINT reached the worker (raised from the signal handler in the main thread)."""


class _Stop(Exception):
    """Cancel requested (or the build was ended by the server) while the worker was waiting."""


class _Ended(Exception):
    """The service answered 401/409: the build ended server-side (its token is retired)."""


class _Lost(Exception):
    """The service has been unreachable for longer than the retry budget: exit 1, touch nothing."""


@dataclass
class Resume:
    """What the restore found: the session to ``--resume`` (None → fresh session) + the commit log."""
    session_id: str | None
    commits: str


@dataclass
class Plan:
    """How the first CLI call of this worker run goes, and what a fresh (re)start sends."""
    prompt: str
    kind: str
    resume_id: str | None
    initial: str                   # prompt of a fresh session (fallback / restart after a limit)
    fresh_fallback: bool = False   # `--resume` dying before its init → one fresh session
    fallback_kind: str = "build"
    fallback_from: str = "checkpoint"


@dataclass
class Outcome:
    kind: str                      # success | usage_limit | transient | error | stopped
    result: cli.StreamResult
    signal: limits.LimitSignal | None = None


def render_build_prompt(build: Any, settings: Settings | None = None) -> str:
    """Harness selector line (slash / skillfile) + the rendered ``build.md`` (spec/agent.md §4.3–4.4)."""
    settings = settings or get_settings()
    body = prompts.render(
        "build", build_id=build.id, scope=build.scope, title=build.title or "Untitled MVP",
        brief=(build.brief or getattr(build, "idea", None) or "").strip(),
        phase1_path=(build.phase1_path or "").strip() or "(see brief)",
        assumptions=workspace.format_assumptions(build.assumptions),
        scope_rule=SCOPE_RULES.get(build.scope, SCOPE_RULES["phase1"]))
    return f"{cli.harness_first_line(settings)}\n{body}"


def retry_info(build: Any) -> RetryInfo | None:
    """The pending retry of a build row (``retry_pending`` + the newest ``hints`` entry) — the same
    rule the service applies when it hands the retry over in the claim (``builds/worker_ops.claim``)."""
    if not getattr(build, "retry_pending", False):
        return None
    entries = [h for h in getattr(build, "hints", None) or [] if isinstance(h, dict)]
    last = entries[-1] if entries else {}
    return RetryInfo(attempt=int(build.retry_count or len(entries) or 1),
                     hint=str(last.get("hint") or ""), failure_kind=last.get("failure_kind"),
                     failure_reason=last.get("failure_reason"))


def render_retry_prompt(build_id: str, retry: RetryInfo, commits: str) -> str:
    """``retry_with_hint.md``: the hint goes inside ``<user_text>`` — tags stripped, ≤ 2000 chars,
    newlines kept (spec/agent.md §4.7). The failure reason and the commit subjects come from the
    agent's own output / the repo, so they get the same tag strip: the rendered prompt always holds
    exactly one ``<user_text>`` and one ``</user_text>``."""
    hint = clean_hint(retry.hint)[:HINT_MAX] or "(no hint)"
    kind = strip_user_tags(str(retry.failure_kind or "")).strip() or "unknown"
    reason = " ".join(strip_user_tags(str(retry.failure_reason or "")).split()).rstrip(".") \
        or "no reason recorded"
    commits = strip_user_tags(str(commits or ""))
    return prompts.render("retry_with_hint", build_id=build_id, attempt=retry.attempt,
                          failure_kind=kind, failure_reason=reason, hint=hint, commits=commits)


def resume_label(paused_until: datetime, tz: str | None) -> str:
    try:
        zone = ZoneInfo(tz) if tz else None
    except (ZoneInfoNotFoundError, ValueError):
        zone = None
    local = paused_until.astimezone(zone) if zone else paused_until.astimezone()
    return f"{local:%H:%M}"


def _iso(dt: datetime | None) -> str | None:
    return dt.astimezone(UTC).isoformat() if dt is not None else None


def _count(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _trailing_untimed_pauses(seen: list[dict[str, Any]]) -> int:
    """Usage-limit pauses without a parsable reset (§7 shape 4) in a row at the end of the build's
    ``paused`` events — the next such pause waits 30 min doubled that many times (≤ 5 h)."""
    n = 0
    for e in reversed([e for e in seen if e.get("kind") == EventKind.paused.value]):
        if (e.get("detail") or {}).get("shape") != 4:
            break
        n += 1
    return n


def worker_settings(settings: Settings, claim: Claim) -> Settings:
    """The worker's settings with the service's per-build config from the claim applied (the build's
    effective needs-you timeout, model, harness mode, active-time cap, the bridge's API URL)."""
    cfg = claim.config
    update: dict[str, Any] = {}
    if cfg.answer_timeout_min is not None:
        update["answer_timeout_min"] = float(cfg.answer_timeout_min)
    if cfg.build_model is not None:
        update["build_model"] = cfg.build_model
    if cfg.build_effort in ("", "low", "medium", "high", "xhigh", "max"):
        update["build_effort"] = cfg.build_effort
    if cfg.harness_mode in ("slash", "skillfile"):
        update["harness_mode"] = cfg.harness_mode
    if cfg.build_max_hours is not None:
        update["build_max_hours"] = float(cfg.build_max_hours)
    if cfg.internal_url:
        update["internal_url"] = cfg.internal_url
    return settings.model_copy(update=update) if update else settings


class BuildWorker:
    def __init__(self, claim: Claim, api: WorkerApi, *, settings: Settings | None = None,
                 storage: Storage | None = None,
                 verify: Callable[[str, Storage], Any] | None = None,
                 wait: Callable[[float], bool] | None = None):
        self.claim = claim
        self.api = api
        self.build: WorkerBuild = claim.build
        self.build_id = claim.build.id
        self.token = claim.token
        self.settings = worker_settings(settings or get_settings(), claim)
        self.storage = storage or get_storage()
        if verify is None:
            from code0.demos import launcher

            verify = launcher.verify_snapshot
        self.verify = verify
        self.wait = wait or self._wait
        self.tail = failures.OutputTail()
        self.extractor = Extractor()
        self.tenant = claim.build.tenant
        self.execution = current_execution()
        # Per-run random part of every idempotency key (``local:<pid>`` alone repeats on pid reuse).
        self._idem_prefix = f"{self.execution}:{uuid.uuid4().hex}"
        self.ws = None
        self.checkpointer: Checkpointer | None = None
        self.session_id: str | None = None
        self._cancel = threading.Event()
        self._ended = threading.Event()   # build reached a terminal status (server side)
        self._lost = threading.Event()    # the service unreachable past the retry budget
        self._hb_stop = threading.Event()
        self._hb: threading.Thread | None = None
        self._limit: limits.LimitSignal | None = None
        self._transient: limits.LimitSignal | None = None
        self._log_failures = 0
        self._repairs = 0
        self._transients = 0
        self._limit_fallbacks = 0          # shape-4 limits in a row (seeded on an after_limit start)
        self._parked = False               # H3: the worker parked the build and is exiting
        self._resume_attempts = 0
        self._idem_n = 0
        self._stage: str | None = None     # the latest stage this run posted (state.json, 5G)
        # Phase 5 (H5, §4.9): the stdout reader never waits on the network — events, session id and
        # Claude status go through the sender thread, checkpoints through the uploader thread.
        self.sender = EventSender(api, self.build_id, on_gone=self._ended.set)
        self.uploader = LatestWinsUploader(f"uploader-{self.build_id}")

    # ---- public -------------------------------------------------------------------------------
    def run(self) -> str:
        """Drive the build to an outcome; returns the build's final status (or what stopped us:
        ``terminated``, ``lost``)."""
        b = self.build
        if b.status not in {s.value for s in SLOT_STATUSES}:
            log.warning("worker_build_not_active", extra={"build_id": self.build_id,
                                                          "status": b.status})
            return b.status
        self.session_id = b.claude_session_id
        self._resume_attempts = b.resume_attempts or 0
        self._start_heartbeat()
        try:
            try:
                return self._drive()
            except _Lost:
                log.error("worker_lost_service", extra={"build_id": self.build_id})
                return "lost"
            except _Ended:
                return self._final_status()
        finally:
            if not (self._ended.is_set() or self._lost.is_set() or self._parked):
                self._flush_log()
                self._flush_events(budget_s=FINAL_FLUSH_S)
            self.uploader.close()
            self.sender.close()
            self._hb_stop.set()
            if self._hb is not None:
                self._hb.join(timeout=5)

    def _drive(self) -> str:
        b = self.build
        try:
            if not self.token:
                log.error("worker_no_token", extra={"build_id": self.build_id})
                return self._fail(FailureKind.internal)
            if b.retry is not None:
                plan = self._retry_start(b.retry)
            elif b.after_limit:
                plan = self._after_limit_start()
            else:
                resume = self._restore()
                if resume is None:
                    self.ws = self._fresh_workspace()
                plan = self._plan(resume)
            # A restore may have replaced ~/.claude / HOME content: make sure the CLI's global config
            # exists before the first CLI call (never overwriting one; spec/architecture.md → Deploy).
            self._ensure_onboarded()
            self.extractor.workspace = self.ws
            self.checkpointer = Checkpointer(self.ws, self.build_id, self.storage, self._state,
                                             on_bundle=self._register_checkpoint)
            return self._loop(plan)
        except _Stop:
            return self._stopped()
        except WorkerTerminated:
            log.warning("worker_terminated", extra={"build_id": self.build_id})
            try:
                self._poll()
            except ApiError:
                pass
            if self._cancel.is_set():
                return self._stopped()
            return "terminated"
        except ApiGone:
            raise _Ended from None
        except ApiUnavailable:
            raise _Lost from None
        except StorageError:
            if self._lost.is_set():
                raise _Lost from None
            log.error("worker_storage_error", extra={"build_id": self.build_id}, exc_info=True)
            return self._fail(FailureKind.storage_error, snapshot=False)
        except (_Ended, _Lost):
            raise
        except Exception:  # noqa: BLE001 — any bug ends as a plain `internal` failure
            log.error("worker_internal_error", extra={"build_id": self.build_id}, exc_info=True)
            return self._fail(FailureKind.internal)

    # ---- workspace / prompts -------------------------------------------------------------------
    @property
    def _iterating(self) -> bool:
        return bool(self.build.parent_build_id)

    @property
    def _fresh_kind(self) -> str:
        return "iterate" if self._iterating else "build"

    def _fresh_workspace(self):
        """No checkpoint of its own: an iterate revision starts from its ``base.bundle`` (4D seam),
        anything else from an empty repo."""
        if self._iterating:
            return worker_iterate.prepare_workspace(self.build, self.token, self.settings, self.storage)
        return workspace.prepare(self.build, self.token, self.settings)

    def _initial_prompt(self) -> str:
        if self._iterating:
            return worker_iterate.render_prompt(self.build, self.settings)
        return render_build_prompt(self.build, self.settings)

    def _seed_extractor(self) -> list[dict[str, Any]]:
        seen = self.api.events_since(0)
        self.extractor = Extractor(resuming=True, workspace=self.ws)
        self.extractor.seed(seen)
        self.extractor.quiet_next_init = True
        self.extractor.resume_reason = "Resumed"
        return seen

    # ---- resume from checkpoint (spec/agent.md §4.6) ------------------------------------------------
    def _restore(self) -> Resume | None:
        """Checkpoint in storage → fresh workspace from the bundle + session snapshot; None otherwise."""
        state = checkpoint.load_state(self.storage, self.build_id)
        if state is None:
            return None
        ws = workspace.workspace_dir(self.build_id, self.settings)
        checkpoint.restore_repo(ws, self.storage, self.build_id)
        self.ws = workspace.prepare(self.build, self.token, self.settings)
        sid = state.get("claude_session_id") or self.build.claude_session_id
        session_ok = checkpoint.restore_session(self.ws, self.storage, self.build_id, sid)
        commits = checkpoint.commit_log(self.ws)
        self._seed_extractor()
        n_commits = len([ln for ln in commits.splitlines() if ln and not ln.startswith("(")])
        self._append(Highlight("resumed", "Resumed from checkpoint",
                               {"from": "checkpoint", "session": session_ok, "commits": n_commits,
                                "attempt": self._resume_attempts}))
        log.info("worker_resumed", extra={"build_id": self.build_id, "session": session_ok,
                                          "commits": n_commits})
        return Resume(sid if session_ok else None, commits)

    # ---- hint & retry (spec/agent.md §4.7) ----------------------------------------------------------
    def _retry_start(self, retry: RetryInfo) -> Plan:
        """Workspace + session for a retried build (the service cleared ``retry_pending`` at the claim).

        Workspace: checkpoint bundle → the §4.6 restore; no bundle (failed before the first commit) →
        the existing local workspace if it is a git repo, else an empty one (an iterate revision: its
        ``base.bundle``). Session: a session-level failure kind with a usable transcript →
        ``--resume <session_id>`` with ``retry_with_hint.md``; otherwise a fresh session with the
        build prompt followed by it."""
        state = checkpoint.read_state(self.storage, self.build_id) or {}
        ws = workspace.workspace_dir(self.build_id, self.settings)
        bundled = checkpoint.load_state(self.storage, self.build_id) is not None
        if bundled:
            checkpoint.restore_repo(ws, self.storage, self.build_id)
        elif ws.exists() and not (ws / ".git").is_dir():
            shutil.rmtree(ws)
        if not bundled and self._iterating and not (ws / ".git").is_dir():
            self.ws = self._fresh_workspace()
        else:
            self.ws = workspace.prepare(self.build, self.token, self.settings)
        sid = state.get("claude_session_id") or self.build.claude_session_id
        session_ok = False
        if failures.is_session_level(retry.failure_kind) and claude_session.valid_session_id(sid):
            session_ok = checkpoint.restore_session(self.ws, self.storage, self.build_id, sid) \
                or claude_session.find_transcript(sid, self.ws) is not None
        commits = checkpoint.commit_log(self.ws)
        self._seed_extractor()
        self._resume_attempts = 0
        n_commits = len([ln for ln in commits.splitlines() if ln and not ln.startswith("(")])
        self._append(Highlight("resumed", "Retrying with your hint",
                               {"from": "retry", "retry": retry.attempt, "session": session_ok,
                                "commits": n_commits}))
        log.info("worker_retry", extra={"build_id": self.build_id, "attempt": retry.attempt,
                                        "session": session_ok, "commits": n_commits,
                                        "restored": bundled, "failure_kind": retry.failure_kind})
        context = render_retry_prompt(self.build_id, retry, commits)
        initial = f"{self._initial_prompt()}\n\n{context}"
        if session_ok:
            return Plan(context, "retry", sid, initial, fresh_fallback=True, fallback_kind="retry",
                        fallback_from="retry")
        return Plan(initial, "retry", None, initial, fallback_kind="retry", fallback_from="retry")

    # ---- main loop (spec/agent.md §4.5) -----------------------------------------------------------
    def _plan(self, resume: Resume | None) -> Plan:
        initial = self._initial_prompt()
        kind = self._fresh_kind
        if resume is not None:
            context = prompts.render("resume_from_checkpoint", build_id=self.build_id,
                                     commits=resume.commits)
            initial = f"{initial}\n\n{context}"  # a restart (no session) carries the resume context
            if resume.session_id:
                return Plan(context, "resume", resume.session_id, initial, fresh_fallback=True,
                            fallback_kind=kind)
            return Plan(initial, kind, None, initial, fallback_kind=kind)
        if self.session_id:
            self.extractor = Extractor(resuming=True, workspace=self.ws)
            return Plan(prompts.render("resume_after_limit"), "resume", self.session_id, initial,
                        fallback_kind=kind)
        return Plan(initial, kind, None, initial, fallback_kind=kind)

    def _loop(self, plan: Plan) -> str:
        prompt, kind, resume_id, initial = plan.prompt, plan.kind, plan.resume_id, plan.initial
        fresh_fallback = plan.fresh_fallback
        repairs, transient, fallbacks = self._repairs, self._transients, self._limit_fallbacks
        while True:
            out = self._session(prompt, resume_id, kind)
            if fresh_fallback:
                fresh_fallback = False
                if out.kind == "error" and not out.result.init_event:
                    # `--resume` could not load the restored session: start fresh on the restored repo
                    log.warning("resume_session_unusable", extra={"build_id": self.build_id,
                                                                  "from": plan.fallback_from})
                    self._append(Highlight("note", "Couldn't reopen the Claude session — "
                                                   "continuing in a new one",
                                           {"from": plan.fallback_from}))
                    resume_id, prompt, kind = None, initial, plan.fallback_kind
                    continue
            resume_id = out.result.session_id or self.session_id or resume_id
            if out.kind == "stopped":
                return self._stopped()
            if out.kind == "usage_limit":
                assert out.signal is not None
                return self.pause_and_exit(out.signal, fallbacks)
            if out.kind == "transient":
                if transient >= MAX_TRANSIENT:
                    return self._fail(FailureKind.transient_exhausted)
                transient += 1
                self._transients = transient
                delay = TRANSIENT_BASE_S * 2 ** transient
                self._append(Highlight("note", f"Claude's service is busy — retrying in "
                                               f"{max(1, round(delay / 60))} min",
                                       {"retry": transient}))
                if self.wait(delay):
                    raise _Stop
                self.extractor.resume_reason = "Resumed after a Claude service error"
                prompt, kind = self._resume_or_restart(resume_id, initial)
                continue
            if out.kind == "success":
                summary = failures.done_line(str(out.result.result_event.get("result") or ""))
                problem = manifest.check(self.ws)
                is_manifest, log_tail = problem is not None, ""
                if problem is None:
                    self._final_checkpoint(force=True)
                    v = self.verify(self.build_id, self.storage)
                    if v.ok:
                        return self._succeed(summary)
                    problem, log_tail = v.reason or "the demo check failed", v.log_tail or ""
                if repairs < MAX_REPAIRS and resume_id:
                    repairs += 1
                    self._repairs = repairs
                    self._append(Highlight("note", f"Demo check failed — asking the agent to fix it "
                                                   f"({repairs} of {MAX_REPAIRS})",
                                           {"repair": repairs}))
                    self.extractor.resume_reason = "Resumed to fix the demo"
                    prompt = prompts.render("repair_demo", reason=problem, log_tail=log_tail or "(none)",
                                            build_id=self.build_id)
                    kind = "repair"
                    continue
                extra = f"--- demo check ---\n{problem}\n{log_tail}".rstrip()
                return self._fail(FailureKind.no_manifest if is_manifest else
                                  FailureKind.demo_boot_failed, extra_tail=extra)
            failure = failures.classify(out.result)
            return self._fail(failure.kind, reason=failure.reason,
                              extra_tail=out.result.stderr_tail)

    def _resume_or_restart(self, resume_id: str | None, initial: str) -> tuple[str, str]:
        if resume_id:
            return prompts.render("resume_after_limit"), "resume"
        return initial, self._fresh_kind  # the session never started: run the original prompt again

    def _child_env(self) -> dict[str, str]:
        return cli.child_env(self.tenant, self.settings, credential_env=self.claim.claude_env)

    def _ensure_onboarded(self) -> None:
        onboarding.ensure_onboarded(self._child_env())

    def _session(self, prompt: str, resume_id: str | None, kind: str) -> Outcome:
        self._limit = self._transient = None
        argv = cli.build_argv(workspace.mcp_config_path(self.ws), self.settings, resume_id=resume_id)
        env = self._child_env()
        onboarding.ensure_onboarded(env)
        result = cli.run_stream(prompt, argv=argv, cwd=self.ws, env=env, kind=kind,
                                on_line=self._on_line, should_cancel=self._should_stop,
                                build_id=self.build_id)
        if result.session_id and result.session_id != self.session_id:
            self._save_session_id(result.session_id)
        if self._lost.is_set():
            raise _Lost
        if result.cancelled or self._should_stop():
            return Outcome("stopped", result)
        self.uploader.raise_if_failed()      # a background checkpoint failed 3× → storage_error (5G)
        if result.cli_missing:
            return Outcome("error", result)
        ev = result.result_event
        clean = bool(ev) and ev.get("subtype") == "success" and not ev.get("is_error") \
            and limits.detect(ev, tz=self.settings.tz) is None
        if self._limit is not None and not clean:
            return Outcome("usage_limit", result, self._limit)
        if clean:
            if failures.blocked_reason(str(ev.get("result") or "")) is not None:
                return Outcome("error", result)
            return Outcome("success", result)
        if self._transient is not None:
            return Outcome("transient", result, self._transient)
        return Outcome("error", result)

    # ---- per line (Phase 5, H5: never waits on the network) -------------------------------------------
    def _on_line(self, raw: str, ev: dict[str, Any] | None) -> None:
        if self.uploader.failed and not self._should_stop():
            self.uploader.raise_if_failed()  # surfaced here, on the main loop's next line (§4.9)
        try:
            self.storage.append_log(self.build_id, raw)
        except OSError:  # log append failure: logged, build continues (capability spec)
            self._log_failures += 1
            if self._log_failures in (1, 100):
                log.warning("stream_log_append_failed", extra={"build_id": self.build_id})
        self.tail.feed(raw, ev)
        if ev is None:
            return
        if ev.get("type") == "system" and ev.get("subtype") == "init" and ev.get("session_id") \
                and ev["session_id"] != self.session_id:
            self._save_session_id(ev["session_id"])
        sig = limits.detect(ev, tz=self.settings.tz)
        if sig is not None:
            if sig.kind == "limit":
                if self._limit is None or (self._limit.resets_at is None and sig.resets_at):
                    self._limit = sig
            elif sig.kind == "transient":
                self._transient = self._transient or sig
            else:
                self._claude_status(sig)
        highlights = self.extractor.feed(ev)
        if highlights:
            self._post(highlights)
        if any(h.kind == EventKind.commit for h in highlights):
            self._snapshot()  # after the commit's stage highlights, so state.json carries them
        if self.checkpointer is not None and self.checkpointer.due():
            self._snapshot()

    # ---- events through the sender thread (idempotent, buffered on outage) ---------------------------
    def _append(self, h: Highlight) -> None:
        self._post([h])

    def _post(self, highlights: list[Highlight]) -> None:
        """Hand the highlights to the sender (lock + append + signal; never the network)."""
        items: list[dict[str, Any]] = []
        stage = None
        for h in highlights:
            self._idem_n += 1
            items.append({"idem": f"{self._idem_prefix}:{self._idem_n}", "kind": str(h.kind),
                          "title": h.title, "detail": dict(h.detail or {})})
            if h.kind == EventKind.stage and (h.detail or {}).get("stage"):
                stage = h.detail["stage"]
        if stage:
            self._stage = stage
        self.sender.enqueue(items, stage)

    def _flush_events(self, budget_s: float = FLUSH_BUDGET_S) -> bool:
        """Deliver the buffered highlights now, on this thread (in order, same idem keys) — the main
        thread before a transition. An outage past ``budget_s`` keeps them buffered (False); a 401/409
        sets the "ended" flag (the next call then raises ``ApiGone``)."""
        return self.sender.flush(budget_s=budget_s)

    def _save_session_id(self, sid: str) -> None:
        self.session_id = sid            # state.json carries it too
        self.sender.set_session(sid)     # latest wins

    def _claude_status(self, sig: limits.LimitSignal) -> None:
        self.sender.claude_status({"state": "near_limit" if sig.kind == "near_limit" else "limited",
                                   "resets_at": _iso(sig.resets_at), "message": sig.message,
                                   "shape": sig.shape, "rate_limit_type": sig.rate_limit_type})

    def _state(self) -> dict[str, Any]:
        """``state.json`` values for a synchronous snapshot (main thread, the CLI has exited): flush the
        events so ``last_seq`` covers them, then read the build's row."""
        self._flush_events()
        row = self.api.state()
        return {"claude_session_id": self.session_id, "last_seq": row.get("last_seq"),
                "stage": row.get("stage"), "phase": self.extractor.state.phase,
                "resume_attempts": row.get("resume_attempts"),
                "repairs": self._repairs, "transient_retries": self._transients}

    def _captured_state(self) -> dict[str, Any]:
        """``state.json`` values captured on the reader thread when a checkpoint job is submitted (no
        network): ``last_seq`` is the service's seq from the sender's latest delivered batch."""
        return {"claude_session_id": self.session_id, "last_seq": self.sender.last_seq,
                "stage": self._stage or self.extractor.state.stage,
                "phase": self.extractor.state.phase, "resume_attempts": self._resume_attempts,
                "repairs": self._repairs, "transient_retries": self._transients}

    def _snapshot(self, force: bool = False) -> None:
        """While the CLI streams: a checkpoint job for the uploader (state captured now, returns at
        once; a pending older one is replaced)."""
        assert self.checkpointer is not None
        self.uploader.submit("checkpoint", self.checkpointer.job(self._captured_state(), force=force))

    def _final_checkpoint(self, *, force: bool = False, final: bool = False,
                          drain_s: float = DRAIN_S, skip_if_busy: bool = False) -> bool:
        """After the CLI has exited: drain the uploader (≤ ``drain_s``), then snapshot synchronously on
        the main thread — also when a background checkpoint already failed 3× (the final snapshot is
        its own attempt; the stored error was surfaced on the main loop). ``skip_if_busy``: an upload
        still running after the drain is left to finish on its own and no snapshot is taken (False)
        — the exit paths don't wait on it further. Raises ``StorageError`` after 3 failed writes."""
        assert self.checkpointer is not None
        drained = self.uploader.drain(drain_s)
        if not drained and skip_if_busy:
            log.warning("final_snapshot_skipped_uploader_busy",
                        extra={"build_id": self.build_id, "drain_s": drain_s})
            return False
        return self.checkpointer.snapshot(force=force, final=final)

    def _register_checkpoint(self, head: str) -> None:
        """After a bundle upload: ``POST …/checkpoint {head}`` (the service sets ``bundle_kind =
        'repo'``). Never fails the checkpoint: an outage is logged; 401/409 = the build ended."""
        try:
            self.api.checkpoint(head, budget_s=REGISTER_BUDGET_S)
        except ApiGone:
            self._ended.set()
        except ApiError as e:
            log.warning("checkpoint_register_failed", extra={"build_id": self.build_id,
                                                             "error": e.__class__.__name__})

    # ---- transitions through the API ---------------------------------------------------------------
    def _flush_log(self) -> None:
        try:  # stream lines buffer into chunks; make the tail durable while the token still works
            self.storage.flush_log(self.build_id)
        except OSError:
            log.warning("stream_log_flush_failed", extra={"build_id": self.build_id})

    def _transition(self, payload: dict[str, Any]) -> dict[str, Any]:
        if payload.get("to") in ("succeeded", "failed", "cancelled"):
            self._flush_log()   # a terminal transition retires the token: storage closes with it
        self._flush_events(budget_s=FLUSH_BUDGET_S)   # every buffered event lands before the transition
        try:
            return self.api.transition(payload)
        except ApiGone:
            raise _Ended from None
        except ApiUnavailable:
            raise _Lost from None

    def _final_status(self) -> str:
        """The build ended server-side: its status (the retired token may still read it)."""
        try:
            return str(self.api.state().get("status") or "ended")
        except ApiError:
            return "ended"

    # ---- usage-limit pause = checkpoint and exit (spec/agent.md §4.10, Phase 5 — H3) -----------------
    def pause_and_exit(self, sig: limits.LimitSignal, attempt: int) -> str:
        """Pause, save the uncommitted work, checkpoint, park and leave (returns ``"parked"``; the
        process exits 0 without ``/finished``). The 24 h paused budget can't cover the pause (or the
        server refused it) → ``usage_limit_stuck``."""
        now = utcnow()
        resets_at = sig.resets_at or now + limits.fallback_delay(attempt)
        paused_until = resets_at + timedelta(seconds=PAUSE_GRACE_S)
        r = self._transition({"to": "paused", "resets_at": _iso(resets_at),
                              "paused_until": _iso(paused_until), "shape": sig.shape,
                              "rate_limit_type": sig.rate_limit_type, "message": sig.message})
        budget = float(r.get("paused_budget_s") or 0)
        needed = max(0.0, (paused_until - now).total_seconds())
        if not r.get("applied") or budget <= 0 or needed > budget:
            return self._fail(FailureKind.usage_limit_stuck)   # failing from paused accounts the pause
        saved = wip.save(self.ws) if self.ws is not None else None
        if self.checkpointer is not None:   # drain the uploader, then bundle --all incl. refs/code0/wip
            self._final_checkpoint(force=True, final=True)
        if self._should_stop():
            if self._lost.is_set():
                raise _Lost
            return self._stopped()           # a cancel arrived while checkpointing: cancel from paused
        self._flush_log()                    # the parked transition clears the token: storage with it
        r = self._transition({"to": "parked"})
        if not r.get("applied"):
            log.warning("worker_park_refused", extra={"build_id": self.build_id,
                                                      "status": r.get("status")})
            return str(r.get("status") or "paused")
        self._parked = True
        self._hb_stop.set()                  # the token is gone: no more heartbeats
        log.info("worker_parked", extra={"build_id": self.build_id, "wip": bool(saved),
                                         "paused_until": _iso(paused_until)})
        return "parked"

    # ---- after a usage-limit pause: the new worker (spec/agent.md §4.10 step 5) ------------------------
    def _after_limit_start(self) -> Plan:
        """The claim says ``after_limit``: the §4.6 restore (fresh workspace from the bundle, session
        snapshot, extractor seeding), then ``wip.restore``; ``--resume <session_id>`` with
        ``resume_after_limit.md`` (no usable transcript: the fresh-session form, build prompt + it).
        The server already wrote the ``resumed`` highlight at the re-dispatch, so none here; repair /
        transient counters come from ``state.json``."""
        state = checkpoint.load_state(self.storage, self.build_id)
        bundled = state is not None
        if bundled:
            ws = workspace.workspace_dir(self.build_id, self.settings)
            checkpoint.restore_repo(ws, self.storage, self.build_id, with_wip=True)
            self.ws = workspace.prepare(self.build, self.token, self.settings)
        else:   # paused before the first commit: no bundle (state.json + session snapshot only)
            state = checkpoint.read_state(self.storage, self.build_id) or {}
            self.ws = self._fresh_workspace()
        sid = state.get("claude_session_id") or self.build.claude_session_id
        session_ok = checkpoint.restore_session(self.ws, self.storage, self.build_id, sid) or (
            claude_session.valid_session_id(sid)
            and claude_session.find_transcript(sid, self.ws) is not None)
        restored = wip.restore(self.ws)
        seen = self._seed_extractor()
        self.extractor.resume_reason = "Resumed after the usage limit"
        self._repairs = _count(state.get("repairs"))
        self._transients = _count(state.get("transient_retries"))
        self._limit_fallbacks = _trailing_untimed_pauses(seen)
        log.info("worker_after_limit", extra={"build_id": self.build_id, "session": session_ok,
                                              "bundle": bundled, "wip": restored})
        after = prompts.render("resume_after_limit")
        initial = f"{self._initial_prompt()}\n\n{after}"
        kind = self._fresh_kind
        if session_ok:
            return Plan(after, "resume", sid, initial, fresh_fallback=True, fallback_kind=kind,
                        fallback_from="after_limit")
        return Plan(initial, kind, None, initial, fallback_kind=kind, fallback_from="after_limit")

    # ---- terminal transitions ---------------------------------------------------------------------
    def _succeed(self, summary: str | None) -> str:
        r = self._transition({"to": "succeeded", "result_summary": summary})
        log.info("worker_done", extra={"build_id": self.build_id, "status": r.get("status")})
        return str(r.get("status") or "succeeded")

    def _fail(self, kind: FailureKind, reason: str | None = None, extra_tail: str = "",
              snapshot: bool = True) -> str:
        if snapshot:
            self._final_snapshot()
        reason = reason or failures.sentence(kind)
        r = self._transition({"to": "failed", "failure_kind": kind.value, "reason": reason,
                              "output_tail": self.tail.text(extra_tail) or None})
        log.info("worker_done", extra={"build_id": self.build_id, "status": r.get("status"),
                                       "failure_kind": kind.value})
        return str(r.get("status") or "failed")

    def _stopped(self) -> str:
        """Cancel requested → ``cancelled``; build already ended by the server → leave it."""
        if self._lost.is_set():
            raise _Lost
        self._final_snapshot(drain_s=CANCEL_DRAIN_S)   # a cancel isn't held up by a slow upload
        if self._ended.is_set():
            return self._final_status()
        r = self._transition({"to": "cancelled"})
        if r.get("applied"):
            log.info("worker_done", extra={"build_id": self.build_id, "status": "cancelled"})
        return str(r.get("status") or "cancelled")

    def _final_snapshot(self, drain_s: float = DRAIN_S) -> None:
        if self.checkpointer is None:
            return
        try:   # Phase 3: state + session even before a commit; 5G: after draining the uploader
            self._final_checkpoint(final=True, drain_s=drain_s, skip_if_busy=True)
        except Exception:  # noqa: BLE001 — best effort on the way out
            log.warning("final_snapshot_failed", extra={"build_id": self.build_id}, exc_info=True)

    # ---- heartbeat / cancel ----------------------------------------------------------------------
    def _poll(self) -> None:
        """One heartbeat: liveness + ``{status, cancel_requested}``."""
        try:
            r = self.api.heartbeat(budget_s=0)
        except ApiGone:
            self._ended.set()
            return
        self._last_beat_ok = time.monotonic()
        if r.get("status") in {s.value for s in TERMINAL_STATUSES}:
            self._ended.set()
        elif r.get("cancel_requested"):
            self._cancel.set()

    def _start_heartbeat(self) -> None:
        self._last_beat_ok = time.monotonic()
        lost_after = max(self.api.retry_budget_s, HEARTBEAT_S)

        def loop() -> None:
            while not self._hb_stop.is_set():
                try:
                    self._poll()
                except Exception:  # noqa: BLE001 — an API hiccup must not kill the heartbeat
                    if time.monotonic() - self._last_beat_ok > lost_after and not self._lost.is_set():
                        log.error("worker_heartbeat_lost", extra={"build_id": self.build_id})
                        self._lost.set()
                    else:
                        log.warning("heartbeat_failed", extra={"build_id": self.build_id})
                self._hb_stop.wait(HEARTBEAT_S)

        self._hb = threading.Thread(target=loop, name=f"heartbeat-{self.build_id}", daemon=True)
        self._hb.start()

    def _should_stop(self) -> bool:
        return self._cancel.is_set() or self._ended.is_set() or self._lost.is_set()

    def _wait(self, seconds: float) -> bool:
        """Sleep ``seconds`` (cancel checked every ≤ 2 s); True if we must stop instead."""
        deadline = time.monotonic() + max(0.0, seconds)
        while True:
            if self._should_stop():
                return True
            left = deadline - time.monotonic()
            if left <= 0:
                return False
            time.sleep(min(left, CANCEL_POLL_S / 4))


def run_build(claim: Claim, api: WorkerApi, **kwargs: Any) -> str:
    return BuildWorker(claim, api, **kwargs).run()
