"""Slice 3D — the worker's hint & retry path (spec/agent.md §4.7) with the fake CLI, real Postgres,
real git, real LocalBucket storage and real session snapshots (``CLAUDE_CONFIG_DIR`` in tmp).

Each test fails a build first through the real worker (a DB-less subprocess over the internal API,
slice 4B), retries it through ``queue.retry`` (or the API), dispatches it through the real
``Dispatcher`` (fake runner → the one-time claim code; the claim hands the retry over and clears
``retry_pending`` server-side) and runs the worker again
— on a "new machine" (workspace and ``~/.claude`` projects wiped) unless the test is about the local
workspace. The headline test does the whole thing across processes (LocalRunner + ``python -m
code0.worker``) with the real demo check."""

from __future__ import annotations

import json
import logging
import shutil
from pathlib import Path

import pytest

from code0.storage import bundle_key, session_key, state_key

HINT = "The unlock word is mango.\nPut it on the home page."
RETRY_PHRASE = "code0 RETRY — build"
BUILD_PHRASE = "code0 BUILD"


class TokenRunner:
    """Records the one-time claim code the dispatcher hands a worker; never starts a process."""

    def __init__(self):
        self.tokens: dict[str, str] = {}
        self.alive: set[str] = set()

    def start(self, build_id, env):
        assert env["CODE0_STORAGE"] == "service" and "CODE0_BUILD_TOKEN" not in env
        self.tokens[build_id] = env["CODE0_BUILD_CLAIM"]
        ref = f"local:{4000 + len(self.tokens)}"
        self.alive.add(ref)
        return ref

    def is_alive(self, ref):
        return ref in self.alive

    def stop(self, ref):
        self.alive.discard(ref)


def _git(ws, *args):
    from code0.worker.workspace import git

    return git(Path(ws), *args).stdout.strip()


def _retry(build_id, hint=HINT, name="Ana"):
    from code0.builds import queue
    from code0.db.engine import session_scope

    with session_scope() as s:
        queue.retry(s, queue.lock_build(s, build_id), hint, user_id=None, user_name=name)


def _dispatch(build_id) -> str:
    """The real dispatcher starts the retried build; returns the new one-time claim code."""
    from code0.builds import queue

    from sqlalchemy import update

    from code0.db.engine import session_scope
    from code0.db.models import Build

    runner = TokenRunner()
    assert queue.Dispatcher(runner).dispatch() == [build_id]
    # The worker the test then starts is "the execution": the claim only accepts an unset runner_ref
    # or one naming the claiming process, and the fake runner never knew that process's pid.
    with session_scope() as s:
        s.execute(update(Build).where(Build.id == build_id).values(runner_ref=None))
    return runner.tokens[build_id]


def _new_machine(ws):
    from code0.worker import claude_session

    shutil.rmtree(ws, ignore_errors=True)
    shutil.rmtree(claude_session.config_dir() / "projects", ignore_errors=True)


def _hint_in_user_text(stdin: str) -> bool:
    return f"<user_text>{HINT}</user_text>" in stdin


def _retry_calls(h):
    """``event=claude_call`` lines of kind ``retry`` in the last worker run's log."""
    return [r for r in h.last.log_events("claude_call") if r.get("kind") == "retry"]


def _mcp_token(ws) -> str:
    mcp = json.loads((Path(ws) / ".code0" / "mcp.json").read_text())
    return mcp["mcpServers"]["code0"]["env"]["CODE0_BUILD_TOKEN"]


def _scenario(tmp_path, h, **calls) -> Path:
    d = tmp_path / "scenario"
    d.mkdir(exist_ok=True)
    for name, src in calls.items():
        target = d / f"{name}.jsonl"
        if isinstance(src, Path):
            shutil.copy(src, target)
        else:
            target.write_text(src)
    return d


BLOCKED_NO_COMMIT = (
    '{"type": "system", "subtype": "init", "session_id": "{{session_id}}", "model": "fake", '
    '"tools": [], "mcp_servers": []}\n'
    '{"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", '
    '"text": "I cannot start without the unlock word."}]}, "parent_tool_use_id": null, '
    '"session_id": "{{session_id}}"}\n'
    '{"_write": {"file_path": "NOTES.md", "content": "uncommitted notes\\n"}}\n'
    '{"type": "result", "subtype": "success", "is_error": false, "num_turns": 1, '
    '"result": "CODE0_BLOCKED unlock word missing", "session_id": "{{session_id}}"}\n')

