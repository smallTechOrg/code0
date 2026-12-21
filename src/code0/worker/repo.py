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

Runs in the worker process: no database imports.
"""

from __future__ import annotations

import shutil
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any

from code0 import prompts
from code0.claude import cli, limits
from code0.db.models import FailureKind
from code0.logging import get_logger
from code0.repo.schema import RepoPlan, extract_plan
from code0.storage.base import StorageError, base_bundle_key, bundle_key
from code0.usertext import strip_user_tags
from code0.worker import failures, screens, workspace
from code0.worker.api import ApiRejected
from code0.worker.highlights import Extractor, Highlight
from code0.worker.repotests import Detected, detect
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
        "--disallowedTools", *PLAN_DISALLOWED, "--strict-mcp-config"]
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


def run_change(w: BuildWorker) -> str:
    raise NotImplementedError("R3-F: the change session")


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
