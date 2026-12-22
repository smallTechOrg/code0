"""Slice 5B (B1/B2) — demos on their own origin (spec/architecture.md → "Demos on their own origin",
spec/api.md → "Demos").

- ``/apps/*`` on the service only redirects (307, same path and query, every method) to the demos origin;
  the service starts no demo manager;
- the demos app serves ``/apps/…`` and ``/health`` only (``/api/me`` there is a plain 404), and every
  response — proxied MVP pages, the starting page, error pages, 404s — carries the sandbox CSP;
- the service unreachable or refusing → 503 "Demos are unavailable right now";
- every demo URL code0 hands out (BuildSummary/BuildDetail, the ``succeeded`` notification, MCP
  ``get_build``/``list_builds``) is absolute on the demos origin;
- ``python -m code0`` serves both origins from one process; ``CODE0_DEMOS_PORT=0`` → the service only.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from code0.db.engine import session_scope
from code0.db.models import Build

DEMOS = "http://127.0.0.1:8002"
FASTAPI_TEXT = "Fixture FastAPI MVP says hello"
ROOT = Path(__file__).resolve().parents[3]


def _csp_ok(r: httpx.Response) -> bool:
    csp = r.headers.get_list("content-security-policy")
    return any("sandbox" in c and "allow-scripts" in c and "allow-same-origin" in c
               and "frame-ancestors 'none'" in c for c in csp)


# ---- the service's /apps/* -------------------------------------------------------------------------


@pytest.mark.parametrize("method", ["GET", "POST", "PUT", "DELETE", "HEAD"])
async def test_service_apps_paths_redirect_307_to_the_demos_origin(client, method):
    bid = "b_aaaaaaaaaa"
    r = await client.request(method, f"/apps/{bid}/x?q=1")
    assert r.status_code == 307
    assert r.headers["location"] == f"{DEMOS}/apps/{bid}/x?q=1"
    r = await client.request(method, f"/apps/{bid}/api/items/%20a?x=1&y=%2F")
    assert r.headers["location"] == f"{DEMOS}/apps/{bid}/api/items/%20a?x=1&y=%2F"
    r = await client.request(method, f"/apps/{bid}")
    assert r.status_code == 307 and r.headers["location"] == f"{DEMOS}/apps/{bid}/"


async def test_service_redirect_follows_code0_demos_url(monkeypatch):
    from code0.config import reset_settings
    from code0.main import create_app

    monkeypatch.setenv("CODE0_DEMOS_URL", "https://demos.example.run.app/")
    reset_settings()
    app = create_app()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = await c.get("/apps/b_aaaaaaaaaa/?z=9")
    assert r.headers["location"] == "https://demos.example.run.app/apps/b_aaaaaaaaaa/?z=9"


async def test_service_invalid_ids_get_the_plain_404_and_no_demo_manager(app, client):
    for bad in ("/apps/B_AAAAAAAAAA/", "/apps/b_short/x", "/apps/b_aaaaaaaaaa1/"):
        r = await client.get(bad, headers={"Accept": "text/html"})
        assert r.status_code == 404 and "No demo for this build" in r.text, bad
    async with app.router.lifespan_context(app):
        await client.get("/apps/b_aaaaaaaaaa/")
        assert getattr(app.state, "demos", None) is None      # the service never manages demos


# ---- the demos app ---------------------------------------------------------------------------------


async def test_demos_app_has_no_api_and_every_response_has_the_csp(h, live, make_build,
                                                                   make_snapshot):
    demos, manager = live
    b = make_build(status="succeeded", demo_status="ready")
    make_snapshot("mvp_fastapi", b.id)

    me = await demos.get("/api/me", headers={"Cookie": "code0_session=x"})
    assert me.status_code == 404 and "csrf_token" not in me.text and _csp_ok(me)
    health = await demos.get("/health")
    assert health.json() == {"ok": True, "running": 0, "starting": 0} and _csp_ok(health)

    starting = await demos.get(f"/apps/{b.id}/", headers={"Accept": "text/html"})
    assert "Starting demo" in starting.text and _csp_ok(starting)
    starting_api = await demos.get(f"/apps/{b.id}/api/items")
    assert starting_api.status_code == 503 and _csp_ok(starting_api)
    page = await h.wait_served(demos, f"/apps/{b.id}/")
    assert FASTAPI_TEXT in page.text and _csp_ok(page)                 # a proxied MVP response
    assert (await demos.get("/health")).json()["running"] == 1
    redirect = await demos.get(f"/apps/{b.id}")
    assert redirect.status_code == 307 and _csp_ok(redirect)

    none = make_build(status="running")
    err = await demos.get(f"/apps/{none.id}/", headers={"Accept": "text/html"})
    assert err.status_code == 404 and "No demo for this build" in err.text and _csp_ok(err)
    bad = await demos.get("/apps/NOPE/")
    assert bad.status_code == 404 and _csp_ok(bad)


async def test_an_mvp_csp_is_kept_next_to_ours(h, live, make_build, make_snapshot):
    demos, _ = live
    b = make_build(status="succeeded", demo_status="ready")

    def own_csp(repo):
        main = repo / "app" / "main.py"
        main.write_text(main.read_text().replace(
            '@app.get("/healthz")',
            '@app.get("/csp")\ndef csp():\n    return JSONResponse({"ok": True}, headers='
            '{"Content-Security-Policy": "default-src \'self\'"})\n\n\n@app.get("/healthz")'))

    make_snapshot("mvp_fastapi", b.id, mutate=own_csp)
    await h.wait_served(demos, f"/apps/{b.id}/")
    r = await demos.get(f"/apps/{b.id}/csp")
    assert r.status_code == 200
    csp = r.headers.get_list("content-security-policy")
    assert "default-src 'self'" in csp and _csp_ok(r)


async def test_service_unreachable_or_refusing_is_the_unavailable_page(make_build, make_snapshot):
    from code0.demos.app import create_demos_app
    from code0.demos.source import HttpDemoSource, LocalProcessTokenProvider

    b = make_build(status="succeeded", demo_status="ready")

    class WrongToken:
        async def token(self) -> str:
            return "not-the-local-token"

    from code0.main import create_app

    for source in (HttpDemoSource("http://127.0.0.1:9", LocalProcessTokenProvider()),   # nothing there
                   HttpDemoSource("http://testserver", WrongToken(),
                                  transport=httpx.ASGITransport(app=create_app()))):
        demos = create_demos_app(source)
        async with demos.router.lifespan_context(demos):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=demos),
                                         base_url="http://d") as c:
                r = await c.get(f"/apps/{b.id}/", headers={"Accept": "text/html"})
        assert r.status_code == 503, r.text
        assert "Demos are unavailable right now" in r.text and _csp_ok(r)


async def test_a_running_demo_keeps_serving_when_the_service_blips(h, live, make_build, make_snapshot,
                                                                   monkeypatch):
    """A partial demo's ref re-check failing (service down) keeps the running demo."""
    from code0 import events
    from code0.demos.source import DemoSourceError

    demos, manager = live
    manager.ref_recheck_s = 0
    b = make_build(status="failed", failure_kind="crashed", failure_reason="x")
    repo = make_snapshot("mvp_fastapi", b.id)
    sha = subprocess.run(["git", "rev-parse", "--short=7", "HEAD"], cwd=repo, capture_output=True,
                         text=True, check=True).stdout.strip()
    with session_scope() as s:
        events.append(s, b.id, "gate_pass", "ok", {})
        events.append(s, b.id, "commit", "Committed: mvp", {"sha": sha})
    assert FASTAPI_TEXT in (await h.wait_served(demos, f"/apps/{b.id}/", timeout=60)).text

    async def down(build_id, *, with_bundle):
        raise DemoSourceError("down")

    monkeypatch.setattr(manager.source, "resolve", down)
    r = await demos.get(f"/apps/{b.id}/", headers={"Accept": "text/html"})
    assert r.status_code == 200 and FASTAPI_TEXT in r.text