COMMIT_THEN_CRASH = (
    '{"type": "system", "subtype": "init", "session_id": "{{session_id}}", "model": "fake", '
    '"tools": [], "mcp_servers": []}\n'
    '{"_write": {"file_path": "spec/roadmap.md", "content": "# Roadmap\\n"}}\n'
    '{"_commit": "scaffold: spec and skeleton"}\n'
    '{"_stderr": "fatal: the CLI crashed (simulated)"}\n'
    '{"_exit": 1}\n')


# ---- agent_blocked after one commit: --resume with the hint --------------------------------------------


def test_blocked_build_retries_with_resume_and_hint_and_succeeds(fake_claude, running_build, h,
                                                                 settings, caplog):
    from code0.storage import get_storage
    from code0.worker import claude_session
    from code0.worker.workspace import workspace_dir

    fake_claude.use(h.STREAMS / "build_blocked.jsonl", resume=h.STREAMS / "retry_success.jsonl")
    b, token = running_build()
    assert h.run_worker(b.id, token) == "failed"
    row = h.build_row(b.id)
    assert row.failure_kind == "agent_blocked"
    storage = get_storage()
    assert {storage.exists(k) for k in (bundle_key(b.id), state_key(b.id), session_key(b.id))} == {True}
    ws = workspace_dir(b.id, settings)
    first_head = _git(ws, "rev-parse", "HEAD")

    _retry(b.id)
    token2 = _dispatch(b.id)
    assert token2 != token
    _new_machine(ws)
    caplog.set_level(logging.INFO)
    status = h.run_worker(b.id, token2, verify=h.VerifyStub([(True, None, "")]))

    assert status == "succeeded", h.build_row(b.id).output_tail
    first, second = fake_claude.calls()
    assert "--resume" not in first["argv"]
    argv = second["argv"]
    assert argv[argv.index("--resume") + 1] == "fake-session-0001"
    stdin = second["stdin"]
    assert stdin.startswith(f"{RETRY_PHRASE} {b.id}, attempt 1.")
    assert _hint_in_user_text(stdin) and BUILD_PHRASE not in stdin
    assert "failed: The build agent got stuck: the brief requires a paid SMS gateway " \
           "(code0 failure kind: agent_blocked)" in stdin
    assert "scaffold: spec and skeleton" in stdin                       # the commit log
    assert len(_retry_calls(h)) == 1                              # CLI call kind `retry`

    # earlier commit intact underneath the retry's commit; restored on the new machine
    assert _git(ws, "log", "--format=%s").splitlines() == [
        "phase-1: todo MVP (with the hint applied)", "scaffold: spec and skeleton"]
    assert _git(ws, "rev-parse", "HEAD~1") == first_head
    assert claude_session.find_transcript("fake-session-0001", ws) is not None

    final = h.build_row(b.id)
    assert final.retry_pending is False and final.retry_count == 1 and final.demo_status == "ready"
    assert final.failure_kind is None and final.finished_at is not None
    evs = h.build_events(b.id)
    resumed = [e for e in evs if e["kind"] == "resumed"]
    assert [e["title"] for e in resumed] == ["Retrying with your hint"]
    assert resumed[0]["detail"] == {"from": "retry", "retry": 1, "session": True, "commits": 1}
    titles = [e["title"] for e in evs]
    for once in ("Build started", "Spec written", "Skeleton built"):
        assert titles.count(once) == 1, (once, titles)
    i_retry = next(i for i, e in enumerate(evs) if e["kind"] == "retry")
    after = evs[i_retry:]
    assert any(e["kind"] == "gate_pass" for e in after) and any(e["kind"] == "commit" for e in after)
    assert [e["kind"] for e in evs[-2:]] == ["status", "done"]
    assert [e["detail"]["status"] for e in evs if e["kind"] == "status"][-4:] == [
        "failed", "queued", "running", "succeeded"]


# ---- crashed: fresh session on the restored repo ---------------------------------------------------------


