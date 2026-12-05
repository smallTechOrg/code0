"""Fixtures for slice 1D integration tests: the stub worker, a live uvicorn server, helpers."""

from __future__ import annotations

import json
import os
import shlex
import signal
import socket
import sys
import threading
import time
from pathlib import Path

import pytest

STUB_WORKER = Path(__file__).resolve().parents[2] / "fixtures" / "stub_worker.py"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_for(predicate, timeout: float = 10.0, interval: float = 0.05):
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() >= deadline:
            raise AssertionError(f"condition not met within {timeout}s")
        time.sleep(interval)


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # a zombie still answers kill(0); treat it as gone
    try:
        import subprocess

        out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True)
        return bool(out.stdout.strip()) and not out.stdout.strip().startswith("Z")
    except OSError:
        return True


class StubWorker:
    def __init__(self, directory: Path, monkeypatch):
        self.dir = directory
        self._mp = monkeypatch

    def mode(self, mode: str) -> None:
        self._mp.setenv("STUB_WORKER_MODE", mode)

    def record(self, build_id: str) -> dict:
        path = self.dir / f"{build_id}.json"
        return json.loads(path.read_text()) if path.exists() else {}

    def release(self, build_id: str) -> None:
        (self.dir / f"{build_id}.release").write_text("go")

    def kill_all(self) -> None:
        for rec in self.dir.glob("*.json"):
            try:
                data = json.loads(rec.read_text())
            except ValueError:
                continue
            for pid in (data.get("pid"), data.get("grandchild_pid")):
                if not pid:
                    continue
                for fn in (os.killpg, os.kill):
                    try:
                        fn(pid, signal.SIGKILL)
                    except (ProcessLookupError, PermissionError, OSError):
                        pass


@pytest.fixture
def stub_worker(tmp_path, monkeypatch):
    from code0.config import reset_settings

    d = tmp_path / "stub_worker"
    d.mkdir()
    monkeypatch.setenv("CODE0_WORKER_CMD",
                       f"{shlex.quote(sys.executable)} {shlex.quote(str(STUB_WORKER))}")
    monkeypatch.setenv("STUB_WORKER_DIR", str(d))
    monkeypatch.setenv("STUB_WORKER_MODE", "hold")
    reset_settings()
    sw = StubWorker(d, monkeypatch)
    yield sw
    sw.kill_all()


@pytest.fixture
def fast_queue(monkeypatch):
    from code0.builds import queue, routes

    monkeypatch.setattr(queue, "DISPATCH_INTERVAL_S", 0.2)
    monkeypatch.setattr(queue, "CANCEL_GRACE_S", 1.0)
    monkeypatch.setattr(routes, "SSE_POLL_S", 0.1)
    monkeypatch.setattr(routes, "SSE_CLOSE_AFTER_TERMINAL_S", 0.3)


class LiveServer:
    def __init__(self, url: str, server, thread):
        self.url = url
        self.server = server
        self.thread = thread

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=20)


@pytest.fixture
def start_server(monkeypatch, fast_queue):
    """``start_server()`` → LiveServer running the real app (lifespan on: dispatcher runs)."""
    import uvicorn

    from code0.config import reset_settings

    port = free_port()
    monkeypatch.setenv("CODE0_PORT", str(port))
    monkeypatch.setenv("CODE0_INTERNAL_URL", f"http://127.0.0.1:{port}")
    reset_settings()
    servers: list[LiveServer] = []

    def _start() -> LiveServer:
        from code0.main import create_app

        app = create_app()
        config = uvicorn.Config(app, host="127.0.0.1", port=port, log_config=None, lifespan="on",
                                access_log=False)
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


def http(live: LiveServer, who=None):
    import httpx

    headers = {}
    if who is not None:
        headers = who.cookie_header | who.headers
    return httpx.Client(base_url=live.url, headers=headers, timeout=15)


@pytest.fixture
def queued_build(make_build):
    """``queued_build(**fields)`` → a build already in ``queued`` (via queue.enqueue)."""
    from code0.builds import queue
    from code0.db.engine import session_scope

    def _make(**fields):
        b = make_build(**fields)
        with session_scope() as s:
            queue.enqueue(s, b.id)
        return b

    return _make


