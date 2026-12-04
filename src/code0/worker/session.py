"""The build session driver (spec/agent.md §4.5) — one worker process drives one build.

``BuildWorker(build_id, token).run()``:

1. prepares the workspace (``workspace.prepare``) and starts the heartbeat thread (``heartbeat_at``
   every 30 s; ``cancel_requested`` / terminal status polled every 2 s);
2. runs ``claude -p`` (``cli.run_stream``) with ``build.md`` (or ``resume_after_limit.md`` with
   ``--resume`` when the build already has a session id). **Resume from checkpoint** (spec/agent.md
   §4.6): when storage holds a checkpoint (``state.json`` + ``repo.bundle``) the workspace is rebuilt
   from the bundle, the session transcript snapshot is restored under the new cwd's project dir, a
   ``resumed`` "Resumed from checkpoint" highlight is written, the highlight extractor is seeded from
   the build's events, and the CLI runs ``--resume <session_id>`` with ``resume_from_checkpoint.md`` —
   or, without a usable snapshot, a fresh session with ``build.md`` + ``resume_from_checkpoint.md``
   (once more as a fresh session if ``--resume`` dies before its ``init``); every stream line goes
   verbatim to storage, into the readable output tail, through ``limits.detect`` and the highlight ``Extractor``; each
   highlight becomes an event, a ``commit`` highlight triggers a checkpoint;
   **Hint & retry** (Phase 3, spec/agent.md §4.7): a build with ``retry_pending`` restores the
   checkpoint (or reuses / starts an empty workspace when it failed before its first commit), clears
   ``retry_pending``, writes ``resumed`` "Retrying with your hint" and runs — CLI call kind ``retry`` —
   ``--resume <session_id>`` with ``retry_with_hint.md`` for a session-level failure kind
   (``failures.SESSION_LEVEL_KINDS``) with a usable transcript, else a fresh session with ``build.md``
   followed by ``retry_with_hint.md`` (also the once-only fallback when ``--resume`` dies before init);
3. acts on the outcome:
   - usage limit → status ``paused`` + ``paused`` highlight + ``claude_status`` limited; waits until the
     reset + 60 s (cancel checked every 2 s); status ``running``; ``--resume`` with
     ``resume_after_limit.md``. More than 24 h paused in total → ``usage_limit_stuck``;
   - transient (overloaded/5xx) → up to 3 retries after 2, 4, 8 min, then ``transient_exhausted``;
   - success → ``manifest.check`` → snapshot → ``demos.launcher.verify_snapshot``; on a problem up to 2
     repair resumes with ``repair_demo.md``, then ``no_manifest`` / ``demo_boot_failed``; ok →
     ``demo_ready`` + status ``succeeded`` + ``done``;
   - anything else → ``failures.classify`` → ``failed`` with the sentence + output tail.

Cancel: ``run_stream`` terminates the CLI's process group, the snapshot so far is kept and the build is
marked ``cancelled``. SIGTERM (the server stopping the worker) raises ``WorkerTerminated`` in the main
thread: the CLI group is killed by ``run_stream`` and — unless a cancel was requested — the server
records the outcome.
"""

from __future__ import annotations

import shutil
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Callable
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select, update

from code0 import events, prompts
from code0.builds import queue
from code0.claude import cli, limits
from code0.config import Settings, get_settings
from code0.db.engine import session_scope
from code0.db.models import (
    SLOT_STATUSES,
    TERMINAL_STATUSES,
    Build,
    BuildStatus,
    DemoStatus,
    EventKind,
    FailureKind,
    Stage,
    utcnow,
)
from code0.demos import manifest
from code0.logging import get_logger
from code0.storage import Storage, StorageError, get_storage
from code0.usertext import strip_user_tags
from code0.worker import checkpoint, claude_session, failures, workspace
from code0.worker.checkpoint import Checkpointer
from code0.worker.highlights import Extractor, Highlight