def test_crashed_build_retries_in_a_fresh_session_on_the_restored_repo(fake_claude, running_build, h,
                                                                        settings, tmp_path, caplog):
    from code0.worker.workspace import workspace_dir

    scenario = _scenario(tmp_path, h, call_1=COMMIT_THEN_CRASH,
                         call_2=h.STREAMS / "retry_success.jsonl")
    fake_claude.use(scenario)
    b, token = running_build()
    assert h.run_worker(b.id, token) == "failed"
    assert h.build_row(b.id).failure_kind == "crashed"
    ws = workspace_dir(b.id, settings)

    _retry(b.id)
    token2 = _dispatch(b.id)
    _new_machine(ws)
    caplog.set_level(logging.INFO)
    status = h.run_worker(b.id, token2, verify=h.VerifyStub([(True, None, "")]))

    assert status == "succeeded", h.build_row(b.id).output_tail
    _, second = fake_claude.calls()
    assert "--resume" not in second["argv"]
    stdin = second["stdin"]
    # the build prompt, then the retry prompt
    assert BUILD_PHRASE in stdin and RETRY_PHRASE in stdin
    assert stdin.index(BUILD_PHRASE) < stdin.index(RETRY_PHRASE)
    assert _hint_in_user_text(stdin) and "(code0 failure kind: crashed)" in stdin
    assert "scaffold: spec and skeleton" in stdin
    assert len(_retry_calls(h)) == 1
    assert _git(ws, "log", "--format=%s").splitlines() == [
        "phase-1: todo MVP (with the hint applied)", "scaffold: spec and skeleton"]
    resumed = [e for e in h.build_events(b.id) if e["kind"] == "resumed"]
    assert resumed[-1]["detail"] == {"from": "retry", "retry": 1, "session": False, "commits": 1}


# ---- failed before any commit ------------------------------------------------------------------------------


def test_failure_before_the_first_commit_still_saves_state_and_session(fake_claude, running_build, h,
                                                                        tmp_path):
    from code0.storage import get_storage
    from code0.worker import checkpoint

    fake_claude.use(_scenario(tmp_path, h, call_1=BLOCKED_NO_COMMIT))
    b, token = running_build()
    assert h.run_worker(b.id, token) == "failed"
    storage = get_storage()
    assert not storage.exists(bundle_key(b.id))
    assert storage.exists(session_key(b.id))
    state = json.loads(storage.get_bytes(state_key(b.id)))
    assert state["claude_session_id"] == "fake-session-0001" and state["head"] is None
    assert state["session_snapshot"] is True
    # no bundle → still no interruption-resume checkpoint
    assert checkpoint.load_state(storage, b.id) is None
    assert checkpoint.has_checkpoint(storage, b.id) is False
    assert checkpoint.read_state(storage, b.id)["claude_session_id"] == "fake-session-0001"


def test_failed_before_any_commit_retries_with_a_fresh_workspace(fake_claude, running_build, h,
                                                                  settings, tmp_path):
    from code0.worker.workspace import workspace_dir

    fake_claude.use(_scenario(tmp_path, h, call_1=BLOCKED_NO_COMMIT),
                    resume=h.STREAMS / "retry_success.jsonl")
    b, token = running_build()
    assert h.run_worker(b.id, token) == "failed"
    ws = workspace_dir(b.id, settings)

    _retry(b.id)
    token2 = _dispatch(b.id)
    _new_machine(ws)                       # Cloud Run: nothing local survives
    status = h.run_worker(b.id, token2, verify=h.VerifyStub([(True, None, "")]))

    assert status == "succeeded", h.build_row(b.id).output_tail
    _, second = fake_claude.calls()
    # agent_blocked is session-level and the pre-commit snapshot restored the transcript → --resume
    assert second["argv"][second["argv"].index("--resume") + 1] == "fake-session-0001"
    assert _hint_in_user_text(second["stdin"]) and "(no commits)" in second["stdin"]
    assert _git(ws, "log", "--format=%s").splitlines() == ["phase-1: todo MVP (with the hint applied)"]
    assert not (ws / "NOTES.md").exists()                              # a fresh, empty workspace
    from code0.builds import queue

    # prepare rewrote .code0/ with the token minted at this attempt's claim (now retired)
    assert h.build_row(b.id).bridge_token_hash == queue.RETIRED_PREFIX + queue.hash_token(_mcp_token(ws))
    resumed = [e for e in h.build_events(b.id) if e["kind"] == "resumed"]
    assert resumed[-1]["detail"] == {"from": "retry", "retry": 1, "session": True, "commits": 0}


