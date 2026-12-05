"""Slice 2C — resume from checkpoint in a NEW worker process (spec/agent.md §4.6).

The headline test is a real local restore: dispatcher → LocalRunner → ``python -m code0.worker`` →
fake CLI that commits twice; the worker's process group is SIGKILLed after the 2nd commit's
checkpoint; the watchdog detects the dead worker and re-queues the build; the workspace and the
``~/.claude`` (``CLAUDE_CONFIG_DIR``) project dir are wiped (a new machine); a new worker restores the
bundle + session snapshot and runs ``claude --resume <session_id>`` with ``resume_from_checkpoint.md``.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
from pathlib import Path

from code0.storage import bundle_key, session_key, state_key

RESUME_PHRASE = "You were interrupted: the machine running this build stopped."


def _commit_events(h, build_id):
    return [e for e in h.build_events(build_id) if e["kind"] == "commit"]


def _git(ws, *args):
    from code0.worker.workspace import git

    return git(Path(ws), *args).stdout.strip()


def _kill_cli_groups(build_id):
    """The fake CLI leads its own process group (cli.run_stream); a dead machine takes it too."""
    import subprocess

    out = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True).stdout
    for line in out.splitlines():
        if "fake_claude.py" in line and build_id in line:
            try:
                os.killpg(int(line.split()[0]), signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass


def _stage_titles(h, build_id):
    return [e["title"] for e in h.build_events(build_id) if e["kind"] == "stage"]


def test_killed_worker_resumes_from_checkpoint_in_a_new_process(fake_claude, queued_build_1b, h,
                                                                 monkeypatch, settings, tmp_path,
                                                                 live_server):
    from code0.builds import queue
    from code0.builds.runner import LocalRunner
    from code0.storage import get_storage
    from code0.worker import claude_session
    from code0.worker.workspace import workspace_dir

    monkeypatch.delenv("CODE0_WORKER_CMD", raising=False)
    live_server()            # the workers' internal API (CODE0_INTERNAL_URL: a free port, never 8001)
    fake_claude.use(h.STREAMS / "checkpoint_interrupted.jsonl",
                    resume=h.STREAMS / "checkpoint_resumed.jsonl")
    storage = get_storage()
    runner = LocalRunner()
    d = queue.Dispatcher(runner, storage=storage)
    b = queued_build_1b()
    ws = workspace_dir(b.id, settings)
    try:
        assert d.tick() == [b.id]
        first_ref = h.wait_for(lambda: h.build_row(b.id).runner_ref, timeout=10)

        # 2 commits, then the checkpoint of the 2nd commit (bundle + state + session snapshot)
        h.wait_for(lambda: len(_commit_events(h, b.id)) == 2, timeout=60)
        h.wait_for(lambda: (ws / "WIP-uncommitted.txt").exists(), timeout=20)
        head = _git(ws, "rev-parse", "HEAD")

        def checkpointed():
            raw = storage.get_bytes(state_key(b.id))
            st = json.loads(raw) if raw else {}
            return st.get("head") == head and st.get("phase") == 2 and storage.exists(session_key(b.id))
        h.wait_for(checkpointed, timeout=20)
        state = json.loads(storage.get_bytes(state_key(b.id)))
        assert state["claude_session_id"] == "fake-session-0001" and state["session_snapshot"] is True
        assert state["phase"] == 2 and state["stage"] == "phase" and state["resume_attempts"] == 0

        # the machine dies: SIGKILL the worker's whole process group (worker + fake CLI)
        pid = int(first_ref.split(":")[1])
        os.killpg(pid, signal.SIGKILL)
        _kill_cli_groups(b.id)
        h.wait_for(lambda: not runner.is_alive(first_ref), timeout=10)
        assert h.build_row(b.id).status == "running"

        # watchdog: dead worker + checkpoint → re-queued (not failed)
        d.watchdog()
        row = h.build_row(b.id)
        assert (row.status, row.failure_kind, row.resume_attempts) == ("queued", None, 1)
        status_evs = [e for e in h.build_events(b.id) if e["kind"] == "status"]
        assert status_evs[-1]["title"] == "Interrupted — resuming from the last checkpoint"
        assert status_evs[-1]["detail"]["status"] == "queued"

        # a new machine: no workspace, no ~/.claude project dir
        shutil.rmtree(ws)
        shutil.rmtree(claude_session.config_dir() / "projects")

        assert d.dispatch() == [b.id]
        second_ref = h.wait_for(lambda: (r := h.build_row(b.id).runner_ref) != first_ref and r,
                                timeout=10)
        final = h.wait_for(lambda: (r := h.build_row(b.id)).status in ("succeeded", "failed",
                                                                         "cancelled") and r,
                           timeout=120, interval=0.3)
        h.wait_for(lambda: not runner.is_alive(second_ref), timeout=20)
    finally:
        for ref in {h.build_row(b.id).runner_ref, locals().get("first_ref")} - {None}:
            runner.stop(ref)
        _kill_cli_groups(b.id)

    assert final.status == "succeeded", (final.failure_kind, final.output_tail)
    assert final.demo_status == "ready" and final.resume_attempts == 1

    # the new worker restored the bundle: earlier commits intact, HEAD main, WIP gone
    log = _git(ws, "log", "--format=%s")
    assert log.splitlines() == ["phase-1: handoff", "phase-1: todo API and page",
                                "scaffold: FastAPI + SQLite skeleton"]
    assert _git(ws, "symbolic-ref", "--short", "HEAD") == "main"
    assert not (ws / "WIP-uncommitted.txt").exists()
    assert _git(ws, "remote") == ""

    # …restored the session snapshot and resumed it with the resume prompt
    calls = fake_claude.calls()
    assert len(calls) == 2
    assert "--resume" not in calls[0]["argv"]
    argv = calls[1]["argv"]
    assert argv[argv.index("--resume") + 1] == "fake-session-0001"
    assert RESUME_PHRASE in calls[1]["stdin"] and "Do NOT redo committed phases" in calls[1]["stdin"]
    assert "phase-1: todo API and page" in calls[1]["stdin"]          # commit log in the prompt
    assert "code0 BUILD" not in calls[1]["stdin"]                      # --resume: no re-sent brief
    transcript = claude_session.find_transcript("fake-session-0001", ws)
    assert transcript is not None and transcript.parent == claude_session.project_dir(ws)

    # highlights: one `resumed`, no stage re-emitted from before the interruption
    evs = h.build_events(b.id)
    resumed = [e for e in evs if e["kind"] == "resumed"]
    assert [e["title"] for e in resumed] == ["Resumed from checkpoint"]
    assert resumed[0]["detail"]["session"] is True and resumed[0]["detail"]["commits"] == 2
    titles = _stage_titles(h, b.id)
    for once in ("Build started", "Spec written", "Skeleton built", "Phase 1 committed"):
        assert titles.count(once) == 1, (once, titles)
    assert [e["title"] for e in evs if e["kind"] == "commit"][-1] == "Saved progress: phase-1: handoff"
    assert evs[-1]["kind"] == "done"


def _make_checkpoint(b, storage, settings, h, *, with_session=True):
    """A workspace with 2 commits + a session transcript, checkpointed to ``storage``, then wiped."""
    from code0 import events
    from code0.db.engine import session_scope
    from code0.worker import claude_session, workspace
    from code0.worker.checkpoint import Checkpointer

    ws = workspace.prepare(b, "tok", settings)
    (ws / "spec").mkdir()
    (ws / "spec" / "roadmap.md").write_text("# Roadmap\n")
    workspace.git(ws, "add", "-A")
    workspace.git(ws, "commit", "-q", "-m", "scaffold: skeleton")
    shutil.copytree(h.STREAMS.parent / "mvp_fastapi", ws, dirs_exist_ok=True,
                    ignore=shutil.ignore_patterns(".venv", "data", "__pycache__"))
    workspace.git(ws, "add", "-A")
    workspace.git(ws, "commit", "-q", "-m", "phase-1: todo API")
    with session_scope() as s:
        events.append(s, b.id, "stage", "Build started", {"stage": "build_started"})
        events.append(s, b.id, "stage", "Spec written", {"stage": "spec", "milestone": "spec_written"})
        events.append(s, b.id, "commit", "Committed: scaffold: skeleton", {})
        events.append(s, b.id, "stage", "Skeleton built", {"stage": "scaffold",
                                                            "milestone": "skeleton_built"})
        events.append(s, b.id, "stage", "Phase 1 committed", {"stage": "phase", "phase": 1,
                                                               "milestone": "phase_1_committed"})
    if with_session:
        t = claude_session.project_dir(ws) / "fake-session-0001.jsonl"
        t.parent.mkdir(parents=True)
        t.write_text('{"type": "user"}\n')
    cp = Checkpointer(ws, b.id, storage, lambda: {"claude_session_id": "fake-session-0001",
                                                  "last_seq": 5, "stage": "phase"})
    assert cp.snapshot(force=True)
    shutil.rmtree(ws)
    shutil.rmtree(claude_session.config_dir() / "projects", ignore_errors=True)
    return ws


def test_resume_on_gcs_restores_bundle_and_session(fake_claude, running_build, live_server, h,
                                                   gcs_bucket_factory, fake_gcs, settings):
    """GcsBucket (fake GCS server) on the service: the bundle, state and session snapshot round-trip
    through GCS, the worker reaching them only through V4 signed URLs."""
    from code0.storage import set_storage

    fake_claude.use(h.STREAMS / "build_happy.jsonl", resume=h.STREAMS / "checkpoint_resumed.jsonl")
    b, token = running_build(claude_session_id="fake-session-0001", resume_attempts=1)
    storage = gcs_bucket_factory(background_flush=False,
                                 signing_credentials=fake_gcs.signing_credentials(),
                                 signed_url_endpoint=fake_gcs.url)
    set_storage(storage)
    live_server()
    ws = _make_checkpoint(b, storage, settings, h)
    names = {n for (_, n) in fake_gcs.objects}
    assert {bundle_key(b.id), state_key(b.id), session_key(b.id)} <= names

    status = h.run_worker(b.id, token, verify=h.VerifyStub([(True, None, "")]))

    assert status == "succeeded", h.last.output[-3000:]
    assert ("GET", session_key(b.id), 200) in fake_gcs.xml_requests
    assert _git(ws, "log", "--format=%s").splitlines() == ["phase-1: handoff", "phase-1: todo API",
                                                          "scaffold: skeleton"]
    [call] = fake_claude.calls()
    assert call["argv"][call["argv"].index("--resume") + 1] == "fake-session-0001"
    assert RESUME_PHRASE in call["stdin"]
    titles = [e["title"] for e in h.build_events(b.id)]
    assert titles.count("Resumed from checkpoint") == 1 and titles.count("Phase 1 committed") == 1
    assert "Resumed" not in titles                       # the CLI's init didn't add a second one


def test_resume_without_session_snapshot_starts_fresh_with_commit_context(
        fake_claude, running_build, live_server, h, settings, tmp_path):
    from code0.storage import get_storage

    live_server()
    scenario = tmp_path / "scenario"
    scenario.mkdir()
    shutil.copy(h.STREAMS / "checkpoint_resumed.jsonl", scenario / "call_1.jsonl")
    fake_claude.use(scenario)
    b, token = running_build(claude_session_id="fake-session-0001", resume_attempts=1)
    ws = _make_checkpoint(b, get_storage(), settings, h, with_session=False)
    assert not get_storage().exists(session_key(b.id))

    status = h.run_worker(b.id, token, verify=h.VerifyStub([(True, None, "")]))

    assert status == "succeeded"
    [call] = fake_claude.calls()
    assert "--resume" not in call["argv"]
    assert "code0 BUILD" in call["stdin"] and RESUME_PHRASE in call["stdin"]  # brief + resume context
    assert "phase-1: todo API" in call["stdin"] and "scaffold: skeleton" in call["stdin"]
    assert _git(ws, "log", "-n1", "--format=%s") == "phase-1: handoff"
    resumed = [e for e in h.build_events(b.id) if e["kind"] == "resumed"]
    assert len(resumed) == 1 and resumed[0]["detail"]["session"] is False


def test_unusable_session_falls_back_to_a_fresh_session(fake_claude, running_build, live_server, h,
                                                        settings, tmp_path, monkeypatch):
    """The snapshot restores but ``--resume`` dies before its init → one fresh session, not a failure."""
    from code0.storage import get_storage
    from code0.worker import checkpoint

    live_server()
    scenario = tmp_path / "scenario"
    scenario.mkdir()
    shutil.copy(h.STREAMS / "checkpoint_resumed.jsonl", scenario / "call_2.jsonl")
    (scenario / "call_1.jsonl").write_text('{"_stderr": "No conversation found"}\n{"_exit": 1}\n')
    fake_claude.use(scenario)
    b, token = running_build(claude_session_id="fake-session-0001", resume_attempts=1)
    _make_checkpoint(b, get_storage(), settings, h)

    status = h.run_worker(b.id, token, verify=h.VerifyStub([(True, None, "")]))

    assert status == "succeeded"
    first, second = fake_claude.calls()
    assert "--resume" in first["argv"] and "--resume" not in second["argv"]
    assert "code0 BUILD" in second["stdin"] and RESUME_PHRASE in second["stdin"]
    titles = [e["title"] for e in h.build_events(b.id)]
    assert "Couldn't reopen the Claude session — continuing in a new one" in titles
    assert checkpoint.load_state(get_storage(), b.id)["claude_session_id"] == "fake-session-0001"