log = get_logger("code0.worker")

HEARTBEAT_S = 30.0
CANCEL_POLL_S = 2.0
PAUSE_GRACE_S = 60.0
TRANSIENT_BASE_S = 60.0
MAX_TRANSIENT = 3
MAX_REPAIRS = 2
MAX_PAUSED_S = 24 * 3600

SCOPE_RULES = {
    "phase1": "Then STOP: end the session after Phase 1 is committed and its gate is green.",
    "full": "Treat each phase as approved and continue until every roadmap phase is done.",
}


class WorkerTerminated(BaseException):
    """SIGTERM/SIGINT reached the worker (raised from the signal handler in the main thread)."""


class _Stop(Exception):
    """Cancel requested (or the build was ended by the server) while the worker was waiting."""


@dataclass
class Resume:
    """What the restore found: the session to ``--resume`` (None → fresh session) + the commit log."""
    session_id: str | None
    commits: str


@dataclass
class RetryInfo:
    """The hint & retry the server queued (spec/agent.md §4.7): the newest ``hints`` entry."""
    attempt: int
    hint: str
    failure_kind: str | None
    failure_reason: str | None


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
        brief=(build.brief or build.idea or "").strip(),
        phase1_path=(build.phase1_path or "").strip() or "(see brief)",
        assumptions=workspace.format_assumptions(build.assumptions),
        scope_rule=SCOPE_RULES.get(build.scope, SCOPE_RULES["phase1"]))
    return f"{cli.harness_first_line(settings)}\n{body}"


def retry_info(build: Any) -> RetryInfo | None:
    """The pending retry of ``build`` (``retry_pending`` set by ``POST /api/builds/{id}/retry``)."""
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
    hint = queue.clean_hint(retry.hint)[:queue.HINT_MAX] or "(no hint)"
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


