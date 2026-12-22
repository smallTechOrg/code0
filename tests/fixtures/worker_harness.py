"""Run the real build worker as a **subprocess with no database access** against a live service
(slice 4B gate item 2) — shared by ``tests/integration/worker/`` and other suites that drive a build.

``WorkerHarness(base_url, tmp_dir).run(build_id, claim, verify=…, wait=…)`` starts
``tests/fixtures/worker_shim.py run <build_id>`` (the real ``code0.worker`` entrypoint behind a few
test seams) with ``LocalRunner``'s scrubbed env (no ``CODE0_DATABASE_URL`` / ``CODE0_TEST_DATABASE_URL``
/ ``CLAUDE_CODE_OAUTH_TOKEN`` / secrets), ``CODE0_STORAGE=service``, ``CODE0_BUILD_CLAIM=<claim>`` and
``CODE0_INTERNAL_URL=<live service>``; in-process ``verify`` / ``wait`` callables are served over a
file RPC. Returns what ``BuildWorker.run()`` returned (or ``"exit:<code>"``).

Loaded by path (tests use ``--import-mode=importlib``): ``load_harness()``.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

SHIM = Path(__file__).resolve().parent / "worker_shim.py"
FORBIDDEN_ENV = ("CODE0_DATABASE_URL", "CODE0_TEST_DATABASE_URL", "CLAUDE_CODE_OAUTH_TOKEN",
                 "CODE0_SESSION_SECRET", "CODE0_ZER0_CLIENT_SECRET", "CODE0_GITHUB_TOKEN",
                 "CODE0_MCP_TOKEN", "CODE0_CREDENTIALS_KEY")
API_RETRY_BUDGET_S = "20"


def issue_claim(build_id: str) -> str:
    """A fresh one-time claim for a build holding its slot (what the dispatcher does)."""
    from code0.builds import queue, worker_ops
    from code0.db.engine import session_scope

    with session_scope() as s:
        b = queue.lock_build(s, build_id)
        return worker_ops.issue_claim(b)


def issue_ask_claim(ask_id: str) -> str:
    """A fresh one-time claim for a queued code question (what ``asks.service.start_ask`` stores)."""
    from datetime import timedelta

    from code0.builds import worker_ops
    from code0.db.engine import session_scope
    from code0.db.models import CodeAsk, utcnow
    from code0.tokens import new_token

    code = new_token()
    with session_scope() as s:
        ask = s.get(CodeAsk, ask_id)
        ask.claim_hash = worker_ops.hash_claim(code)
        ask.claim_expires_at = utcnow() + timedelta(minutes=15)
    return code


def worker_env(base_url: str, claim: str, extra: dict[str, str] | None = None) -> dict[str, str]:
    from code0.builds.runner import worker_env as scrub

    env = scrub(dict(os.environ), {"CODE0_BUILD_CLAIM": claim, "CODE0_STORAGE": "service",
                                   "CODE0_INTERNAL_URL": base_url})
    env.setdefault("CODE0_WORKER_API_RETRY_BUDGET_S", API_RETRY_BUDGET_S)
    env.update(extra or {})
    if "CODE0_ASK_CLAIM" in env:        # Round 2 R4: a code question's worker holds no build claim
        env.pop("CODE0_BUILD_CLAIM", None)
    leaked = [k for k in FORBIDDEN_ENV if k in env]
    assert not leaked, f"the worker env must not carry {leaked}"
    return env


@dataclass
class RunResult:
    status: str
    returncode: int
    output: str
    fault_calls: list[str] = field(default_factory=list)

    def log_events(self, event: str | None = None) -> list[dict[str, Any]]:
        out = []
        for line in self.output.splitlines():
            if line.startswith("{"):
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if event is None or rec.get("event") == event:
                    out.append(rec)
        return out


class _RpcServer:
    def __init__(self, directory: Path, handlers: dict[str, Callable[[dict], Any]]):
        self.dir = directory
        self.handlers = handlers
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self.errors: list[str] = []

    def __enter__(self):
        self._thread.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        self._thread.join(timeout=5)

    def _loop(self) -> None:
        while not self._stop.is_set():
            for req in sorted(self.dir.glob("req-*.json")):
                try:
                    data = json.loads(req.read_text())
                except ValueError:
                    continue
                req.unlink(missing_ok=True)
                resp = self.dir / req.name.replace("req-", "resp-", 1)
                try:
                    result = {"result": self.handlers[data["kind"]](data["payload"])}
                except Exception as e:  # noqa: BLE001 — reported to the worker and the test
                    self.errors.append(f"{data.get('kind')}: {e!r}")
                    result = {"error": repr(e)}
                tmp = resp.with_suffix(".tmp")
                tmp.write_text(json.dumps(result))
                tmp.replace(resp)
            time.sleep(0.02)


class WorkerHarness:
    def __init__(self, base_url: str, tmp_dir: Path):
        self.base_url = base_url
        self.tmp_dir = Path(tmp_dir)
        self.runs = 0
        self.last: RunResult | None = None

    def start(self, build_id: str, claim: str | None = None, *, hooks: dict | None = None,
              env: dict[str, str] | None = None, log_path: Path | None = None) -> subprocess.Popen:
        """Start the worker subprocess (own process group; stdout+stderr → ``log_path``)."""
        claim = issue_claim(build_id) if claim is None else claim
        e = worker_env(self.base_url, claim, env)
        if hooks:
            e["CODE0_TEST_WORKER_HOOKS"] = json.dumps(hooks)
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        log_path = log_path or self.tmp_dir / f"worker-{build_id}-{time.monotonic_ns()}.log"
        with open(log_path, "wb") as out:
            proc = subprocess.Popen([sys.executable, str(SHIM), "run", build_id], env=e,
                                    stdin=subprocess.DEVNULL, stdout=out,
                                    stderr=subprocess.STDOUT, start_new_session=True)
        proc.log_path = log_path  # type: ignore[attr-defined]
        return proc

    def run_ask(self, ask_id: str, claim: str | None = None, *, env: dict[str, str] | None = None,
                timeout: float = 150) -> RunResult:
        """Round 2 R4: the real ask worker (``worker_shim.py ask <ask_id>``) in a subprocess with no database
        access and ``CODE0_ASK_CLAIM`` = ``claim`` (a fresh one when omitted) against the live service."""
        self.runs += 1
        claim = issue_ask_claim(ask_id) if claim is None else claim
        e = worker_env(self.base_url, "", {**(env or {}), "CODE0_ASK_CLAIM": claim})
        e.pop("CODE0_BUILD_CLAIM", None)
        self.tmp_dir.mkdir(parents=True, exist_ok=True)
        log_path = self.tmp_dir / f"ask-{ask_id}-{time.monotonic_ns()}.log"
        with open(log_path, "wb") as out:
            proc = subprocess.Popen([sys.executable, str(SHIM), "ask", ask_id], env=e, stdin=subprocess.DEVNULL,
                                    stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            kill_group(proc)
            raise AssertionError(f"ask worker did not finish in {timeout}s:\n"
                                 f"{log_path.read_text(errors='replace')[-4000:]}") from None
        finally:
            kill_cli_groups(ask_id)
        self.last = RunResult(f"exit:{proc.returncode}", proc.returncode, log_path.read_text(errors="replace"))
        return self.last

    def run(self, build_id: str, claim: str | None = None, *, verify: Callable | None = None,
            wait: Callable | None = None, chunk_bytes: int | None = None,
            faults: dict | None = None, env: dict[str, str] | None = None,
            timeout: float = 150) -> str:
        self.runs += 1
        rpc_dir = self.tmp_dir / f"worker-run-{self.runs}"
        rpc_dir.mkdir(parents=True, exist_ok=True)
        result_file = rpc_dir / "result.json"
        hooks: dict[str, Any] = {"rpc_dir": str(rpc_dir), "result": str(result_file),
                                 "verify": verify is not None, "wait": wait is not None}
        if chunk_bytes:
            hooks["chunk_bytes"] = chunk_bytes
        if faults:
            hooks["faults"] = faults

        def do_verify(p):
            from code0.storage import get_storage

            v = verify(p["build_id"], get_storage())
            return {"ok": bool(v.ok), "reason": v.reason, "log_tail": v.log_tail}

        def do_wait(p):
            return {"stop": bool(wait(float(p["seconds"])))}

        log_path = rpc_dir / "worker.log"
        proc = self.start(build_id, claim, hooks=hooks, env=env, log_path=log_path)
        with _RpcServer(rpc_dir, {"verify": do_verify, "wait": do_wait}) as rpc:
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                kill_group(proc)
                raise AssertionError(f"worker did not finish in {timeout}s:\n"
                                     f"{log_path.read_text(errors='replace')[-4000:]}") from None
            finally:
                kill_cli_groups(build_id)
        text = log_path.read_text(errors="replace")
        if rpc.errors:
            raise AssertionError(f"worker callbacks failed: {rpc.errors}\n{text[-3000:]}")
        status = json.loads(result_file.read_text())["status"] if result_file.exists() \
            else f"exit:{proc.returncode}"
        faults_log = rpc_dir / "faults.log"
        self.last = RunResult(status, proc.returncode, text,
                              faults_log.read_text().splitlines() if faults_log.exists() else [])
        return status


class LiveService:
    """The real app (``create_app()``) under uvicorn in a thread on a free port."""

    def __init__(self, port: int, lifespan: str = "off"):
        import uvicorn

        from code0.main import create_app

        self.url = f"http://127.0.0.1:{port}"
        config = uvicorn.Config(create_app(), host="127.0.0.1", port=port, log_config=None,
                                lifespan=lifespan, access_log=False)
        self.server = uvicorn.Server(config)
        self.thread = threading.Thread(target=self.server.run, daemon=True)

    def start(self) -> "LiveService":
        self.thread.start()
        deadline = time.monotonic() + 15
        while not self.server.started:
            if time.monotonic() > deadline:
                raise AssertionError("live service did not start")
            time.sleep(0.05)
        return self

    def stop(self) -> None:
        self.server.should_exit = True
        self.thread.join(timeout=20)


def free_port() -> int:
    import socket

    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def start_live_service(monkeypatch, lifespan: str = "off") -> LiveService:
    """Point ``CODE0_PORT`` / ``CODE0_INTERNAL_URL`` at a free port and start the app there."""
    from code0.config import reset_settings

    port = free_port()
    monkeypatch.setenv("CODE0_PORT", str(port))
    monkeypatch.setenv("CODE0_INTERNAL_URL", f"http://127.0.0.1:{port}")
    reset_settings()
    return LiveService(port, lifespan).start()


def kill_group(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass


def kill_cli_groups(build_id: str) -> None:
    """The fake CLI leads its own process group; never leave one behind for ``build_id``."""
    out = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True).stdout
    for line in out.splitlines():
        if "fake_claude.py" in line and build_id in line:
            try:
                os.killpg(int(line.split()[0]), signal.SIGKILL)
            except (ProcessLookupError, PermissionError, ValueError):
                pass


def load_harness():
    import importlib.util

    name = "code0_tests_worker_harness"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, Path(__file__))
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]
