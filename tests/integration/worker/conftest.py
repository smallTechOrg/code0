"""Fixtures for slice 1B: a live code0 server (real 1D internal API for the ask bridge), running
builds with a real bridge token, and an in-process / subprocess worker driven by the fake CLI."""

from __future__ import annotations

import json
import os
import shlex
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

STREAMS = Path(__file__).resolve().parents[2] / "fixtures" / "streams"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_for(predicate, timeout: float = 20.0, interval: float = 0.1):
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() >= deadline:
            raise AssertionError(f"condition not met within {timeout}s")
        time.sleep(interval)


class LiveServer:
    def __init__(self, url, server, thread):
        self.url, self.server, self.thread = url, server, thread

    def stop(self):
        self.server.should_exit = True
        self.thread.join(timeout=20)


@pytest.fixture
def live_server(monkeypatch):
    """``live_server(lifespan="off")`` → the real app on a free port; CODE0_INTERNAL_URL points at it."""
    import uvicorn

    from code0.config import reset_settings

    port = free_port()
    monkeypatch.setenv("CODE0_PORT", str(port))
    monkeypatch.setenv("CODE0_INTERNAL_URL", f"http://127.0.0.1:{port}")
    reset_settings()
    servers: list[LiveServer] = []

    def _start(lifespan: str = "off") -> LiveServer:
        from code0.main import create_app

        config = uvicorn.Config(create_app(), host="127.0.0.1", port=port, log_config=None,
                                lifespan=lifespan, access_log=False)
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        wait_for(lambda: server.started, timeout=15)
        live = LiveServer(f"http://127.0.0.1:{port}", server, thread)
        servers.append(live)
        return live

    yield _start
    for live in servers:
        live.stop()


@pytest.fixture
def running_build(make_build):
    """``running_build(**fields)`` → (build, raw bridge token), status running as the dispatcher leaves it."""
    from code0.builds import queue
    from code0.db.models import utcnow

    def _make(**fields):
        token = queue.new_bridge_token()
        now = utcnow()
        defaults = dict(status="running", title="Todo list", brief="A todo list: add, list, complete.",
                        phase1_path="add a todo and see it listed", assumptions=["single user"],
                        bridge_token_hash=queue.hash_token(token), started_at=now, queued_at=now,
                        heartbeat_at=now, stage="queued")
        defaults.update(fields)
        return make_build(idea="a todo list: an API and one page", **defaults), token

    return _make


@pytest.fixture
def queued_build_1b(make_build):
    """``queued_build_1b()`` → a build with a brief, queued via queue.enqueue (the dispatcher starts it)."""
    from code0.builds import queue
    from code0.db.engine import session_scope

    def _make(**fields):
        b = make_build(idea="a todo list: an API and one page", title="Todo list",
                       brief="A todo list: add, list, complete.", phase1_path="add and list todos",
                       **fields)
        with session_scope() as s:
            queue.enqueue(s, b.id)
        return b

    return _make


class VerifyStub:
    def __init__(self, results):
        self.results = list(results)
        self.calls: list[str] = []

    def __call__(self, build_id, storage):
        from code0.demos.launcher import VerifyResult

        self.calls.append(build_id)
        ok, reason, tail = self.results.pop(0) if self.results else (True, None, "")
        return VerifyResult(ok, reason, tail)


class WaitRecorder:
    def __init__(self):
        self.calls: list[float] = []

    def __call__(self, seconds: float) -> bool:
        self.calls.append(seconds)
        return False


def build_row(build_id):
    from code0.db.engine import session_scope
    from code0.db.models import Build

    with session_scope() as s:
        b = s.get(Build, build_id)
        s.expunge(b)
        return b


def build_events(build_id):
    from code0 import events
    from code0.db.engine import session_scope

    with session_scope() as s:
        return [events.to_dict(e) for e in events.since(s, build_id, 0)]


def run_worker(build_id, token, **kwargs):
    from code0.worker.session import BuildWorker

    return BuildWorker(build_id, token, **kwargs).run()


def pid_gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
    return not out.stdout.strip() or out.stdout.strip().startswith("Z")


def worker_subprocess(build_id: str, token: str) -> subprocess.Popen:
    """``python -m code0.worker run <id>`` exactly as LocalRunner starts it (own process group)."""
    env = {**os.environ, "CODE0_BUILD_TOKEN": token}
    # The worker's finished nudge must never reach a dev server on the default port 8001.
    env.setdefault("CODE0_INTERNAL_URL", "http://127.0.0.1:9")
    return subprocess.Popen([sys.executable, "-m", "code0.worker", "run", build_id], env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, start_new_session=True)


def kill_group(proc: subprocess.Popen) -> None:
    for sig in (signal.SIGKILL,):
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            pass
    proc.wait(timeout=10)


@pytest.fixture
def h():
    """Helpers (conftest modules can't be imported under --import-mode=importlib)."""
    return SimpleNamespace(
        STREAMS=STREAMS, wait_for=wait_for, VerifyStub=VerifyStub, WaitRecorder=WaitRecorder,
        build_row=build_row, build_events=build_events, run_worker=run_worker, pid_gone=pid_gone,
        worker_subprocess=worker_subprocess, kill_group=kill_group, json=json, shlex=shlex)