# ---- absolute demo URLs everywhere code0 hands one out ---------------------------------------------


async def test_build_summary_detail_notification_and_mcp_carry_the_absolute_demos_url(
        client, sign_in, make_build):
    from code0.config import get_settings
    from code0.db.models import NotificationRow
    from code0.notify import outbox
    from code0.zer0 import identity as ident
    from code0.zer0 import tools

    viewer = sign_in("viewer")
    b = make_build(status="succeeded", demo_status="ready", title="Grocery list", notify=True)
    url = f"{DEMOS}/apps/{b.id}/"
    detail = (await client.get(f"/api/builds/{b.id}", headers=viewer.cookie_header)).json()
    assert detail["demo_url"] == url
    [row] = (await client.get("/api/builds", headers=viewer.cookie_header)).json()["builds"]
    assert row["demo_url"] == url

    # the succeeded notification's text and demo_url (outbox compose; the row is not stored)
    row = NotificationRow(tenant="smalltech", recipient_sub="dev:x", kind="succeeded", event_seq=1,
                          build_id=b.id)
    with session_scope() as s:
        n = outbox.compose(s, row, s.get(Build, b.id))
    assert n.demo_url == url and n.text.endswith(f"Open the demo: {url}")

    # MCP get_build / list_builds data
    who = ident.Zer0Identity(sub="dev:x", tenant="smalltech", email="x@smalltech.in", name="X",
                             role="viewer", linked=True, slack_user_id=None, jti="j")
    assert tools._get(get_settings(), who, b.id)[0]["demo_url"] == url
    assert tools._demo_url(get_settings(), _load(b.id)) == url


