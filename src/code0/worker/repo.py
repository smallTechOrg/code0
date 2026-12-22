"""Repo-change sessions of the worker (spec/agent.md §4.11; ``run_plan`` R3-E, ``run_change`` R3-F).

``session.BuildWorker`` routes a claim with ``kind == "repo_change"`` here (``run``): the plan session
(``repo_change.session == "plan"``) reads the repository **read-only** and ends with a ``RepoPlan``; the
change session (R3-F) makes the approved change. Neither holds a GitHub token — the repository arrives as
``builds/<id>/base.bundle`` (cloned by the service) through a storage grant.

Plan session (``run_plan``):

1. workspace from ``base.bundle`` on branch ``code0/<id>`` at ``base_sha`` (``prepare_repo_workspace``);
   ``.code0/`` is excluded through ``.git/info/exclude`` — the tenant's ``.gitignore`` is never touched;
2. ``repotests.detect`` → the detected test command (told to the planner, stored with the plan);
3. the CLI: the build argv **without** ``--plugin-dir`` and without ``--mcp-config`` (``--strict-mcp-config``
   stays, so no MCP server loads), ``--disallowedTools AskUserQuestion Write Edit MultiEdit NotebookEdit``;
   no checkpoints, no ask bridge — questions go into the plan's ``questions``;
4. afterwards anything the session changed (``git status`` / HEAD / branch) is discarded;
5. ``extract_plan`` (one repair round with ``repo_plan_repair.md``, then ``plan_invalid``);
6. the mock picture (``screens.render_mock``, uploaded as ``builds/<id>/shots/mock-<v>.png``);
7. flush the log and events, ``POST …/repo-plan`` (the service moves the build to ``awaiting_approval`` and
   retires the token), then the worker exits 0 after the ``/finished`` nudge.

Change session (``run_change``, R3-F):

1. the workspace (``prepare_repo_workspace(with_bridge=True)``: the build's own ``repo.bundle`` when a
   checkpoint exists — an interrupted or limit-paused session — else ``base.bundle``), ``.code0/plan.md`` = the
   approved plan, ``.code0/mcp.json`` for the ask bridge; the CLI argv is the build argv **without**
   ``--plugin-dir``; the §4.5 loop for limits (§4.10 pause → park), transients and resumes;
2. on success: whatever the session left uncommitted is committed by the worker; nothing committed since
   ``base_sha`` → ``no_changes``;
3. the repository's own tests (``repotests.run_tests``, the worker's run — not the session's claims — decides
   draft vs ready), at most 2 fix rounds (``--resume`` with ``repo_tests_failed.md``); a still failing test is
   recorded, not a build failure;
4. screenshots before/after (``screens.capture``; a failure is a ``shots_note``, never a build failure);
5. the final checkpoint, ``POST …/repo-result`` (a 409 "work wasn't saved yet" → checkpoint again, retry),
   then the worker exits with status ``publishing`` and its ``/finished`` call waits up to 300 s while the
   service publishes. The session never holds a GitHub token and the worker never pushes.

Runs in the worker process: no database imports.
"""

from __future__ import annotations

import re
import shutil
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any

from code0 import prompts
from code0.claude import cli, limits, onboarding
from code0.db.models import FailureKind
from code0.logging import get_logger
from code0.repo.schema import (PRE_EXISTING_IDS_MAX, RepoPlan, RepoResult, ShotPair, TestRun, extract_plan,
                               extract_summary)
from code0.storage.base import StorageError, base_bundle_key, bundle_key
from code0.usertext import strip_user_tags
from code0.worker import checkpoint, claude_session, failures, screens, wip, workspace
from code0.worker.api import ApiRejected
from code0.worker.checkpoint import Checkpointer
from code0.worker.highlights import Extractor, Highlight
from code0.worker.repotests import Detected, baseline_failures, detect, framework_of, run_tests, sanitized_env
from code0.worker.workspace import git

if TYPE_CHECKING:  # pragma: no cover
    from code0.config import Settings
    from code0.storage.base import Storage
    from code0.worker.api import WorkerBuild
    from code0.worker.session import BuildWorker, Outcome

log = get_logger("code0.worker.repo")

GIT_NAME = "code0"
GIT_EMAIL = "code0@smalltech.in"
PLAN_DISALLOWED = ("AskUserQuestion", "Write", "Edit", "MultiEdit", "NotebookEdit")
PLAN_MAX_MIN_DEFAULT = 30.0
MAX_TRANSIENT = 3
TRANSIENT_BASE_S = 60.0
DISCARDED_NOTE = "code0 discarded changes made while planning"
PLAN_STAGE_TITLE = "Reading the repository and planning"
CHANGE_STAGE_TITLE = "Working on the change"
TEST_STAGE_TITLE = "Running the repo's tests"
SHOTS_STAGE_TITLE = "Taking screenshots"
LEFTOVER_MESSAGE = "code0: remaining changes from the session"
MAX_FIX_ROUNDS = 2
RESULT_RETRIES = 3
SUMMARY_MAX = 1500


# ---- workspace --------------------------------------------------------------------------------------------