def test_failed_before_any_commit_reuses_the_local_git_workspace(fake_claude, running_build, h,
                                                                 settings, tmp_path):
    """LocalRunner: no bundle, but the old workspace is a git repo → kept (with its files)."""
    from code0.storage import get_storage
    from code0.worker.workspace import workspace_dir

    fake_claude.use(_scenario(tmp_path, h, call_1=BLOCKED_NO_COMMIT),
                    resume=h.STREAMS / "retry_success.jsonl")
    b, token = running_build()
    assert h.run_worker(b.id, token) == "failed"
    ws = workspace_dir(b.id, settings)
    (Path(get_storage().root) / session_key(b.id)).unlink()            # no snapshot in storage

    _retry(b.id)
    token2 = _dispatch(b.id)
    status = h.run_worker(b.id, token2, verify=h.VerifyStub([(True, None, "")]))

    assert status == "succeeded", h.build_row(b.id).output_tail
    _, second = fake_claude.calls()
    assert "--resume" in second["argv"]          # the local transcript is still there
    assert (ws / "NOTES.md").read_text() == "uncommitted notes\n"


def test_session_level_failure_without_a_transcript_runs_fresh(fake_claude, running_build, h,
                                                              settings, tmp_path):
    from code0.storage import get_storage
    from code0.storage.local import LocalBucket
    from code0.worker.workspace import workspace_dir

    scenario = _scenario(tmp_path, h, call_1=h.STREAMS / "build_blocked.jsonl",
                         call_2=h.STREAMS / "retry_success.jsonl")
    fake_claude.use(scenario)
    b, token = running_build()
    assert h.run_worker(b.id, token) == "failed"
    storage = get_storage()
    assert isinstance(storage, LocalBucket)
    (Path(storage.root) / session_key(b.id)).unlink()                  # snapshot lost
    _retry(b.id)
    token2 = _dispatch(b.id)
    _new_machine(workspace_dir(b.id, settings))
    assert h.run_worker(b.id, token2, verify=h.VerifyStub([(True, None, "")])) == "succeeded"
    _, second = fake_claude.calls()
    assert "--resume" not in second["argv"]
    assert BUILD_PHRASE in second["stdin"] and _hint_in_user_text(second["stdin"])


# ---- --resume dies before init → one fresh session ---------------------------------------------------------


def test_resume_failing_before_init_falls_back_once_to_a_fresh_session(fake_claude, running_build, h,
                                                                       settings, tmp_path, caplog):
    from code0.worker.workspace import workspace_dir

    scenario = _scenario(tmp_path, h, call_1=h.STREAMS / "build_blocked.jsonl",
                         call_2='{"_stderr": "No conversation found with session ID: x"}\n{"_exit": 1}\n',
                         call_3=h.STREAMS / "retry_success.jsonl")
    fake_claude.use(scenario)
    b, token = running_build()
    assert h.run_worker(b.id, token) == "failed"
    _retry(b.id)
    token2 = _dispatch(b.id)
    _new_machine(workspace_dir(b.id, settings))
    caplog.set_level(logging.INFO)
    status = h.run_worker(b.id, token2, verify=h.VerifyStub([(True, None, "")]))

    assert status == "succeeded", h.build_row(b.id).output_tail
    _, resume, fresh = fake_claude.calls()
    assert "--resume" in resume["argv"] and _hint_in_user_text(resume["stdin"])
    assert "--resume" not in fresh["argv"]
    assert BUILD_PHRASE in fresh["stdin"] and _hint_in_user_text(fresh["stdin"])
    assert len(_retry_calls(h)) == 2                              # both calls are kind `retry`
    notes = [e for e in h.build_events(b.id) if e["kind"] == "note"
             and e["title"] == "Couldn't reopen the Claude session — continuing in a new one"]
    assert len(notes) == 1 and notes[0]["detail"] == {"from": "retry"}