def _load(build_id: str) -> Build:
    with session_scope() as s:
        b = s.get(Build, build_id)
        s.expunge(b)
        return b


# ---- python -m code0: both origins in one process --------------------------------------------------


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _start(tmp_path, port: int, demos_port: int) -> subprocess.Popen:
    env = dict(os.environ)
    env.update({"CODE0_ENV": "local", "CODE0_ENV_FILE": "", "CODE0_HOST": "127.0.0.1",
                "CODE0_PORT": str(port), "CODE0_DEMOS_PORT": str(demos_port),
                "CODE0_DATA_DIR": str(tmp_path / "data")})
    env.pop("CODE0_DEMOS_URL", None)
    return subprocess.Popen([sys.executable, "-m", "code0"], cwd=str(ROOT), env=env,
                            stdout=open(tmp_path / "server.log", "wb"), stderr=subprocess.STDOUT,
                            start_new_session=True)


def _wait_health(url: str, proc: subprocess.Popen, log: Path, timeout: float = 60) -> httpx.Response:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            raise AssertionError("server exited:\n" + log.read_text()[-3000:])
        try:
            return httpx.get(url, timeout=2)
        except httpx.HTTPError:
            time.sleep(0.2)
    raise AssertionError(f"{url} never answered:\n" + log.read_text()[-3000:])


def _stop(proc: subprocess.Popen) -> int:
    if proc.poll() is None:
        os.killpg(proc.pid, signal.SIGTERM)
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(timeout=10)
    return proc.returncode


def test_python_m_code0_answers_health_on_both_ports_and_stops_cleanly(tmp_path):
    port, demos_port = _free_port(), _free_port()
    proc = _start(tmp_path, port, demos_port)
    try:
        svc = _wait_health(f"http://127.0.0.1:{port}/health", proc, tmp_path / "server.log")
        assert svc.status_code == 200 and svc.json()["ok"] is True and "db" in svc.json()
        dem = _wait_health(f"http://127.0.0.1:{demos_port}/health", proc, tmp_path / "server.log")
        assert dem.status_code == 200 and dem.json() == {"ok": True, "running": 0, "starting": 0}
        assert "sandbox" in dem.headers["content-security-policy"]
        moved = httpx.get(f"http://127.0.0.1:{port}/apps/b_aaaaaaaaaa/?q=1")
        assert moved.status_code == 307
        assert moved.headers["location"] == f"http://127.0.0.1:{demos_port}/apps/b_aaaaaaaaaa/?q=1"
    finally:
        code = _stop(proc)
    assert code == 0, (tmp_path / "server.log").read_text()[-3000:]


