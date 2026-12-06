"""Fixtures for the worker integration tests: a live code0 service on a free port (the real internal
API), running builds holding a one-time claim code, and the real worker as a **subprocess with no
database access** (slice 4B, B3 gate item 2: no ``CODE0_DATABASE_URL`` / ``CODE0_TEST_DATABASE_URL`` /
``CLAUDE_CODE_OAUTH_TOKEN`` in its env, ``CODE0_STORAGE=service``) driven by the fake CLI.

``h.run_worker(build_id, claim, verify=…, wait=…)`` starts the live service if the test hasn't, runs
the worker through ``tests/fixtures/worker_harness.py`` and returns ``BuildWorker.run()``'s result;
in-process ``verify`` / ``wait`` callables are served back over a file RPC. ``h.last`` is the last
run's ``RunResult`` (exit code, JSON log lines)."""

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
FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"


def _harness_module():
    import importlib.util

    name = "code0_tests_worker_harness"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, FIXTURES / "worker_harness.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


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

    _start.servers = servers  # type: ignore[attr-defined]
    _start.url = f"http://127.0.0.1:{port}"  # type: ignore[attr-defined]
    yield _start
    for live in servers:
        live.stop()


@pytest.fixture
def running_build(make_build):
    """``running_build(**fields)`` → (build, one-time claim code), status running as the dispatcher
    leaves it (the claim is redeemed by the worker for its bridge token)."""
    from code0.builds import worker_ops
    from code0.db.engine import session_scope
    from code0.db.models import Build, utcnow

    def _make(**fields):
        now = utcnow()
        defaults = dict(status="running", title="Todo list", brief="A todo list: add, list, complete.",
                        phase1_path="add a todo and see it listed", assumptions=["single user"],
                        started_at=now, queued_at=now, heartbeat_at=now, stage="queued")
        defaults.update(fields)
        b = make_build(idea="a todo list: an API and one page", **defaults)
        with session_scope() as s:
            claim = worker_ops.issue_claim(s.get(Build, b.id))
        return b, claim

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


def pid_gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
    return not out.stdout.strip() or out.stdout.strip().startswith("Z")


def kill_group(proc: subprocess.Popen) -> None:
    for sig in (signal.SIGKILL,):
        try:
            os.killpg(proc.pid, sig)
        except (ProcessLookupError, PermissionError):
            pass
    proc.wait(timeout=10)


@pytest.fixture
def worker_harness(live_server, tmp_path):
    """The subprocess worker runner; starts the live service on first use if the test hasn't."""
    mod = _harness_module()
    harness = mod.WorkerHarness(live_server.url, tmp_path / "worker-harness")

    def ensure_server():
        if not live_server.servers:
            live_server()

    harness.ensure_server = ensure_server
    return harness


@pytest.fixture
def h(worker_harness):
    """Helpers (conftest modules can't be imported under --import-mode=importlib)."""
    mod = _harness_module()

    def run_worker(build_id, claim=None, **kwargs):
        worker_harness.ensure_server()
        status = worker_harness.run(build_id, claim, **kwargs)
        ns.last = worker_harness.last
        return status

    def worker_subprocess(build_id: str, claim: str | None = None) -> subprocess.Popen:
        """The real worker as LocalRunner starts it (own process group, scrubbed env)."""
        worker_harness.ensure_server()
        return worker_harness.start(build_id, claim)

    ns = SimpleNamespace(
        STREAMS=STREAMS, wait_for=wait_for, VerifyStub=VerifyStub, WaitRecorder=WaitRecorder,
        build_row=build_row, build_events=build_events, run_worker=run_worker, pid_gone=pid_gone,
        worker_subprocess=worker_subprocess, kill_group=kill_group, json=json, shlex=shlex,
        issue_claim=mod.issue_claim, kill_cli_groups=mod.kill_cli_groups, last=None,
        harness=worker_harness)
    return ns
