"""Phase 5 slice 5F (H3): usage-limit pause = checkpoint and exit, with the real worker (spec/agent.md
§4.10; spec/architecture.md → "Usage-limit pause = checkpoint and exit").

Dispatcher → LocalRunner → ``python -m code0.worker`` → fake CLI that commits once, writes an
uncommitted file (and edits a committed one), then hits a usage limit. The worker pauses, saves the
uncommitted work as ``refs/code0/wip``, checkpoints, parks the build and exits 0. The watchdog leaves
the parked build alone; after ``paused_until`` (test-shortened) and the limit's reset, the scheduler
tick re-dispatches it on a "new machine" (workspace and ``~/.claude`` projects wiped): the claim says
``after_limit``, the new worker restores the bundle, the session snapshot and the uncommitted work and
runs ``claude --resume <session_id>`` with ``resume_after_limit.md`` until the build succeeds.
"""

from __future__ import annotations

import json
import shutil
from datetime import timedelta
from pathlib import Path

from sqlalchemy import update

from code0 import prompts
from code0.storage import bundle_key

RESUME_AFTER_LIMIT = prompts.render("resume_after_limit")
WIP_TEXT = "work in progress, never committed\n"
ROADMAP_V1 = "# Roadmap\n\n## Phase 1\nTodo API + page\n"
ROADMAP_WIP = "# Roadmap\n\n## Phase 1\nTodo API + page (edited, not committed)\n"


def _limit_stream(path: Path) -> Path:
    lines = [
        {"type": "system", "subtype": "init", "cwd": "<redacted>", "session_id": "{{session_id}}",
         "tools": ["Task", "Bash", "Write"], "model": "claude-opus-5-5",
         "mcp_servers": [{"name": "code0", "status": "connected", "source": "dynamic"}],
         "permissionMode": "bypassPermissions"},
        {"type": "assistant", "message": {"role": "assistant", "content": [
            {"type": "text", "text": "Writing the spec first."}]},
         "parent_tool_use_id": None, "session_id": "{{session_id}}"},
        {"_write": {"file_path": "spec/roadmap.md", "content": ROADMAP_V1}},
        {"_commit": "scaffold: spec and skeleton"},
        {"_write": {"file_path": "WIP-uncommitted.txt", "content": WIP_TEXT}},
        {"_write": {"file_path": "spec/roadmap.md", "content": ROADMAP_WIP}},
        {"type": "rate_limit_event", "rate_limit_info": {
            "status": "rejected", "resetsAt": "{{now+2}}", "rateLimitType": "five_hour"},
         "session_id": "{{session_id}}"},
        {"type": "result", "subtype": "success", "is_error": True, "num_turns": 3,
         "duration_ms": 9000, "result": "API request rejected (rate limit)",
         "session_id": "{{session_id}}"},
    ]
    text = "\n".join(json.dumps(line) for line in lines).replace('"{{now+2}}"', "{{now+2}}")
    path.write_text(text + "\n")
    return path


def _git(ws, *args):
    from code0.worker.workspace import git

    return git(Path(ws), *args).stdout.strip()


def _statuses(h, build_id):
    return [e["detail"]["status"] for e in h.build_events(build_id) if e["kind"] == "status"]


def _worker_log_events(settings, build_id, event):
    from code0.builds.runner import worker_log_path

    out = []
    for line in worker_log_path(build_id, settings).read_text(errors="replace").splitlines():
        if line.startswith("{"):
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if rec.get("event") == event:
                out.append(rec)
    return out