def _events(text: str) -> list[str]:
    events = []
    for line in text.splitlines():
        with contextlib.suppress(ValueError):
            rec = json.loads(line)
            if isinstance(rec, dict) and "event" in rec:
                events.append(str(rec["event"]))
    return events


def test_sigterm_runs_both_lifespan_shutdowns_without_a_traceback(tmp_path):
    """Regression (5B audit F1): the server that finishes first must not force-exit the other —
    both apps run their lifespan shutdown, nothing is cancelled mid-shutdown, exit code 0."""
    port, demos_port = _free_port(), _free_port()
    log = tmp_path / "server.log"
    proc = _start(tmp_path, port, demos_port)
    try:
        _wait_health(f"http://127.0.0.1:{port}/health", proc, log)
        _wait_health(f"http://127.0.0.1:{demos_port}/health", proc, log)
    finally:
        code = _stop(proc)
    text = log.read_text()
    events = _events(text)
    assert code == 0, text[-3000:]
    assert "Traceback" not in text and "CancelledError" not in text, text[-3000:]
    assert '"level": "error"' not in text, text[-3000:]
    assert events.count("Waiting for application shutdown.") == 2, text[-3000:]
    assert events.count("Application shutdown complete.") == 2, text[-3000:]
    assert "demos_shutdown" in events, text[-3000:]              # the demos app's own lifespan end


class _FakeServer:
    """Stands in for ``_Server`` in ``serve_all``: records the flags it saw when it stopped."""

    def __init__(self, config):
        self.name, self.stop_on_its_own = config
        self.config = SimpleNamespace(host="127.0.0.1", port=0)
        self.should_exit = self.force_exit = False
        self.started = True
        self.seen: tuple[bool, bool] | None = None

    async def serve(self):
        import asyncio

        while not (self.should_exit or self.stop_on_its_own):
            await asyncio.sleep(0.01)
        # "shutting down" (b slower than a): a flag set by whoever finished first is seen
        await asyncio.sleep(0.05 if self.name == "a" else 0.3)
        self.seen = (self.should_exit, self.force_exit)


async def _serve_fakes(monkeypatch, configs):
    import asyncio

    from code0 import __main__ as entry

    handlers = {}
    loop = asyncio.get_running_loop()
    monkeypatch.setattr(loop, "add_signal_handler", lambda sig, cb, *a: handlers.setdefault(sig, cb))
    created = []
    monkeypatch.setattr(entry, "_Server", lambda c: created.append(_FakeServer(c)) or created[-1])
    task = asyncio.create_task(entry.serve_all(configs))
    await asyncio.sleep(0.05)
    return task, handlers, created


async def test_serve_all_a_server_stopping_alone_never_force_exits_the_others(monkeypatch):
    """F1: one server finishing first only asks the others to exit (their lifespan shutdown runs)."""
    import asyncio

    task, _, (a, b) = await _serve_fakes(monkeypatch, [("a", False), ("b", True)])
    await asyncio.wait_for(task, 5)
    assert b.seen == (False, False)
    assert a.seen == (True, False) and a.force_exit is False


async def test_serve_all_first_signal_is_graceful_second_forces(monkeypatch):
    import asyncio

    task, handlers, (a, b) = await _serve_fakes(monkeypatch, [("a", False), ("b", False)])
    assert set(handlers) == {signal.SIGINT, signal.SIGTERM}
    handlers[signal.SIGTERM]()                    # first signal: graceful, for every server
    await asyncio.wait_for(task, 5)
    assert a.seen == b.seen == (True, False)      # a finishing first did not force b
    assert not a.force_exit and not b.force_exit

    task, handlers, (a, b) = await _serve_fakes(monkeypatch, [("a", False), ("b", False)])
    handlers[signal.SIGTERM]()
    handlers[signal.SIGINT]()                     # a second signal while shutting down: force
    await asyncio.wait_for(task, 5)
    assert a.seen == b.seen == (True, True)