@pytest.fixture
def h():
    """Helpers (conftest modules can't be imported under --import-mode=importlib)."""
    from types import SimpleNamespace

    return SimpleNamespace(wait_for=wait_for, pid_alive=pid_alive, http=http, free_port=free_port)


class FakeCloudRun:
    """Stands in for the Cloud Run Jobs + Executions API clients: ``run_job`` starts the stub worker
    as a local process (the "execution") with the request's args/env overrides; ``get_execution``
    reports ``completion_time`` once it exited; ``cancel_execution`` terminates it."""

    JOB = "projects/proj-x/locations/us-central1/jobs/code0-worker"

    def __init__(self):
        self.requests: list = []
        self.procs: dict[str, "subprocess.Popen"] = {}
        self.cancelled: list[str] = []

    # JobsClient
    def run_job(self, request=None, *, retry=None, timeout=None):
        import subprocess
        from datetime import UTC, datetime
        from types import SimpleNamespace

        assert request.name == self.JOB and timeout
        self.requests.append(request)
        [co] = request.overrides.container_overrides
        args = list(co.args)
        assert args[:2] == ["worker", "run"]
        env = {k: v for k, v in os.environ.items() if k != "CODE0_BUILD_TOKEN"}
        env.update({e.name: e.value for e in co.env})
        name = f"{self.JOB}/executions/code0-worker-{len(self.requests):05d}"
        env["CLOUD_RUN_EXECUTION"] = name.rsplit("/", 1)[1]   # as Cloud Run sets it in the container
        self.procs[name] = subprocess.Popen([sys.executable, str(STUB_WORKER), *args[1:]], env=env,
                                            stdin=subprocess.DEVNULL, start_new_session=True)
        return SimpleNamespace(metadata=SimpleNamespace(name=name, create_time=datetime.now(UTC)))

    # ExecutionsClient
    def get_execution(self, *, name, retry=None, timeout=None):
        from datetime import UTC, datetime
        from types import SimpleNamespace

        from google.api_core import exceptions

        proc = self.procs.get(name)
        if proc is None:
            raise exceptions.NotFound("execution not found")
        done = proc.poll() is not None
        return SimpleNamespace(name=name, completion_time=datetime.now(UTC) if done else None)

    def cancel_execution(self, *, name, retry=None, timeout=None):
        from google.api_core import exceptions

        proc = self.procs.get(name)
        if proc is None:
            raise exceptions.NotFound("execution not found")
        self.cancelled.append(name)
        if proc.poll() is not None:
            raise exceptions.FailedPrecondition("execution already finished")
        for sig in (signal.SIGTERM, signal.SIGKILL):
            try:
                os.killpg(proc.pid, sig)
            except (ProcessLookupError, PermissionError):
                pass
            try:
                proc.wait(timeout=3)
                break
            except Exception:  # noqa: BLE001
                continue

    def kill_all(self) -> None:
        for proc in self.procs.values():
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
            try:
                proc.wait(timeout=5)
            except Exception:  # noqa: BLE001
                pass


@pytest.fixture
def fake_cloudrun(monkeypatch, stub_worker):
    """CODE0_RUNNER=cloudrun with the Jobs API faked; the live server's dispatcher uses it."""
    from code0.builds import routes
    from code0.builds.runner_cloudrun import CloudRunJobRunner
    from code0.config import reset_settings

    monkeypatch.setenv("CODE0_RUNNER", "cloudrun")
    monkeypatch.setenv("CODE0_GCP_PROJECT", "proj-x")
    monkeypatch.setenv("CODE0_GCP_REGION", "us-central1")
    monkeypatch.setenv("CODE0_JOB_NAME", "code0-worker")
    reset_settings()
    fake = FakeCloudRun()
    fake.runner = CloudRunJobRunner(jobs_client=fake, executions_client=fake, alive_ttl_s=0)
    monkeypatch.setattr(routes, "get_runner", lambda: fake.runner)
    yield fake
    fake.kill_all()