def test_limit_parks_the_build_and_a_tick_resumes_it_with_the_uncommitted_work(
        fake_claude, queued_build_1b, h, monkeypatch, settings, tmp_path, live_server):
    from code0.builds import queue, tick
    from code0.builds.runner import LocalRunner, get_runner
    from code0.db.engine import session_scope
    from code0.db.models import Build, ClaudePoolStatus, utcnow
    from code0.storage import get_storage
    from code0.worker import claude_session
    from code0.worker.workspace import workspace_dir

    monkeypatch.delenv("CODE0_WORKER_CMD", raising=False)
    live_server()            # the workers' internal API (CODE0_INTERNAL_URL: a free port, never 8001)
    fake_claude.use(_limit_stream(tmp_path / "limit_wip.jsonl"),
                    resume=h.STREAMS / "build_resume_ok.jsonl")
    storage = get_storage()
    runner = LocalRunner()
    d = queue.Dispatcher(runner, storage=storage)
    b = queued_build_1b()
    ws = workspace_dir(b.id, settings)
    tick.reset_state()
    try:
        assert d.tick() == [b.id]
        first_ref = h.wait_for(lambda: h.build_row(b.id).runner_ref, timeout=10)
        pid = int(first_ref.split(":")[1])

        # paused → parked; the worker process exits 0 (no /finished)
        row = h.wait_for(lambda: (r := h.build_row(b.id)).parked_at and r, timeout=90, interval=0.2)
        assert runner._children[pid].wait(timeout=30) == 0
        row = h.build_row(b.id)
        assert row.status == "paused" and row.parked_at is not None and row.paused_until is not None
        assert (row.runner_ref, row.heartbeat_at, row.bridge_token_hash) == (None, None, None)
        assert row.resume_attempts == 0 and row.claude_session_id == "fake-session-0001"
        assert _statuses(h, b.id) == ["queued", "running", "paused"]
        assert [e["kind"] for e in h.build_events(b.id)][-1] == "paused"
        assert _worker_log_events(settings, b.id, "worker_parked")[0]["wip"] is True

        # the stored bundle holds refs/code0/wip; main is untouched
        bundle = tmp_path / "check.bundle"
        assert storage.get_file(bundle_key(b.id), bundle)
        heads = _git(tmp_path, "bundle", "list-heads", str(bundle))
        assert "refs/code0/wip" in heads and "refs/heads/main" in heads
        assert _git(ws, "log", "--format=%s", "main").splitlines() == ["scaffold: spec and skeleton"]

        # the watchdog run past HEARTBEAT_STALE_S leaves it paused, resume_attempts untouched
        monkeypatch.setattr(queue, "HEARTBEAT_STALE_S", 0.0)
        d.watchdog()
        assert tick.run_tick(budget_s=5, wait_intake=False).dispatched == 0
        row = h.build_row(b.id)
        assert (row.status, row.resume_attempts, row.failure_kind) == ("paused", 0, None)
        monkeypatch.setattr(queue, "HEARTBEAT_STALE_S", 180.0)

        # a new machine: no workspace, no ~/.claude project dir
        shutil.rmtree(ws)
        shutil.rmtree(claude_session.config_dir() / "projects")

        # after paused_until (test-shortened) and the limit's reset, a tick re-dispatches it
        past = utcnow() - timedelta(seconds=1)
        with session_scope() as s:
            s.execute(update(Build).where(Build.id == b.id).values(paused_until=past))
            s.execute(update(ClaudePoolStatus).where(ClaudePoolStatus.pool == "owner")
                      .values(resets_at=past))
        assert tick.run_tick(budget_s=5, wait_intake=False).dispatched == 1
        second_ref = h.wait_for(lambda: h.build_row(b.id).runner_ref, timeout=10)
        assert second_ref != first_ref
        final = h.wait_for(lambda: (r := h.build_row(b.id)).status in ("succeeded", "failed",
                                                                         "cancelled") and r,
                           timeout=150, interval=0.3)
        h.wait_for(lambda: h.pid_gone(int(second_ref.split(":")[1])), timeout=20)
    finally:
        for ref in {h.build_row(b.id).runner_ref, locals().get("first_ref")} - {None}:
            runner.stop(ref)
            get_runner().stop(ref)
        h.kill_cli_groups(b.id)
        tick.reset_state()

    assert final.status == "succeeded", (final.failure_kind, final.output_tail)
    assert final.demo_status == "ready" and final.resume_attempts == 0 and final.parked_at is None

    # the claim said after_limit; the new worker brought the uncommitted work back
    (after,) = _worker_log_events(settings, b.id, "worker_after_limit")
    assert after["wip"] is True and after["session"] is True and after["bundle"] is True
    committed = _git(ws, "ls-tree", "-r", "--name-only", "HEAD").splitlines()
    assert "WIP-uncommitted.txt" in committed                       # back, then committed by the agent
    assert (ws / "WIP-uncommitted.txt").read_text() == WIP_TEXT
    assert (ws / "spec" / "roadmap.md").read_text() == ROADMAP_WIP
    log = _git(ws, "log", "--format=%s", "main").splitlines()
    assert log == ["phase-1: todo MVP", "scaffold: spec and skeleton"]   # main has no wip commit
    assert "code0 wip" not in _git(ws, "log", "--all", "--format=%s")
    assert "refs/code0/wip" not in _git(ws, "for-each-ref", "--format=%(refname)")
    assert _git(ws, "symbolic-ref", "--short", "HEAD") == "main"

    # --resume <session_id> with resume_after_limit.md (the restored transcript)
    calls = fake_claude.calls()
    assert len(calls) == 2
    assert "--resume" not in calls[0]["argv"]
    argv = calls[1]["argv"]
    assert argv[argv.index("--resume") + 1] == "fake-session-0001"
    assert calls[1]["stdin"] == RESUME_AFTER_LIMIT
    transcript = claude_session.find_transcript("fake-session-0001", ws)
    assert transcript is not None and transcript.parent == claude_session.project_dir(ws)

    # timeline: one `resumed`, written by the server at the re-dispatch
    evs = h.build_events(b.id)
    assert [e["title"] for e in evs if e["kind"] == "resumed"] == ["Resumed after the usage limit"]
    assert _statuses(h, b.id) == ["queued", "running", "paused", "running", "succeeded"]
    assert [e["title"] for e in evs if e["kind"] == "status"][3] == "Resuming after the usage limit"
    assert evs[-1]["kind"] == "done"
    assert final.paused_until is None


def test_limit_past_the_paused_budget_fails_without_parking(fake_claude, running_build, h, tmp_path):
    """The 24 h budget can't cover the pause: ``usage_limit_stuck`` at once, nothing parked."""
    fake_claude.use(_limit_stream(tmp_path / "limit_wip.jsonl"))
    b, token = running_build(paused_seconds=24 * 3600 - 5)
    assert h.run_worker(b.id, token, wait=h.WaitRecorder()) == "failed"
    assert h.last.returncode == 0
    row = h.build_row(b.id)
    assert (row.failure_kind, row.parked_at) == ("usage_limit_stuck", None)
    assert _statuses(h, b.id) == ["paused", "failed"]