def test_resume_and_fresh_both_failing_ends_failed_with_the_new_reason(fake_claude, running_build, h,
                                                                      settings, tmp_path):
    """The fallback happens once; after that the normal failure taxonomy applies."""
    from code0.worker.workspace import workspace_dir

    dead = '{"_stderr": "No conversation found with session ID: x"}\n{"_exit": 1}\n'
    scenario = _scenario(tmp_path, h, call_1=h.STREAMS / "build_blocked.jsonl", call_2=dead,
                         call_3=dead)
    fake_claude.use(scenario)
    b, token = running_build()
    assert h.run_worker(b.id, token) == "failed"
    _retry(b.id)
    token2 = _dispatch(b.id)
    _new_machine(workspace_dir(b.id, settings))
    assert h.run_worker(b.id, token2) == "failed"
    assert len(fake_claude.calls()) == 3
    row = h.build_row(b.id)
    assert row.failure_kind == "crashed" and row.retry_count == 1 and row.retry_pending is False
    assert row.hints[0]["failure_kind"] == "agent_blocked"
    # the second failure can be retried again
    _retry(b.id, "try the plain stack")
    assert h.build_row(b.id).hints[-1]["failure_kind"] == "crashed"


# ---- across processes: API retry → dispatcher → LocalRunner → worker → real demo check -----------------


@pytest.mark.timeout(240)
async def test_api_retry_runs_in_a_new_worker_process_to_succeeded(fake_claude, running_build, h,
                                                                   settings, client, sign_in,
                                                                   monkeypatch):
    import asyncio

    from code0.builds import queue
    from code0.builds.runner import LocalRunner
    from code0.db.engine import session_scope
    from code0.db.models import Build
    from code0.worker.workspace import workspace_dir

    monkeypatch.delenv("CODE0_WORKER_CMD", raising=False)
    h.harness.ensure_server()   # the workers' internal API (a free port, never a dev server's 8001)
    fake_claude.use(h.STREAMS / "build_blocked.jsonl", resume=h.STREAMS / "retry_success.jsonl")
    e = sign_in("editor")
    b, token = running_build()
    with session_scope() as s:
        s.get(Build, b.id).created_by = e.user_id
    assert h.run_worker(b.id, token) == "failed"
    ws = workspace_dir(b.id, settings)

    r = await client.post(f"/api/builds/{b.id}/retry", json={"hint": HINT},
                          headers=e.cookie_header | e.headers)
    assert r.status_code == 202 and r.json()["status"] == "queued"
    _new_machine(ws)
    runner = LocalRunner()
    d = queue.Dispatcher(runner)
    ref = None
    try:
        assert await asyncio.to_thread(d.tick) == [b.id]
        ref = await asyncio.to_thread(h.wait_for, lambda: h.build_row(b.id).runner_ref, 10)
        final = await asyncio.to_thread(
            h.wait_for, lambda: (x := h.build_row(b.id)).status in ("succeeded", "failed",
                                                                    "cancelled") and x,
            180, 0.3)
        await asyncio.to_thread(h.wait_for, lambda: not runner.is_alive(ref), 30)
    finally:
        if ref:
            runner.stop(ref)
    assert final.status == "succeeded", (final.failure_kind, final.output_tail)
    assert final.demo_status == "ready" and final.retry_count == 1 and final.retry_pending is False
    assert final.attempt_started_at > final.started_at
    assert _git(ws, "log", "--format=%s").splitlines() == [
        "phase-1: todo MVP (with the hint applied)", "scaffold: spec and skeleton"]
    calls = fake_claude.calls()
    assert len(calls) == 2 and "--resume" in calls[1]["argv"] and _hint_in_user_text(calls[1]["stdin"])
    d2 = (await client.get(f"/api/builds/{b.id}", headers=e.cookie_header)).json()
    assert d2["status"] == "succeeded" and d2["demo_url"] == f"http://127.0.0.1:8002/apps/{b.id}/"  # Phase 5
    assert d2["partial_demo"] is None and d2["can_retry"] is False
    assert [x["hint"] for x in d2["hints"]] == [HINT]