def _fetch_bundle(ws: Path, storage: Storage, key: str, settings: Settings) -> bool:
    tmp_dir = settings.data_path / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    bundle = tmp_dir / f"repo-{uuid.uuid4().hex[:10]}.bundle"
    try:
        if not storage.get_file(key, bundle):
            return False
        git(ws, "fetch", "-q", "--update-head-ok", str(bundle), "+refs/heads/*:refs/heads/*", timeout=600)
        return True
    finally:
        bundle.unlink(missing_ok=True)


def _brief(build: WorkerBuild, rc: dict[str, Any]) -> str:
    return (f"# Change to {rc.get('repo_full_name')}\n\nChange {build.id} · branch {rc.get('branch')} "
            f"(from {rc.get('base_branch')} at {str(rc.get('base_sha') or '')[:12]})\n\n"
            f"## Request\n\n{strip_user_tags(str(rc.get('request') or '')).strip()}\n")


def prepare_repo_workspace(build: WorkerBuild, token: str, settings: Settings, storage: Storage, *,
                           with_bridge: bool = False) -> Path:
    """A fresh workspace at the stable per-build path: ``git init``, every ``refs/heads/*`` from the build's
    own ``repo.bundle`` when it exists (a resumed change session), else from ``base.bundle``, then
    ``checkout -B code0/<id>`` at the bundle's ``code0/<id>`` head when present, else at ``base_sha``.
    ``.code0/`` goes into ``.git/info/exclude``; the identity is ``code0 <code0@smalltech.in>``; no remote.
    ``with_bridge`` writes ``.code0/mcp.json`` (the ask bridge — change sessions only)."""
    rc = build.repo_change or {}
    branch, base_sha = str(rc.get("branch") or f"code0/{build.id}"), str(rc.get("base_sha") or "")
    ws = workspace.workspace_dir(build.id, settings)
    shutil.rmtree(ws, ignore_errors=True)
    ws.mkdir(parents=True)
    git(ws, "init", "-q", "-b", "code0-unborn")
    fetched = _fetch_bundle(ws, storage, bundle_key(build.id), settings) if with_bridge else False
    if not fetched and not _fetch_bundle(ws, storage, base_bundle_key(build.id), settings):
        raise StorageError(f"the repository copy for change {build.id} (base.bundle) is missing")
    own = git(ws, "rev-parse", "--verify", "-q", f"refs/heads/{branch}^{{commit}}", check=False)
    start = own.stdout.strip() if own.returncode == 0 and fetched else base_sha
    git(ws, "checkout", "-q", "-f", "-B", branch, start)
    git(ws, "config", "user.name", GIT_NAME)
    git(ws, "config", "user.email", GIT_EMAIL)
    git(ws, "config", "commit.gpgsign", "false")
    exclude = ws / ".git" / "info" / "exclude"
    exclude.parent.mkdir(parents=True, exist_ok=True)
    existing = exclude.read_text() if exclude.is_file() else ""
    if ".code0/" not in existing.splitlines():
        exclude.write_text(existing + ("" if existing.endswith("\n") or not existing else "\n") + ".code0/\n")
    meta = ws / ".code0"
    meta.mkdir(exist_ok=True)
    (meta / "brief.md").write_text(_brief(build, rc), encoding="utf-8")
    if with_bridge:
        import json
        import os

        data = json.dumps(cli.mcp_config(build.id, token, settings,
                                         answer_timeout_min=getattr(build, "answer_timeout_min", None)),
                          indent=2)
        fd = os.open(workspace.mcp_config_path(ws), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(data)
    return ws


def _state(ws: Path) -> tuple[str, str, str]:
    """(HEAD sha, branch, porcelain status) — what "read-only" is checked against."""
    head = git(ws, "rev-parse", "HEAD", check=False).stdout.strip()
    branch = git(ws, "symbolic-ref", "-q", "--short", "HEAD", check=False).stdout.strip()
    status = git(ws, "status", "--porcelain", "--ignored=no", check=False).stdout
    return head, branch, status


# ---- prompts ----------------------------------------------------------------------------------------------


def plan_argv(settings: Settings, *, resume_id: str | None = None) -> list[str]:
    """The plan session's argv: the build argv without ``--plugin-dir`` / ``--mcp-config`` (the MCP config
    is simply absent — ``--strict-mcp-config`` keeps every other server out) and with the write tools and
    the ask tool disallowed."""
    argv = cli.claude_cmd(settings) + [
        "-p", "--output-format", "stream-json", "--verbose", "--permission-mode", "bypassPermissions",
        "--disallowedTools", *PLAN_DISALLOWED, "--strict-mcp-config",
        "--setting-sources", "user"]       # the repo's own .claude/settings.json (hooks, env) never loads
    if settings.build_model:
        argv += ["--model", settings.build_model]
    if settings.build_effort:
        argv += ["--effort", settings.build_effort]
    if resume_id:
        argv += ["--resume", resume_id]
    return argv


def render_plan_prompt(build: WorkerBuild, rc: dict[str, Any], detected: Detected) -> str:
    feedback = [strip_user_tags(str(f)).strip() for f in rc.get("feedback") or []]
    shown = "\n".join(f"Revision {i}: <user_text>{text}</user_text>"
                      for i, text in enumerate(feedback, start=1)) or "(none)"
    previous = " ".join(strip_user_tags(str(rc.get("previous_plan_summary") or "")).split()) or "(none)"
    det = (f"{detected.command} (rule: {detected.rule})" if detected.command
           else f"none found (rule: {detected.rule})")
    return prompts.render(
        "repo_plan", build_id=build.id, repo=str(rc.get("repo_full_name") or ""),
        base_branch=str(rc.get("base_branch") or ""), base_sha=str(rc.get("base_sha") or "")[:12],
        request=strip_user_tags(str(rc.get("request") or "")).strip(), feedback=shown,
        previous_plan_summary=previous, detected_test=det)


# ---- routing ----------------------------------------------------------------------------------------------


def run(w: BuildWorker) -> str:
    """Route a repo-change claim to its session."""
    rc = w.build.repo_change or {}
    if rc.get("session") == "change":
        return run_change(w)
    return run_plan(w)


# ---- the plan session -------------------------------------------------------------------------------------


class _PlanRun:
    """One CLI call's state: the usage-limit / transient signals seen on its stream."""

    def __init__(self) -> None:
        self.limit: limits.LimitSignal | None = None
        self.transient: limits.LimitSignal | None = None
        self.timed_out = False


def _on_line_factory(w: BuildWorker, run: _PlanRun):
    def on_line(raw: str, ev: dict[str, Any] | None) -> None:
        try:
            w.storage.append_log(w.build_id, raw)
        except OSError:
            w._log_failures += 1
            if w._log_failures in (1, 100):
                log.warning("stream_log_append_failed", extra={"build_id": w.build_id})
        w.tail.feed(raw, ev)
        if ev is None:
            return
        if ev.get("type") == "system" and ev.get("subtype") == "init" and ev.get("session_id") \
                and ev["session_id"] != w.session_id:
            w._save_session_id(ev["session_id"])
        sig = limits.detect(ev, tz=w.settings.tz)
        if sig is not None:
            if sig.kind == "limit":
                if run.limit is None or (run.limit.resets_at is None and sig.resets_at):
                    run.limit = sig
            elif sig.kind == "transient":
                run.transient = run.transient or sig
            else:
                w._claude_status(sig)
        # a plan session has no stages of its own beyond ``repo_plan`` and nothing it commits is kept
        highlights = [h for h in w.extractor.feed(ev) if h.kind not in ("stage", "commit")]
        if highlights:
            w._post(highlights)

    return on_line


def _plan_session(w: BuildWorker, prompt: str, resume_id: str | None, kind: str, started: float,
                  cap_s: float) -> Outcome:
    from code0.worker.session import Outcome

    run = _PlanRun()

    def should_stop() -> bool:
        if time.monotonic() - started > cap_s:
            run.timed_out = True
        return run.timed_out or w._should_stop()

    env = w._child_env()
    result = cli.run_stream(prompt, argv=plan_argv(w.settings, resume_id=resume_id), cwd=w.ws, env=env,
                            kind=kind, on_line=_on_line_factory(w, run), should_cancel=should_stop,
                            build_id=w.build_id)
    if result.session_id and result.session_id != w.session_id:
        w._save_session_id(result.session_id)
    if w._lost.is_set():
        from code0.worker.session import _Lost

        raise _Lost
    if run.timed_out and not w._cancel.is_set():
        return Outcome("timeout", result)
    if result.cancelled or w._should_stop():
        return Outcome("stopped", result)
    if result.cli_missing:
        return Outcome("error", result)
    ev = result.result_event
    clean = bool(ev) and ev.get("subtype") == "success" and not ev.get("is_error") \
        and limits.detect(ev, tz=w.settings.tz) is None
    if run.limit is not None and not clean:
        return Outcome("usage_limit", result, run.limit)
    if clean:
        if failures.blocked_reason(str(ev.get("result") or "")) is not None:
            return Outcome("error", result)
        return Outcome("success", result)
    if run.transient is not None:
        return Outcome("transient", result, run.transient)
    return Outcome("error", result)


def _discard_writes(w: BuildWorker, before: tuple[str, str, str], base_sha: str, branch: str) -> None:
    """Read-only enforcement: whatever the session changed is thrown away."""
    ws = w.ws
    if _state(ws) == before:
        return
    git(ws, "checkout", "-q", "-f", "-B", branch, base_sha, check=False)
    git(ws, "reset", "-q", "--hard", base_sha, check=False)
    git(ws, "clean", "-fdq", "-e", ".code0", check=False)
    w._append(Highlight("note", DISCARDED_NOTE, {"reason": "plan_session_wrote"}))
    log.warning("plan_session_wrote", extra={"build_id": w.build_id})


def _mock(w: BuildWorker, plan: RepoPlan, version: int) -> tuple[str | None, str | None]:
    """→ (mock_key, mock_note)."""
    if not (plan.ui_change and plan.mock_html):
        return None, None
    out = w.ws / ".code0" / "mock.png"
    out.unlink(missing_ok=True)
    reason = screens.render_mock(plan.mock_html, out)
    if reason is not None:
        return None, reason
    key = f"builds/{w.build_id}/shots/mock-{version}.png"
    try:
        w.storage.put_file(key, out)
    except StorageError:
        log.warning("mock_upload_failed", extra={"build_id": w.build_id}, exc_info=True)
        return None, "The mock picture couldn't be saved."
    return key, None


def _failure(w: BuildWorker, out: Outcome, cap_min: float) -> str:
    """The build ends for the reason ``out`` carries (a plan session never snapshots)."""
    if out.kind == "timeout":
        minutes = f"{cap_min:g}"
        return w._fail(FailureKind.timeout, reason=f"Planning took longer than {minutes} minutes.",
                       snapshot=False)
    failure = failures.classify(out.result)
    return w._fail(failure.kind, reason=failure.reason, extra_tail=out.result.stderr_tail, snapshot=False)


def run_plan(w: BuildWorker) -> str:
    """The plan session (module doc). → the build's final status from this worker's view."""
    from code0.worker.session import _Stop

    rc = w.build.repo_change or {}
    base_sha, branch = str(rc.get("base_sha") or ""), str(rc.get("branch") or f"code0/{w.build_id}")
    cap_min = float(w.claim.config.repo_plan_max_min or PLAN_MAX_MIN_DEFAULT)
    w.ws = prepare_repo_workspace(w.build, w.token, w.settings, w.storage)
    w.extractor = Extractor(resuming=True, workspace=w.ws)
    w.extractor.quiet_next_init = True      # the stage below is the only "start" highlight of a plan
    w._ensure_onboarded()
    w._append(Highlight("stage", PLAN_STAGE_TITLE, {"stage": "repo_plan"}))
    detected = detect(w.ws)
    before = _state(w.ws)
    prompt, resume_id, kind = render_plan_prompt(w.build, rc, detected), None, "repo_plan"
    started = time.monotonic()
    cap_s = cap_min * 60
    transient = repaired = 0
    text = ""

    while True:
        out = _plan_session(w, prompt, resume_id, kind, started, cap_s)
        if out.kind == "stopped":
            return w._stopped()
        if out.kind == "usage_limit":
            assert out.signal is not None
            return w.pause_and_exit(out.signal, 0)
        if out.kind == "transient":
            if transient >= MAX_TRANSIENT:
                return w._fail(FailureKind.transient_exhausted, snapshot=False)
            transient += 1
            delay = TRANSIENT_BASE_S * 2 ** transient
            w._append(Highlight("note", f"Claude's service is busy — retrying in {max(1, round(delay / 60))} min",
                                {"retry": transient}))
            if w.wait(delay):
                raise _Stop
            prompt, resume_id, kind = render_plan_prompt(w.build, rc, detected), None, "repo_plan"
            continue
        if out.kind != "success":
            return _failure(w, out, cap_min)
        _discard_writes(w, before, base_sha, branch)
        text = str(out.result.result_event.get("result") or "")
        resume_id = out.result.session_id or w.session_id
        plan, errors = extract_plan(text)
        version = int(rc.get("plan_version") or 0) + 1
        if plan is not None:
            mock_key, mock_note = _mock(w, plan, version)
            w._flush_log()
            w._flush_events()
            payload = {"plan": plan.model_dump(mode="json"),
                       "detected_test": {"command": detected.command, "rule": detected.rule},
                       "mock_key": mock_key, "mock_note": mock_note}
            try:
                stored = w.api.repo_plan(payload)
            except ApiRejected as e:
                if e.status != 422:
                    raise
                plan, errors = None, [str(x) for x in e.detail.get("errors") or ["the plan was refused"]][:10]
            else:
                log.info("repo_plan_posted", extra={"build_id": w.build_id, "plan_version": stored})
                w._ended.set()      # the service retired the token and freed the slot: nothing more to send
                return "awaiting_approval"
        if repaired or not resume_id:
            return w._fail(FailureKind.plan_invalid, snapshot=False,
                           extra_tail="\n".join(errors))
        repaired = 1
        w._append(Highlight("note", "The plan wasn't usable — asking for a corrected one",
                            {"errors": len(errors)}))
        prompt = prompts.render("repo_plan_repair", errors="; ".join(errors))
        kind = "repo_plan_repair"


# ---- the change session -----------------------------------------------------------------------------------


class _ChangeExtractor(Extractor):
    """The harness-oriented stage rules (``verify``, ``phase``, ``spec``…) do not describe a repo change: the
    worker writes its own stages (``repo_work``, ``repo_test``, ``repo_shots``). Commits, notes and progress
    still stream as highlights."""

    def feed(self, event):
        return [h for h in super().feed(event) if h.kind != "stage"]


def change_argv(settings: Settings, mcp_config: Path, *, resume_id: str | None = None) -> list[str]:
    """The build argv (§4.3) without ``--plugin-dir``: no harness plugin, the ask bridge's ``--mcp-config``."""
    argv = cli.build_argv(mcp_config, settings, resume_id=resume_id)
    while "--plugin-dir" in argv:
        i = argv.index("--plugin-dir")
        del argv[i:i + 2]
    i = argv.index("--strict-mcp-config") + 1       # the repo's own .claude/settings.json never loads
    return argv[:i] + ["--setting-sources", "user"] + argv[i:]


def _is_gh_secret(name: str, value: str) -> bool:
    up = name.upper()
    return "GITHUB" in up or up in ("GH_TOKEN", "GH_ENTERPRISE_TOKEN") \
        or re.match(r"(gh[pousr]_|github_pat_|z0d_)", value) is not None


def cli_env(w: BuildWorker) -> dict[str, str]:
    """The change session's CLI environment: the claim's Claude credential, nothing of GitHub or Zer0."""
    return {k: v for k, v in w._child_env().items() if not _is_gh_secret(k, str(v))}


def repo_command_env(w: BuildWorker) -> dict[str, str]:
    """The environment of the repository's own commands (tests, the app): the CLI scrub without the Claude
    credential or anything GitHub, plus ``CI=1`` (``repotests.sanitized_env``)."""
    return sanitized_env(cli.child_env(w.tenant, w.settings, credential_env={}))


def render_plan_text(plan: dict[str, Any], version: int) -> str:
    """The approved plan as text (``.code0/plan.md`` and the prompt's ``plan``): summary, approach, files with
    why, risks, questions and the test command."""
    lines = [f"Approved plan (version {version}): {plan.get('summary') or ''}", "",
             "Approach:", str(plan.get("approach") or ""), "", "Files:"]
    for f in plan.get("files") or []:
        if isinstance(f, dict):
            lines.append(f"- {f.get('path')} ({f.get('change')}): {f.get('why') or ''}")
    for title, key in (("Risks", "risks"), ("Questions the person was asked to settle", "questions")):
        items = [str(x) for x in plan.get(key) or []]
        if items:
            lines += ["", f"{title}:", *[f"- {x}" for x in items]]
    cmd = plan.get("test_command")
    if cmd:
        lines += ["", f"Tests: {cmd} — {plan.get('test_reason') or ''}".rstrip(" —")]
    return "\n".join(lines)


def render_change_prompt(build: WorkerBuild, rc: dict[str, Any]) -> str:
    plan = rc.get("plan") if isinstance(rc.get("plan"), dict) else {}
    pages = [p for p in plan.get("pages") or [] if isinstance(p, dict)]
    shown = ", ".join(f"{p.get('path')} ({p.get('label')})" for p in pages) or "none"
    return prompts.render(
        "repo_change", build_id=build.id, repo=str(rc.get("repo_full_name") or ""),
        branch=str(rc.get("branch") or f"code0/{build.id}"), base_branch=str(rc.get("base_branch") or ""),
        request=strip_user_tags(str(rc.get("request") or "")).strip(),
        plan=strip_user_tags(render_plan_text(plan, int(rc.get("plan_version") or 0))).strip(),
        test_command=str(rc.get("test_command") or "none found"), pages=strip_user_tags(shown))


def _commit_leftovers(w: BuildWorker, branch: str) -> bool:
    """On the change branch (never another): commit whatever the session left uncommitted outside ``.code0/``
    (excluded) as ``code0: remaining changes from the session``. → True when a commit was made."""
    ws = w.ws
    current = git(ws, "symbolic-ref", "-q", "--short", "HEAD", check=False).stdout.strip()
    if current != branch:
        git(ws, "checkout", "-q", branch)
    if not git(ws, "status", "--porcelain", check=False).stdout.strip():
        return False
    git(ws, "add", "-A", check=False)
    done = git(ws, "commit", "-q", "-m", LEFTOVER_MESSAGE, check=False)
    if done.returncode != 0:
        log.warning("leftover_commit_failed", extra={"build_id": w.build_id})
        return False
    w._append(Highlight("commit", f"Saved progress: remaining changes from the session",
                        {"subject": LEFTOVER_MESSAGE, "sha": git(ws, "rev-parse", "--short=7", "HEAD",
                                                                  check=False).stdout.strip() or None}))
    return True


def _commits_since(ws: Path, base_sha: str, branch: str) -> int:
    out = git(ws, "rev-list", "--count", f"{base_sha}..refs/heads/{branch}", check=False).stdout.strip()
    return int(out) if out.isdigit() else 0


def _risks(summary: str) -> list[str]:
    out = []
    for line in summary.splitlines():
        m = re.match(r"^\s*-\s*Risk:\s*(.+?)\s*$", line)
        if m:
            out.append(" ".join(m.group(1).split())[:300])
    return out[:10]


def _change_session(w: BuildWorker, prompt: str, resume_id: str | None, kind: str) -> Outcome:
    """One CLI call of the change session (``BuildWorker._session`` with the repo argv and env)."""
    from code0.worker.session import Outcome, _Lost

    w._limit = w._transient = None
    argv = change_argv(w.settings, workspace.mcp_config_path(w.ws), resume_id=resume_id)
    env = cli_env(w)
    onboarding.ensure_onboarded(env)
    result = cli.run_stream(prompt, argv=argv, cwd=w.ws, env=env, kind=kind, on_line=w._on_line,
                            should_cancel=w._should_stop, build_id=w.build_id)
    if result.session_id and result.session_id != w.session_id:
        w._save_session_id(result.session_id)
    if w._lost.is_set():
        raise _Lost
    if result.cancelled or w._should_stop():
        return Outcome("stopped", result)
    w.uploader.raise_if_failed()
    if result.cli_missing:
        return Outcome("error", result)
    ev = result.result_event
    clean = bool(ev) and ev.get("subtype") == "success" and not ev.get("is_error") \
        and limits.detect(ev, tz=w.settings.tz) is None
    if w._limit is not None and not clean:
        return Outcome("usage_limit", result, w._limit)
    if clean:
        if failures.blocked_reason(str(ev.get("result") or "")) is not None:
            return Outcome("error", result)
        return Outcome("success", result)
    if w._transient is not None:
        return Outcome("transient", result, w._transient)
    return Outcome("error", result)


def _start_change(w: BuildWorker, rc: dict[str, Any]) -> tuple[str, str, str | None, str]:
    """Workspace + the first CLI call → ``(prompt, kind, resume_id, fresh_prompt)``. A fresh session starts
    from ``base.bundle``; a checkpoint (an interruption, a usage-limit pause) resumes from the build's own
    ``repo.bundle`` and session snapshot with ``resume_after_limit.md``."""
    from code0.worker import session as sess

    b = w.build
    state = checkpoint.read_state(w.storage, w.build_id)
    resumed = state is not None or w.storage.exists(bundle_key(w.build_id)) or bool(b.after_limit)
    w.ws = prepare_repo_workspace(b, w.token, w.settings, w.storage, with_bridge=True)
    plan = rc.get("plan") if isinstance(rc.get("plan"), dict) else {}
    (w.ws / ".code0" / "plan.md").write_text(render_plan_text(plan, int(rc.get("plan_version") or 0)) + "\n",
                                             encoding="utf-8")
    initial = render_change_prompt(b, rc)
    w.extractor = _ChangeExtractor(resuming=True, workspace=w.ws)
    w.extractor.quiet_next_init = True
    if not resumed:
        w.session_id = None                 # the claim's session id is the plan session's: never resumed here
        w._ensure_onboarded()
        w._append(Highlight("stage", CHANGE_STAGE_TITLE, {"stage": "repo_work"}))
        return initial, "repo_change", None, initial
    sid = (state or {}).get("claude_session_id") or b.claude_session_id
    w.session_id = sid
    if b.after_limit:
        wip.fetch(w.ws, w.storage, w.build_id)
        wip.restore(w.ws)
    session_ok = checkpoint.restore_session(w.ws, w.storage, w.build_id, sid) or (
        claude_session.valid_session_id(sid) and claude_session.find_transcript(sid, w.ws) is not None)
    w._ensure_onboarded()
    seen = w.api.events_since(0)
    w.extractor = _ChangeExtractor(resuming=True, workspace=w.ws)
    w.extractor.seed(seen)
    w.extractor.quiet_next_init = True
    w.extractor.resume_reason = "Resumed"
    w._limit_fallbacks = sess._trailing_untimed_pauses(seen)
    commits = checkpoint.commit_log(w.ws)
    if not b.after_limit:       # after a limit the service wrote the "resumed" row at the re-dispatch
        n = len([ln for ln in commits.splitlines() if ln and not ln.startswith("(")])
        w._append(Highlight("resumed", "Resumed from checkpoint",
                            {"from": "checkpoint", "session": session_ok, "commits": n,
                             "attempt": w._resume_attempts}))
    after = prompts.render("resume_after_limit")
    fresh = f"{initial}\n\n{after}"
    if session_ok and sid:
        return after, "resume", sid, fresh
    return fresh, "repo_change", None, fresh


class _Baseline:
    """The failures that already existed at ``base_sha`` (computed once per build, on the first failing run)."""

    def __init__(self) -> None:
        self.tried = False
        self.failing: set[str] | None = None      # None = unknown (never checked, or the check didn't work)
        self.note: str | None = None


def _classify(run: TestRun, baseline: _Baseline) -> tuple[TestRun, list[str] | None]:
    """``(run, new_ids)``: with a known baseline, split the failing ids into already-failing and new. No new
    ids → the run counts as ``passed`` (``pre_existing`` says how many failures were there before). ``new_ids``
    is ``None`` when the split is unknown (plain behaviour)."""
    if run.status != "failed" or baseline.failing is None or not run.failed_ids:
        return run, None
    pre = [i for i in run.failed_ids if i in baseline.failing]
    new = [i for i in run.failed_ids if i not in baseline.failing]
    update: dict[str, Any] = {"pre_existing": len(pre), "pre_existing_ids": pre[:PRE_EXISTING_IDS_MAX]}
    if not new and pre:
        update.update(status="passed", failed=None, errors=None,
                      note=f"{len(pre)} test{'s were' if len(pre) != 1 else ' was'} already failing before this change.")
    return run.model_copy(update=update), new


def _test_highlight(w: BuildWorker, run: TestRun, *, fixing: bool) -> None:
    from code0.worker.highlights import redact_command

    detail: dict[str, Any] = {k: getattr(run, k) for k in ("passed", "failed", "errors") if getattr(run, k) is not None}
    if run.command:
        detail["command"] = redact_command(run.command)[:200]
    pre = run.pre_existing or 0
    if pre:
        detail["pre_existing"] = pre
    if run.status == "passed" and pre:
        w._append(Highlight("gate_pass", f"Tests: {pre} {'were' if pre != 1 else 'was'} already failing before this change",
                            detail))
    elif run.status == "passed":
        n = run.passed
        w._append(Highlight("gate_pass", f"Tests passed ({n})" if n else "The repository's tests passed", detail))
    elif run.status == "failed":
        bad = (run.failed or 0) + (run.errors or 0)
        what = f" ({bad} of {bad + (run.passed or 0)})" if bad else ""
        if pre and bad >= pre:
            what = f" ({bad - pre} new, {pre} already failing before)"
        w._append(Highlight("gate_fail", f"Tests failed{what}" + (" — code0 is fixing them" if fixing else ""),
                            detail))
    else:
        w._append(Highlight("note", f"The tests weren't run: {run.note or run.status}", detail))


def _run_repo_tests(w: BuildWorker, command: str | None, *, fixing_left: bool, base_sha: str = "",
                    baseline: _Baseline | None = None) -> tuple[TestRun, list[str] | None]:
    """Run the repository's tests; when they fail, find out (once) which failures were already there at
    ``base_sha`` → ``(run, new_ids)`` (``new_ids`` None = not told apart)."""
    if not command:
        rule = detect(w.ws).rule
        return TestRun(command=None, status="none", note=rule), None
    run = run_tests(w.ws, command, env=repo_command_env(w), should_stop=w._should_stop)
    baseline = baseline if baseline is not None else _Baseline()
    if run.status == "failed" and run.failed_ids and not baseline.tried and not w._should_stop():
        baseline.tried = True
        w._append(Highlight("note", "Checking which failures were already there before the change",
                            {"stage": "repo_baseline"}))
        try:
            baseline.failing, baseline.note = baseline_failures(
                w.ws, base_sha, command, framework_of(run.failed_ids), run.failed_ids,
                env=repo_command_env(w), should_stop=w._should_stop)
        except Exception:  # noqa: BLE001 — the baseline never fails a build
            log.warning("baseline_crashed", extra={"build_id": w.build_id}, exc_info=True)
            baseline.failing, baseline.note = None, None
        if baseline.note:
            w._append(Highlight("note", baseline.note, {"stage": "repo_baseline"}))
    run, new = _classify(run, baseline)
    _test_highlight(w, run, fixing=fixing_left and run.status == "failed")
    return run, new


def _fix_scope(new_ids: list[str] | None, pre_existing: int) -> str:
    """The sentence of the fix prompt that says which failures are the change's own."""
    if not new_ids:
        return ""
    shown = "\n".join(f"- {strip_user_tags(i)[:300]}" for i in new_ids[:30])
    more = f"\n- … and {len(new_ids) - 30} more" if len(new_ids) > 30 else ""
    out = f"These {len(new_ids)} failing test(s) are new — they passed before your change; fix them:\n{shown}{more}\n"
    if pre_existing:
        out += (f"The other {pre_existing} failure(s) in the output were already failing before your change: "
                f"they are out of scope, leave them alone.\n")
    return out


def _shots(w: BuildWorker, plan: RepoPlan | None, base_sha: str) -> tuple[list[ShotPair], str | None]:
    """Before/after screenshots of the plan's pages (``screens.capture``) uploaded as
    ``builds/<id>/shots/{before,after}-<n>.png`` → ``(pairs, shots_note)``; never raises."""
    if plan is None or (not plan.ui_change and not plan.pages):
        return [], "This change doesn't touch anything a person sees."
    if not plan.app_command:
        return [], "The plan didn't say how to start the app, so code0 couldn't take screenshots."
    if not plan.pages:
        return [], "The plan listed no pages to screenshot."
    w._append(Highlight("stage", SHOTS_STAGE_TITLE, {"stage": "repo_shots"}))
    out_dir = w.ws / ".code0" / "shots"
    shutil.rmtree(out_dir, ignore_errors=True)
    try:
        pairs, note = screens.capture(w.ws, base_sha, list(plan.pages), plan.app_command, out_dir,
                                      env=repo_command_env(w))
    except Exception:  # noqa: BLE001 — screenshots never fail a change
        log.warning("capture_crashed", extra={"build_id": w.build_id}, exc_info=True)
        return [], "code0 couldn't take screenshots."
    shots: list[ShotPair] = []
    for n, before, after in pairs:
        keys = (f"builds/{w.build_id}/shots/before-{n}.png", f"builds/{w.build_id}/shots/after-{n}.png")
        try:
            w.storage.put_file(keys[0], before)
            w.storage.put_file(keys[1], after)
        except (StorageError, OSError):
            log.warning("shot_upload_failed", extra={"build_id": w.build_id, "n": n}, exc_info=True)
            note = note or "Some screenshots couldn't be saved."
            continue
        page = plan.pages[n - 1]
        shots.append(ShotPair(label=page.label, path=page.path, before_key=keys[0], after_key=keys[1]))
    return shots, note


def _fix_rounds_from_state(w: BuildWorker) -> int:
    """Fix rounds already used before an interruption / usage-limit park (``state.json``), so a resume does
    not grant two more."""
    state = checkpoint.read_state(w.storage, w.build_id)
    try:
        return max(0, min(MAX_FIX_ROUNDS, int((state or {}).get("fix_rounds") or 0)))
    except (TypeError, ValueError):
        return 0


def _carry_fix_rounds(w: BuildWorker, current) -> None:
    """Every ``state.json`` this worker writes carries ``fix_rounds`` (``current()`` is read at capture time)."""
    state, captured = w._state, w._captured_state
    w._state = lambda: {**state(), "fix_rounds": current()}
    w._captured_state = lambda: {**captured(), "fix_rounds": current()}


def _post_result(w: BuildWorker, result: RepoResult) -> None:
    """``POST …/repo-result``; "The work wasn't saved yet." (409) → checkpoint again (forced) and retry."""
    attempt = 0
    while True:
        try:
            w.api.repo_result(result.model_dump(mode="json"))
            return
        except ApiRejected as e:
            if e.status != 409 or attempt >= RESULT_RETRIES:
                raise
            attempt += 1
            log.warning("repo_result_not_saved", extra={"build_id": w.build_id, "attempt": attempt})
            w._final_checkpoint(force=True)


def run_change(w: BuildWorker) -> str:
    """The change session (module doc). → the build's final status from this worker's view (``publishing``
    once the result is stored)."""
    from code0.worker.session import _Stop

    rc = w.build.repo_change or {}
    base_sha, branch = str(rc.get("base_sha") or ""), str(rc.get("branch") or f"code0/{w.build_id}")
    plan: RepoPlan | None = None
    if isinstance(rc.get("plan"), dict):
        try:
            plan = RepoPlan.model_validate(rc["plan"])
        except Exception:  # noqa: BLE001 — the service validated it; a drifted schema is not fatal here
            plan = None
    command = rc.get("test_command") or None
    prompt, kind, resume_id, fresh = _start_change(w, rc)
    rounds = 0
    _carry_fix_rounds(w, lambda: rounds)
    w.checkpointer = Checkpointer(w.ws, w.build_id, w.storage, w._state, on_bundle=w._register_checkpoint)
    fresh_fallback = resume_id is not None
    transient = 0
    rounds = _fix_rounds_from_state(w)         # the lambda above reads this same variable
    summary_text: str | None = None
    baseline = _Baseline()

    while True:
        out = _change_session(w, prompt, resume_id, kind)
        if fresh_fallback:
            fresh_fallback = False
            if out.kind == "error" and not out.result.init_event:
                w._append(Highlight("note", "Couldn't reopen the Claude session — continuing in a new one",
                                    {"from": "checkpoint"}))
                prompt, kind, resume_id = fresh, "repo_change", None
                continue
        resume_id = out.result.session_id or w.session_id or resume_id
        if out.kind == "stopped":
            return w._stopped()
        if out.kind == "usage_limit":
            assert out.signal is not None
            return w.pause_and_exit(out.signal, w._limit_fallbacks)
        if out.kind == "transient":
            if transient >= MAX_TRANSIENT:
                return w._fail(FailureKind.transient_exhausted)
            transient += 1
            w._transients = transient
            delay = TRANSIENT_BASE_S * 2 ** transient
            w._append(Highlight("note", f"Claude's service is busy — retrying in {max(1, round(delay / 60))} min",
                                {"retry": transient}))
            if w.wait(delay):
                raise _Stop
            w.extractor.resume_reason = "Resumed after a Claude service error"
            prompt, kind = ((prompts.render("resume_after_limit"), "resume") if resume_id else (fresh, "repo_change"))
            continue
        if out.kind != "success":
            failure = failures.classify(out.result)
            return w._fail(failure.kind, reason=failure.reason, extra_tail=out.result.stderr_tail)

        # -- the session says it is done: commit what it left, check there is something, run the tests ------
        try:
            _commit_leftovers(w, branch)
        except Exception:  # noqa: BLE001 — a branch the session left in a state git refuses to leave
            log.error("change_branch_unusable", extra={"build_id": w.build_id}, exc_info=True)
            return w._fail(FailureKind.internal, reason="code0 couldn't get back onto the change branch.")
        if _commits_since(w.ws, base_sha, branch) == 0:
            return w._fail(FailureKind.no_changes)
        text = str(out.result.result_event.get("result") or "")
        summary_text = extract_summary(text) or summary_text
        w._append(Highlight("stage", TEST_STAGE_TITLE, {"stage": "repo_test"}))
        tests, new_ids = _run_repo_tests(w, command, fixing_left=rounds < MAX_FIX_ROUNDS, base_sha=base_sha,
                                         baseline=baseline)
        if w._should_stop():
            return w._stopped()
        if tests.status == "failed" and rounds < MAX_FIX_ROUNDS and resume_id:
            rounds += 1
            w._append(Highlight("note", f"Tests failed — asking the agent to fix them ({rounds} of {MAX_FIX_ROUNDS})",
                                {"repair": rounds}))
            w.extractor.resume_reason = "Resumed to fix the tests"
            w._append(Highlight("stage", CHANGE_STAGE_TITLE, {"stage": "repo_work"}))
            prompt = prompts.render("repo_tests_failed", command=command or "", round=rounds,
                                    tail=strip_user_tags(tests.tail or ""),
                                    scope=_fix_scope(new_ids, tests.pre_existing or 0))
            kind = "repo_fix"
            continue
        break

    # -- screenshots, the final checkpoint, the result -------------------------------------------------------
    shots, shots_note = _shots(w, plan, base_sha)
    if w._should_stop():
        return w._stopped()
    w._final_checkpoint(force=True)
    head = git(w.ws, "rev-parse", f"refs/heads/{branch}").stdout.strip()
    summary = (summary_text or (plan.summary if plan is not None else "") or "code0 made the change.")[:SUMMARY_MAX]
    result = RepoResult(head_sha=head, summary=summary, risks=_risks(summary_text or ""), tests=tests,
                        shots=shots, shots_note=shots_note)
    w._flush_log()
    w._flush_events()
    _post_result(w, result)
    log.info("repo_result_posted", extra={"build_id": w.build_id, "tests": tests.status, "shots": len(shots),
                                          "fix_rounds": rounds})
    w._ended.set()      # the service retired the token and freed the slot: nothing more to send
    return "publishing"
