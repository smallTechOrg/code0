"""The worker as a real process (no database access, over the internal API): cancel, SIGTERM, and
the full dispatcher → LocalRunner → worker (claim) → fake CLI → ask bridge → answer → verified demo
path."""

from __future__ import annotations

import json
import os
import signal
import time

import httpx


def _cli_pid(build_id):
    """pid of the fake CLI (it records nothing about itself; find it via ps)."""
    import subprocess

    out = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True).stdout
    for line in out.splitlines():
        if "fake_claude.py" in line and "stream-json" in line and build_id in line:
            return int(line.split()[0])
    return None


def _kill_cli_groups(build_id):
    """The fake CLI leads its own process group (cli.run_stream); kill any left for ``build_id``."""
    import subprocess

    out = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True).stdout
    for line in out.splitlines():
        if "fake_claude.py" in line and build_id in line:
            try:
                os.killpg(int(line.split()[0]), signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass


def test_cancel_stops_cli_and_marks_cancelled_within_10s(fake_claude, running_build, h):
    from sqlalchemy import update

    from code0.db.engine import session_scope
    from code0.db.models import Build

    fake_claude.use(h.STREAMS / "build_slow.jsonl")
    b, token = running_build()
    proc = h.worker_subprocess(b.id, token)
    try:
        cli_pid = h.wait_for(lambda: _cli_pid(b.id), timeout=20)
        h.wait_for(lambda: any(e["kind"] == "stage" for e in h.build_events(b.id)), timeout=20)
        t0 = time.monotonic()
        with session_scope() as s:
            s.execute(update(Build).where(Build.id == b.id).values(cancel_requested=True))
        h.wait_for(lambda: h.build_row(b.id).status == "cancelled", timeout=10)
        assert proc.wait(timeout=10) == 0
        assert time.monotonic() - t0 < 10
        h.wait_for(lambda: h.pid_gone(cli_pid), timeout=10, interval=0.1)
    finally:
        if proc.poll() is None:
            h.kill_group(proc)
    evs = h.build_events(b.id)
    assert evs[-1]["kind"] == "cancelled"
    assert h.build_row(b.id).finished_at is not None


def test_sigterm_kills_the_cli_and_leaves_the_outcome_to_the_server(fake_claude, running_build, h):
    fake_claude.use(h.STREAMS / "build_slow.jsonl")
    b, token = running_build()
    proc = h.worker_subprocess(b.id, token)
    try:
        cli_pid = h.wait_for(lambda: _cli_pid(b.id), timeout=20)
        h.wait_for(lambda: any(e["kind"] == "stage" for e in h.build_events(b.id)), timeout=20)
        os.killpg(proc.pid, signal.SIGTERM)
        proc.wait(timeout=10)
        h.wait_for(lambda: h.pid_gone(cli_pid), timeout=10)
    finally:
        if proc.poll() is None:
            h.kill_group(proc)
    assert h.build_row(b.id).status == "running"  # the dispatcher's watchdog decides (interrupted)


def test_worker_usage_line():
    import subprocess
    import sys

    r = subprocess.run([sys.executable, "-m", "code0.worker"], capture_output=True, text=True)
    assert r.returncode == 2 and "usage: python -m code0.worker run <build_id>" in r.stderr


def test_dispatcher_runs_the_real_worker_end_to_end(fake_claude, queued_build_1b, live_server, sign_in,
                                                    h, monkeypatch):
    """Queued build → real dispatcher → LocalRunner → `python -m code0.worker` → fake CLI (build_ask)
    → bridge card answered through the API → snapshot verified for real → succeeded."""
    from code0.builds import queue

    monkeypatch.setattr(queue, "DISPATCH_INTERVAL_S", 0.2)
    monkeypatch.delenv("CODE0_WORKER_CMD", raising=False)
    fake_claude.use(h.STREAMS / "build_ask.jsonl")
    live = live_server(lifespan="on")
    b = queued_build_1b()
    try:
        editor = sign_in("editor")
        with httpx.Client(base_url=live.url, headers=editor.cookie_header | editor.headers, timeout=15) as c:
            def pending():
                d = c.get(f"/api/builds/{b.id}").json()
                cards = [k for k in d["cards"] if k["status"] == "pending"]
                return (d, cards[0]) if cards and d["status"] == "waiting" else None

            detail, card = h.wait_for(pending, timeout=60, interval=0.3)
            assert detail["needs_you"] is True
            r = c.post(f"/api/builds/{b.id}/questions/{card['id']}/answer",
                       json={"answers": [{"question_id": "q1", "selected": ["Anyone"]}]})
            assert r.status_code == 200
            final = h.wait_for(lambda: (d := c.get(f"/api/builds/{b.id}").json())["status"] in
                               ("succeeded", "failed", "cancelled") and d, timeout=90, interval=0.5)
        assert final["status"] == "succeeded", (final.get("failure_kind"), final.get("output_tail"))
        assert final["demo_url"] == f"http://127.0.0.1:8002/apps/{b.id}/"   # Phase 5: demos origin
        titles = [e["title"] for e in h.build_events(b.id)]
        assert "Demo ready" in titles and "Answered by Editor: Who may delete a todo? → Anyone" in titles
        row = h.build_row(b.id)
        assert row.runner_ref and row.runner_ref.startswith("local:")
        # the worker exits only after POSTing /finished, so "succeeded" can precede its exit
        pid = int(row.runner_ref.split(":")[1])
        h.wait_for(lambda: h.pid_gone(pid), timeout=10, interval=0.1)
        log = (h.build_row and __import__("code0.builds.runner", fromlist=["x"]).worker_log_path(b.id))
        lines = [json.loads(ln) for ln in log.read_text().splitlines() if ln.startswith("{")]
        events = {ln["event"] for ln in lines}
        assert "claude_call" in events
        assert "highlight" not in events          # B3: the service appends (and logs) highlights
        assert not any("sig=" in ln or "X-Goog-Signature" in ln for ln in log.read_text().splitlines())
        call = next(ln for ln in lines if ln["event"] == "claude_call")
        assert call["kind"] == "build" and call["is_error"] is False
        # B3: the real `python -m code0.worker` got no DB URL and no Claude token from LocalRunner
        text = log.read_text()
        assert "postgresql" not in text and "CODE0_DATABASE_URL" not in text
    finally:
        # a failing step must not orphan the worker or its fake CLI (cf. test_resume.py)
        from code0.builds.runner import get_runner

        ref = h.build_row(b.id).runner_ref
        if ref:
            get_runner().stop(ref)
        _kill_cli_groups(b.id)
