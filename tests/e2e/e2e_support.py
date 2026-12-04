"""Shared e2e helpers (slice 1F; imported by the e2e tests — conftest.py puts this dir on sys.path): a dedicated Postgres database and a live ``python -m code0`` server
subprocess (own process group, killed — with every child left in its data dir — on teardown)."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "fixtures"
BASE_TEST_URL = os.environ.get("CODE0_TEST_DATABASE_URL",
                               "postgresql+psycopg://sai@/code0_test?host=/tmp")


def db_url(name: str) -> str:
    """The test DB URL with its database name replaced (must end in ``_test``)."""
    assert name.endswith("_test")
    parts = urlsplit(BASE_TEST_URL)
    return urlunsplit(parts._replace(path="/" + name))


def prepare_database(url: str) -> None:
    """createdb if missing, then a fresh ``public`` schema + ``alembic upgrade head``."""
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine, text

    name = urlsplit(url).path.lstrip("/")
    admin = create_engine(urlunsplit(urlsplit(url)._replace(path="/postgres")),
                          isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        exists = conn.execute(text("SELECT 1 FROM pg_database WHERE datname = :n"), {"n": name}).first()
        if not exists:
            conn.execute(text(f'CREATE DATABASE "{name}"'))
    admin.dispose()
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA IF EXISTS public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))
    engine.dispose()
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "src" / "code0" / "db" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    command.upgrade(cfg, "head")


def wait_for(fn: Callable, timeout: float = 30.0, interval: float = 0.25, what: str = "condition"):
    deadline = time.monotonic() + timeout
    last_exc: Exception | None = None
    while time.monotonic() < deadline:
        try:
            value = fn()
            if value:
                return value
        except Exception as exc:  # noqa: BLE001 — retried until the deadline
            last_exc = exc
        time.sleep(interval)
    raise AssertionError(f"timed out waiting for {what}" + (f" (last error: {last_exc!r})" if last_exc else ""))


def port_free(port: int) -> bool:
    import socket

    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", port)) != 0


@dataclass
class Server:
    url: str
    proc: subprocess.Popen
    log_path: Path
    data_dir: Path

    def log_text(self) -> str:
        text = self.log_path.read_text(errors="replace") if self.log_path.exists() else ""
        logs = self.data_dir / "logs"
        if logs.is_dir():
            for f in sorted(logs.glob("*.log")):
                text += "\n" + f.read_text(errors="replace")
        return text


def start_server(port: int, env_overrides: dict[str, str | None], data_dir: Path,
                 log_path: Path, timeout: float = 60) -> Server:
    if not port_free(port):
        raise RuntimeError(f"port {port} is already in use — stop whatever runs there first")
    env = dict(os.environ)
    for key in ("FAKE_CLAUDE_RECORD", "FAKE_CLAUDE_SCENARIO", "FAKE_CLAUDE_SCENARIO_RESUME",
                "CODE0_ZER0_ISSUER", "PYTEST_CURRENT_TEST"):
        env.pop(key, None)
    env.update({
        "CODE0_ENV": "local", "CODE0_HOST": "127.0.0.1", "CODE0_PORT": str(port),
        "CODE0_PUBLIC_URL": f"http://127.0.0.1:{port}",
        "CODE0_INTERNAL_URL": f"http://127.0.0.1:{port}",
        "CODE0_DATA_DIR": str(data_dir), "CODE0_DEV_LOGIN": "1",
    })
    real_config = env.pop("CODE0_TEST_REAL_CLAUDE_CONFIG_DIR", "")  # undo the per-test isolation
    if real_config:
        env["CLAUDE_CONFIG_DIR"] = real_config
    else:
        env.pop("CLAUDE_CONFIG_DIR", None)
    for key, value in env_overrides.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    log = open(log_path, "wb")  # noqa: SIM115 — closed with the process
    proc = subprocess.Popen([sys.executable, "-m", "code0"], cwd=str(ROOT), env=env, stdout=log,
                            stderr=subprocess.STDOUT, start_new_session=True)
    log.close()
    server = Server(f"http://127.0.0.1:{port}", proc, log_path, data_dir)

    def healthy():
        if proc.poll() is not None:
            raise RuntimeError("server exited:\n" + server.log_text()[-3000:])
        return httpx.get(server.url + "/healthz", timeout=2).status_code == 200

    try:
        wait_for(healthy, timeout=timeout, what="server /healthz")
    except BaseException:
        stop_server(server)
        raise
    return server


def _kill_group(pid: int, sig: int) -> None:
    try:
        os.killpg(pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def stop_server(server: Server) -> None:
    """SIGTERM the server group (lifespan stops demos), then SIGKILL anything still alive —
    including workers/demos/fake CLIs started in their own groups, found by the data dir."""
    if server.proc.poll() is None:
        _kill_group(server.proc.pid, signal.SIGTERM)
        try:
            server.proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            _kill_group(server.proc.pid, signal.SIGKILL)
            server.proc.wait(timeout=10)
    out = subprocess.run(["pgrep", "-f", str(server.data_dir)], capture_output=True, text=True)
    for raw in out.stdout.split():
        try:
            pid = int(raw)
        except ValueError:
            continue
        if pid == os.getpid():
            continue
        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass


class Api:
    """A signed-in HTTP client (dev login) with the CSRF header set.

    ``session_cookie``: sign in with an existing ``code0_session`` value instead (a deployed service,
    which refuses dev login — tests/e2e/test_real_build.py with ``CODE0_E2E_BASE_URL``)."""

    def __init__(self, base: str, email: str, role: str, name: str | None = None,
                 session_cookie: str | None = None):
        self.client = httpx.Client(base_url=base, timeout=30, follow_redirects=False)
        if session_cookie:
            self.client.cookies.set("code0_session", session_cookie)
        else:
            r = self.client.post("/auth/dev", data={"email": email, "name": name or role.title(),
                                                    "role": role, "next": "/"})
            assert r.status_code == 302, r.text
        r = self.client.get("/api/me")
        assert r.status_code == 200, f"/api/me → {r.status_code} (not signed in)"
        me = r.json()
        self.client.headers["X-CSRF-Token"] = me["csrf_token"]
        self.me = me

    def get(self, path: str, **kw):
        return self.client.get(path, **kw)

    def post(self, path: str, json=None, **kw):
        return self.client.post(path, json=json, **kw)

    def close(self):
        self.client.close()


@pytest.fixture
def api_factory():
    made: list[Api] = []

    def _make(base: str, email: str, role: str, name: str | None = None) -> Api:
        a = Api(base, email, role, name)
        made.append(a)
        return a

    yield _make
    for a in made:
        a.close()
