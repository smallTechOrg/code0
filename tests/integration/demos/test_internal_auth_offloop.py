"""Slice 5E (5D-audit follow-up) — internal-caller auth never blocks the event loop: with Google's certs
endpoint hanging for 3 s, a ``GET /internal/demos/{id}`` and a ``POST /internal/tick`` in flight leave the
loop free — a ``asyncio.sleep(0)`` heartbeat in the same loop and a concurrent ``GET /health`` both
complete in < 100 ms (spec/architecture.md → "Demos on their own origin" → event-loop safety)."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[3]
AUD = "http://testserver"
BLOCK_S = 3.0


def _fake_module():
    name = "code0_tests_fake_google_oidc"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, ROOT / "tests" / "fixtures" / "fake_google_oidc.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


G = _fake_module()


class BlockingCerts:
    """Google's certs endpoint, held on an Event (≤ ``BLOCK_S``) before it answers the fake's JWKS."""

    def __init__(self, google):
        self.google = google
        self.hit = threading.Event()
        self.release = threading.Event()
        self.hits = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):  # noqa: N802
                outer.hits += 1
                outer.hit.set()
                outer.release.wait(BLOCK_S)
                body = json.dumps(outer.google.jwks()).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05},
                                       daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}/oauth2/v3/certs"

    def stop(self):
        self.release.set()
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def blocked(monkeypatch):
    from code0.auth import google_idtoken
    from code0.builds import tick
    from code0.config import reset_settings

    google_idtoken.reset_key_cache()
    tick.reset_state()
    fake = G.FakeGoogleOidc().start()
    certs = BlockingCerts(fake)
    monkeypatch.setenv("CODE0_GOOGLE_CERTS_URL", certs.url)
    monkeypatch.setenv("CODE0_INTERNAL_URL", AUD)
    monkeypatch.setenv("CODE0_DEMOS_SA_EMAIL", G.DEMOS_SA)
    monkeypatch.setenv("CODE0_SCHEDULER_SA_EMAIL", G.SCHEDULER_SA)
    reset_settings()
    try:
        yield fake, certs
    finally:
        certs.stop()
        fake.stop()
        google_idtoken.reset_key_cache()
        tick.reset_state()
        from code0.intake import loop

        loop.wait_in_flight(30)
        loop.shutdown()


async def _heartbeat(duration_s: float) -> float:
    """The longest gap between two turns of the event loop over ``duration_s``."""
    worst = 0.0
    end = time.monotonic() + duration_s
    last = time.monotonic()
    while last < end:
        await asyncio.sleep(0)
        now = time.monotonic()
        worst = max(worst, now - last)
        last = now
    return worst


async def test_blocked_certs_do_not_stall_the_event_loop(blocked, app, make_build):
    google, certs = blocked
    b = make_build(status="succeeded", demo_status="ready")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=AUD,
                                 timeout=30) as c:
        demos = asyncio.create_task(c.get(f"/internal/demos/{b.id}?bundle=0", headers={
            "Authorization": f"Bearer {google.mint(G.DEMOS_SA, AUD)}"}))
        tick_call = asyncio.create_task(c.post("/internal/tick", headers={
            "Authorization": f"Bearer {google.mint(G.SCHEDULER_SA, AUD)}"}))
        assert await asyncio.to_thread(certs.hit.wait, 5)          # the key fetch is hanging now
        t0 = time.monotonic()
        health = await c.get("/health")                             # concurrent with both
        health_s = time.monotonic() - t0
        worst_gap = await _heartbeat(0.5)
        assert not demos.done() and not tick_call.done()           # both still waiting on the certs
        assert health.status_code == 200 and health_s < 0.1, f"/health took {health_s:.3f}s"
        assert worst_gap < 0.1, f"event loop stalled for {worst_gap:.3f}s"
        certs.release.set()
        r_demos, r_tick = await demos, await tick_call
    assert r_demos.status_code == 200 and r_demos.json()["kind"] == "main"
    assert r_tick.status_code == 200 and r_tick.json()["skipped"] is False
    assert certs.hits == 1                                          # one fetch served both callers


async def test_a_refused_token_with_blocked_certs_is_still_a_401_off_the_loop(blocked, app):
    google, certs = blocked
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=AUD,
                                 timeout=30) as c:
        call = asyncio.create_task(c.post("/internal/tick", headers={
            "Authorization": f"Bearer {google.mint(G.DEMOS_SA, AUD)}"}))
        assert await asyncio.to_thread(certs.hit.wait, 5)
        assert await _heartbeat(0.3) < 0.1
        certs.release.set()
        r = await call
    assert r.status_code == 401 and r.json()["error"]["message"] == "Not allowed."


async def test_no_token_never_touches_the_certs(blocked, app):
    _google, certs = blocked
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=AUD) as c:
        assert (await c.post("/internal/tick")).status_code == 401
        assert (await c.get("/internal/demos/b_aaaaaaaaaa")).status_code == 401
    assert certs.hits == 0