class BuildWorker:
    def __init__(self, build_id: str, token: str, *, settings: Settings | None = None,
                 storage: Storage | None = None,
                 verify: Callable[[str, Storage], Any] | None = None,
                 wait: Callable[[float], bool] | None = None):
        self.build_id = build_id
        self.token = token
        self.settings = settings or get_settings()
        self.storage = storage or get_storage()
        if verify is None:
            from code0.demos import launcher

            verify = launcher.verify_snapshot
        self.verify = verify
        self.wait = wait or self._wait
        self.tail = failures.OutputTail()
        self.extractor = Extractor()
        self.tenant = ""
        self.ws = None
        self.checkpointer: Checkpointer | None = None
        self.session_id: str | None = None
        self._cancel = threading.Event()
        self._ended = threading.Event()   # build reached a terminal status (server side)
        self._hb_stop = threading.Event()
        self._hb: threading.Thread | None = None
        self._limit: limits.LimitSignal | None = None
        self._transient: limits.LimitSignal | None = None
        self._log_failures = 0
        self._repairs = 0
        self._transients = 0
        self._resume_attempts = 0

    # ---- public -------------------------------------------------------------------------------
    def run(self) -> str:
        """Drive the build to an outcome; returns the build's final status (or what stopped us)."""
        with session_scope() as s:
            b = s.get(Build, self.build_id)
            if b is None:
                log.error("worker_no_build", extra={"build_id": self.build_id})
                return "missing"
            s.expunge(b)
        if b.status not in SLOT_STATUSES:
            log.warning("worker_build_not_active", extra={"build_id": self.build_id,
                                                          "status": b.status})
            return b.status
        self.tenant = b.tenant
        self.session_id = b.claude_session_id
        self._resume_attempts = b.resume_attempts or 0
        self._start_heartbeat()
        try:
            if not self.token:
                log.error("worker_no_token", extra={"build_id": self.build_id})
                return self._fail(FailureKind.internal)
            retry = retry_info(b)
            if retry is not None:
                plan = self._retry_start(b, retry)
            else:
                resume = self._restore(b)
                if resume is None:
                    self.ws = workspace.prepare(b, self.token, self.settings)
                plan = self._plan(b, resume)
            self.extractor.workspace = self.ws
            self.checkpointer = Checkpointer(self.ws, self.build_id, self.storage, self._state)
            return self._loop(b, plan)
        except _Stop:
            return self._stopped()
        except WorkerTerminated:
            log.warning("worker_terminated", extra={"build_id": self.build_id})
            self._poll()
            if self._cancel.is_set():
                return self._stopped()
            return "terminated"
        except StorageError:
            log.error("worker_storage_error", extra={"build_id": self.build_id}, exc_info=True)
            return self._fail(FailureKind.storage_error, snapshot=False)
        except Exception:  # noqa: BLE001 — any bug ends as a plain `internal` failure
            log.error("worker_internal_error", extra={"build_id": self.build_id}, exc_info=True)
            return self._fail(FailureKind.internal)
        finally:
            try:  # GCS buffers stream lines into chunks; make the tail durable before we exit
                self.storage.flush_log(self.build_id)
            except OSError:
                log.warning("stream_log_flush_failed", extra={"build_id": self.build_id})
            self._hb_stop.set()
            if self._hb is not None:
                self._hb.join(timeout=5)

    # ---- resume from checkpoint (spec/agent.md §4.6) ------------------------------------------------
    def _restore(self, b: Build) -> Resume | None:
        """Checkpoint in storage → fresh workspace from the bundle + session snapshot; None otherwise."""
        state = checkpoint.load_state(self.storage, self.build_id)
        if state is None:
            return None
        ws = workspace.workspace_dir(self.build_id, self.settings)
        checkpoint.restore_repo(ws, self.storage, self.build_id)
        self.ws = workspace.prepare(b, self.token, self.settings)
        sid = state.get("claude_session_id") or b.claude_session_id
        session_ok = checkpoint.restore_session(self.ws, self.storage, self.build_id, sid)
        commits = checkpoint.commit_log(self.ws)
        with session_scope() as s:
            seen = [events.to_dict(e) for e in events.since(s, self.build_id, 0)]
        self.extractor = Extractor(resuming=True, workspace=self.ws)
        self.extractor.seed(seen)
        self.extractor.quiet_next_init = True
        self.extractor.resume_reason = "Resumed"
        n_commits = len([ln for ln in commits.splitlines() if ln and not ln.startswith("(")])
        self._append(Highlight("resumed", "Resumed from checkpoint",
                               {"from": "checkpoint", "session": session_ok, "commits": n_commits,
                                "attempt": self._resume_attempts}))
        log.info("worker_resumed", extra={"build_id": self.build_id, "session": session_ok,
                                          "commits": n_commits})
        return Resume(sid if session_ok else None, commits)

    # ---- hint & retry (spec/agent.md §4.7) ----------------------------------------------------------
    def _retry_start(self, b: Build, retry: RetryInfo) -> Plan:
        """Workspace + session for a retried build; clears ``retry_pending`` as the session starts.

        Workspace: checkpoint bundle → the §4.6 restore; no bundle (failed before the first commit) →
        the existing local workspace if it is a git repo, else an empty one. Session: a
        session-level failure kind with a usable transcript → ``--resume <session_id>`` with
        ``retry_with_hint.md``; otherwise a fresh session with the build prompt followed by it."""
        state = checkpoint.read_state(self.storage, self.build_id) or {}
        ws = workspace.workspace_dir(self.build_id, self.settings)
        bundled = checkpoint.load_state(self.storage, self.build_id) is not None
        if bundled:
            checkpoint.restore_repo(ws, self.storage, self.build_id)
        elif ws.exists() and not (ws / ".git").is_dir():
            shutil.rmtree(ws)
        self.ws = workspace.prepare(b, self.token, self.settings)
        sid = state.get("claude_session_id") or b.claude_session_id
        session_ok = False
        if failures.is_session_level(retry.failure_kind) and claude_session.valid_session_id(sid):
            session_ok = checkpoint.restore_session(self.ws, self.storage, self.build_id, sid) \
                or claude_session.find_transcript(sid, self.ws) is not None
        commits = checkpoint.commit_log(self.ws)
        with session_scope() as s:
            seen = [events.to_dict(e) for e in events.since(s, self.build_id, 0)]
        self.extractor = Extractor(resuming=True, workspace=self.ws)
        self.extractor.seed(seen)
        self.extractor.quiet_next_init = True
        self.extractor.resume_reason = "Resumed"
        self._resume_attempts = 0
        n_commits = len([ln for ln in commits.splitlines() if ln and not ln.startswith("(")])
        with session_scope() as s:
            s.execute(update(Build).where(Build.id == self.build_id).values(retry_pending=False))
            events.append(s, self.build_id, EventKind.resumed, "Retrying with your hint",
                          {"from": "retry", "retry": retry.attempt, "session": session_ok,
                           "commits": n_commits})
        log.info("worker_retry", extra={"build_id": self.build_id, "attempt": retry.attempt,
                                        "session": session_ok, "commits": n_commits,
                                        "restored": bundled, "failure_kind": retry.failure_kind})
        context = render_retry_prompt(self.build_id, retry, commits)
        initial = f"{render_build_prompt(b, self.settings)}\n\n{context}"
        if session_ok:
            return Plan(context, "retry", sid, initial, fresh_fallback=True, fallback_kind="retry",
                        fallback_from="retry")
        return Plan(initial, "retry", None, initial, fallback_kind="retry", fallback_from="retry")

    # ---- main loop (spec/agent.md §4.5) -----------------------------------------------------------
    def _plan(self, b: Build, resume: Resume | None) -> Plan:
        initial = render_build_prompt(b, self.settings)
        if resume is not None:
            context = prompts.render("resume_from_checkpoint", build_id=self.build_id,
                                     commits=resume.commits)
            initial = f"{initial}\n\n{context}"  # a restart (no session) carries the resume context
            if resume.session_id:
                return Plan(context, "resume", resume.session_id, initial, fresh_fallback=True)
            return Plan(initial, "build", None, initial)
        if self.session_id:
            self.extractor = Extractor(resuming=True, workspace=self.ws)
            return Plan(prompts.render("resume_after_limit"), "resume", self.session_id, initial)
        return Plan(initial, "build", None, initial)

    def _loop(self, b: Build, plan: Plan) -> str:
        prompt, kind, resume_id, initial = plan.prompt, plan.kind, plan.resume_id, plan.initial
        fresh_fallback = plan.fresh_fallback
        repairs = transient = fallbacks = 0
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
                if not self._pause(out.signal, fallbacks):
                    return self._fail(FailureKind.usage_limit_stuck)
                if out.signal.resets_at is None:
                    fallbacks += 1
                self.extractor.resume_reason = "Resumed after the usage limit"
                prompt, kind = self._resume_or_restart(resume_id, initial)
                continue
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
                    self._snapshot(force=True)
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
        return initial, "build"  # the session never started: run the original prompt again

    def _session(self, prompt: str, resume_id: str | None, kind: str) -> Outcome:
        self._limit = self._transient = None
        argv = cli.build_argv(workspace.mcp_config_path(self.ws), self.settings, resume_id=resume_id)
        env = cli.child_env(self.tenant, self.settings)
        result = cli.run_stream(prompt, argv=argv, cwd=self.ws, env=env, kind=kind,
                                on_line=self._on_line, should_cancel=self._should_stop,
                                build_id=self.build_id)
        if result.session_id and result.session_id != self.session_id:
            self._save_session_id(result.session_id)
        if result.cancelled or self._should_stop():
            return Outcome("stopped", result)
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

    # ---- per line ---------------------------------------------------------------------------------
    def _on_line(self, raw: str, ev: dict[str, Any] | None) -> None:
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
                with session_scope() as s:
                    limits.apply_signal(s, self.tenant, sig, self.settings.tz)
        highlights = self.extractor.feed(ev)
        for h in highlights:
            self._append(h)
        if any(h.kind == EventKind.commit for h in highlights):
            self._snapshot()  # after the commit's stage highlights, so state.json carries them
        if self.checkpointer is not None and self.checkpointer.due():
            self._snapshot()

    def _append(self, h: Highlight) -> None:
        with session_scope() as s:
            events.append(s, self.build_id, h.kind, h.title, h.detail)
            if h.kind == EventKind.stage and h.detail.get("stage"):
                s.execute(update(Build).where(Build.id == self.build_id)
                          .values(stage=h.detail["stage"]))

    def _save_session_id(self, sid: str) -> None:
        self.session_id = sid
        with session_scope() as s:
            s.execute(update(Build).where(Build.id == self.build_id).values(claude_session_id=sid))

    def _state(self) -> dict[str, Any]:
        with session_scope() as s:
            row = s.execute(select(Build.last_seq, Build.stage, Build.resume_attempts)
                            .where(Build.id == self.build_id)).one()
        return {"claude_session_id": self.session_id, "last_seq": row.last_seq, "stage": row.stage,
                "phase": self.extractor.state.phase, "resume_attempts": row.resume_attempts,
                "repairs": self._repairs, "transient_retries": self._transients}

    def _snapshot(self, force: bool = False) -> bool:
        assert self.checkpointer is not None
        return self.checkpointer.snapshot(force=force)

    # ---- usage-limit pause (spec/agent.md §7) ----------------------------------------------------------
    def _pause(self, sig: limits.LimitSignal, attempt: int) -> bool:
        """Pause until the reset; False when the 24 h paused budget is used up (→ usage_limit_stuck)."""
        now = utcnow()
        resets_at = sig.resets_at or now + limits.fallback_delay(attempt)
        paused_until = resets_at + timedelta(seconds=PAUSE_GRACE_S)
        effective = limits.LimitSignal("limit", sig.shape, resets_at, sig.rate_limit_type, sig.message)
        with session_scope() as s:
            b = queue.lock_build(s, self.build_id)
            if b is None or b.status in TERMINAL_STATUSES:
                raise _Stop
            budget = MAX_PAUSED_S - (b.paused_seconds or 0)
            if budget <= 0:
                return False
            b.paused_until = paused_until
            queue.set_status(s, b, BuildStatus.paused, resets_at=resets_at.isoformat())
            events.append(s, self.build_id, EventKind.paused,
                          f"Paused: Claude usage limit, resumes ~"
                          f"{resume_label(paused_until, self.settings.tz)}",
                          {"resets_at": resets_at.isoformat(), "paused_until": paused_until.isoformat(),
                           "shape": sig.shape, "rate_limit_type": sig.rate_limit_type})
            limits.apply_signal(s, self.tenant, effective, self.settings.tz)
        needed = max(0.0, (paused_until - now).total_seconds())
        started = time.monotonic()
        if self.wait(min(needed, budget)):
            raise _Stop
        if needed > budget:
            return False  # queue.finish accounts the open pause
        elapsed = int(round(time.monotonic() - started))
        with session_scope() as s:
            b = queue.lock_build(s, self.build_id)
            if b is None or b.status in TERMINAL_STATUSES:
                raise _Stop
            b.paused_seconds = (b.paused_seconds or 0) + elapsed
            b.paused_until = None
            queue.set_status(s, b, BuildStatus.running, "Resuming after the usage limit")
        return True

    # ---- terminal transitions ---------------------------------------------------------------------
    def _succeed(self, summary: str | None) -> str:
        with session_scope() as s:
            b = queue.lock_build(s, self.build_id)
            if b is None or b.status in TERMINAL_STATUSES:
                return b.status if b else "missing"
            b.demo_status = DemoStatus.ready.value
            b.finished_at = utcnow()
            b.result_summary = summary
            b.stage = Stage.done.value
            queue.retire_token(b)
            url = f"/apps/{self.build_id}/"
            events.append(s, self.build_id, EventKind.demo_ready, "Demo ready", {"url": url})
            queue.set_status(s, b, BuildStatus.succeeded)
            events.append(s, self.build_id, EventKind.done, "Done", {"stage": Stage.done.value,
                                                                     "url": url})
        log.info("worker_done", extra={"build_id": self.build_id, "status": "succeeded"})
        return BuildStatus.succeeded.value

    def _fail(self, kind: FailureKind, reason: str | None = None, extra_tail: str = "",
              snapshot: bool = True) -> str:
        if snapshot:
            self._final_snapshot()
        reason = reason or failures.sentence(kind)
        with session_scope() as s:
            b = queue.lock_build(s, self.build_id)
            if b is None or b.status in TERMINAL_STATUSES:
                return b.status if b else "missing"
            b.output_tail = self.tail.text(extra_tail) or None
            queue.finish(s, b, BuildStatus.failed, failure_kind=kind, reason=reason)
        log.info("worker_done", extra={"build_id": self.build_id, "status": "failed",
                                       "failure_kind": kind.value})
        return BuildStatus.failed.value

    def _stopped(self) -> str:
        """Cancel requested → ``cancelled``; build already ended by the server → leave it."""
        self._final_snapshot()
        with session_scope() as s:
            b = queue.lock_build(s, self.build_id)
            if b is None or b.status in TERMINAL_STATUSES:
                return b.status if b else "missing"
            if not b.cancel_requested:
                return b.status
            queue.finish(s, b, BuildStatus.cancelled,
                         by_name=queue._cancel_requested_by(s, self.build_id))
        log.info("worker_done", extra={"build_id": self.build_id, "status": "cancelled"})
        return BuildStatus.cancelled.value

    def _final_snapshot(self) -> None:
        if self.checkpointer is None:
            return
        try:
            self.checkpointer.snapshot(final=True)  # Phase 3: state + session even before a commit
        except Exception:  # noqa: BLE001 — best effort on the way out
            log.warning("final_snapshot_failed", extra={"build_id": self.build_id}, exc_info=True)

    # ---- heartbeat / cancel ----------------------------------------------------------------------
    def _poll(self) -> None:
        with session_scope() as s:
            row = s.execute(select(Build.status, Build.cancel_requested)
                            .where(Build.id == self.build_id)).one_or_none()
        if row is None or row.status in TERMINAL_STATUSES:
            self._ended.set()
        elif row.cancel_requested:
            self._cancel.set()

    def _beat(self) -> None:
        with session_scope() as s:
            s.execute(update(Build).where(Build.id == self.build_id).values(heartbeat_at=utcnow()))

    def _start_heartbeat(self) -> None:
        def loop() -> None:
            last_beat = 0.0
            while not self._hb_stop.is_set():
                try:
                    if time.monotonic() - last_beat >= HEARTBEAT_S:
                        self._beat()
                        last_beat = time.monotonic()
                    self._poll()
                except Exception:  # noqa: BLE001 — a DB hiccup must not kill the heartbeat
                    log.warning("heartbeat_failed", extra={"build_id": self.build_id}, exc_info=True)
                self._hb_stop.wait(CANCEL_POLL_S)

        self._hb = threading.Thread(target=loop, name=f"heartbeat-{self.build_id}", daemon=True)
        self._hb.start()

    def _should_stop(self) -> bool:
        return self._cancel.is_set() or self._ended.is_set()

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


def run_build(build_id: str, token: str, **kwargs: Any) -> str:
    return BuildWorker(build_id, token, **kwargs).run()