async def test_serve_all_a_signal_before_startup_is_a_clean_stop_not_a_start_failure(monkeypatch,
                                                                                     caplog):
    """5B audit carry-over: SIGTERM/SIGINT before both servers started is a deliberate stop → exit 0
    and no ``server_failed_to_start``."""
    import asyncio
    import logging

    task, handlers, (a, b) = await _serve_fakes(monkeypatch, [("a", False), ("b", False)])
    b.started = False                             # b was still starting when the signal came
    with caplog.at_level(logging.ERROR, logger="code0"):
        handlers[signal.SIGINT]()
        assert await asyncio.wait_for(task, 5) == 0
    assert "server_failed_to_start" not in caplog.text

    # without a signal, a server that never started is still a start failure (exit 1)
    task, _, (a, b) = await _serve_fakes(monkeypatch, [("a", False), ("b", True)])
    b.started = False
    with caplog.at_level(logging.ERROR, logger="code0"):
        assert await asyncio.wait_for(task, 5) == 1
    assert "server_failed_to_start" in caplog.text


def _listening_ports(pid: int) -> set[int]:
    out = subprocess.run(["lsof", "-nP", "-a", "-p", str(pid), "-iTCP", "-sTCP:LISTEN"],
                         capture_output=True, text=True, timeout=20).stdout
    return {int(line.split()[8].rsplit(":", 1)[1]) for line in out.splitlines()[1:] if line.strip()}


@pytest.mark.skipif(shutil.which("lsof") is None, reason="needs lsof to list the process's listening ports")
def test_demos_port_zero_starts_only_the_service(tmp_path):
    port = _free_port()
    proc = _start(tmp_path, port, 0)
    try:
        svc = _wait_health(f"http://127.0.0.1:{port}/health", proc, tmp_path / "server.log")
        assert svc.status_code == 200
        # no demos server: once the service answers, the process listens on the service port only —
        # any other port (where a demos server would be) refuses connections from it
        assert _listening_ports(proc.pid) == {port}
    finally:
        _stop(proc)
    assert "demos_startup" not in _events((tmp_path / "server.log").read_text())  # the whole run


def test_demos_port_taken_exits_1_cleanly_and_frees_the_service_port(tmp_path):
    """Regression (5B audit M1): the demos server cannot bind → uvicorn's ``sys.exit(1)`` inside its
    task must not escape the loop and cancel the service mid-startup (exit 3 + CancelledError
    traceback). The service stops gracefully, one error line is logged, the process exits 1."""
    port = _free_port()
    log = tmp_path / "server.log"
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen(1)
        demos_port = taken.getsockname()[1]
        proc = _start(tmp_path, port, demos_port)
        try:
            code = proc.wait(timeout=60)
        except subprocess.TimeoutExpired:
            _stop(proc)
            raise AssertionError("server kept running with its demos port taken:\n" + log.read_text()[-3000:])
    text = log.read_text()
    assert code == 1, text[-3000:]
    assert "Traceback" not in text and "CancelledError" not in text, text[-3000:]
    assert "server_failed_to_start" in _events(text), text[-3000:]
    # the service port is not left listening: nothing answers there, and it can be bound again
    with pytest.raises(httpx.HTTPError):
        httpx.get(f"http://127.0.0.1:{port}/health", timeout=2)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as again:
        again.bind(("127.0.0.1", port))


def test_python_m_code0_demos_refuses_local(tmp_path):
    env = dict(os.environ)
    env.update({"CODE0_ENV": "local", "CODE0_ENV_FILE": "", "CODE0_DATA_DIR": str(tmp_path)})
    r = subprocess.run([sys.executable, "-m", "code0", "demos"], cwd=str(ROOT), env=env,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 2 and "refusing to start" in r.stderr and "Traceback" not in r.stderr
