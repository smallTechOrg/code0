"""Slice 5D — the demos service authenticates to code0 with its own Google ID token (B2 cloud;
spec/architecture.md → "Demos on their own origin", spec/api.md → "Phase 5 — internal callers").

In-process end to end: the demos app with ``HttpDemoSource(MetadataIdTokenProvider)`` (a fake metadata
server via ``GCE_METADATA_HOST``) → the service configured with the fake Google certs URL and
``CODE0_DEMOS_SA_EMAIL`` → serves ``mvp_fastapi``. Plus the production ``python -m code0 demos`` entry."""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[3]
_PATH = ROOT / "tests" / "fixtures" / "fake_google_oidc.py"
AUD = "http://testserver"
FASTAPI_TEXT = "Fixture FastAPI MVP says hello"


def _fake_module():
    name = "code0_tests_fake_google_oidc"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, _PATH)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


G = _fake_module()


@pytest.fixture
def google(monkeypatch):
    """Fake Google certs + metadata server; the service trusts it and knows both SA emails."""
    from code0.auth import google_idtoken
    from code0.config import reset_settings

    google_idtoken.reset_key_cache()
    fake = G.FakeGoogleOidc().start()
    monkeypatch.setenv("CODE0_GOOGLE_CERTS_URL", fake.certs_url)
    monkeypatch.setenv("CODE0_INTERNAL_URL", AUD)
    monkeypatch.setenv("CODE0_DEMOS_SA_EMAIL", G.DEMOS_SA)
    monkeypatch.setenv("CODE0_SCHEDULER_SA_EMAIL", G.SCHEDULER_SA)
    monkeypatch.setenv("GCE_METADATA_HOST", fake.metadata_host)
    reset_settings()
    try:
        yield fake
    finally:
        fake.stop()
        google_idtoken.reset_key_cache()


class SyncASGITransport(httpx.BaseTransport):
    """A sync httpx transport over an ASGI app (the bundle download runs in a worker thread)."""

    def __init__(self, app):
        self._inner = httpx.ASGITransport(app=app)

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        async def go() -> httpx.Response:
            body = b"".join(request.stream) if request.stream is not None else b""
            req = httpx.Request(request.method, request.url, headers=request.headers, content=body)
            resp = await self._inner.handle_async_request(req)
            content = b"".join([chunk async for chunk in resp.stream])
            return httpx.Response(resp.status_code, headers=resp.headers, content=content)

        return asyncio.run(go())


def metadata_source(service_app):
    from code0.demos.source import HttpDemoSource, MetadataIdTokenProvider

    return HttpDemoSource(AUD, MetadataIdTokenProvider(audience=AUD),
                          transport=httpx.ASGITransport(app=service_app),
                          bundle_transport=SyncASGITransport(service_app))


async def _demos(service_app):
    from code0.demos.app import create_demos_app

    return create_demos_app(metadata_source(service_app))


async def test_demos_app_with_a_metadata_token_serves_mvp_fastapi(google, app, make_build,
                                                                  make_snapshot, h, caplog):
    b = make_build(status="succeeded", demo_status="ready")
    make_snapshot("mvp_fastapi", b.id)
    demos = await _demos(app)
    from code0.demos.app import get_manager

    with caplog.at_level(logging.INFO):
        async with demos.router.lifespan_context(demos):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=demos),
                                         base_url="http://testserver") as c:
                try:
                    page = await h.wait_served(c, f"/apps/{b.id}/", timeout=60)
                    assert page.status_code == 200, page.text[-2000:]
                    assert FASTAPI_TEXT in page.text
                finally:
                    await get_manager(demos).close()
    # the token came from the (fake) metadata server, for code0's URL
    assert google.identity_requests
    assert all(r["params"] == {"audience": AUD, "format": "full"} and r["flavor"] == "Google"
               for r in google.identity_requests)
    # the service accepted it as the demos SA — not the local token
    oks = [r for r in caplog.records if r.message == "internal_auth" and getattr(r, "decision", "") == "ok"]
    assert oks and {r.email for r in oks} == {G.DEMOS_SA}
    # no token in any log line
    assert google.minted
    for token in google.minted:
        assert token not in caplog.text
        assert token.split(".")[2] not in caplog.text


async def test_scheduler_token_on_internal_demos_is_401_and_the_demos_token_is_200(google, client,
                                                                                   make_build):
    b = make_build(status="succeeded", demo_status="ready")
    url = f"/internal/demos/{b.id}?bundle=0"
    r = await client.get(url, headers={"Authorization": f"Bearer {google.mint(G.SCHEDULER_SA, AUD)}"})
    assert r.status_code == 401 and r.json()["error"]["message"] == "Not allowed."
    r = await client.get(url, headers={"Authorization": f"Bearer {google.mint(G.DEMOS_SA, AUD)}"})
    assert r.status_code == 200 and r.json()["kind"] == "main"
    r = await client.get(url, headers={"Authorization":
                                       f"Bearer {google.mint(G.DEMOS_SA, 'https://other.example')}"})
    assert r.status_code == 401


async def test_a_demos_token_never_authorizes_the_tick(google, client):
    """``POST /internal/tick`` is role ``scheduler``: a demos token is never accepted there — exactly 401
    (5E: the route exists; the scheduler's own token is accepted)."""
    r = await client.post("/internal/tick",
                          headers={"Authorization": f"Bearer {google.mint(G.DEMOS_SA, AUD)}"})
    assert r.status_code == 401
    assert r.json()["error"]["code"] == "unauthenticated" and r.json()["error"]["message"] == "Not allowed."
    r = await client.post("/internal/tick",
                          headers={"Authorization": f"Bearer {google.mint(G.SCHEDULER_SA, AUD)}"})
    assert r.status_code == 200 and r.json()["skipped"] is False


async def test_service_refusing_the_demos_identity_gives_the_unavailable_page(google, app,
                                                                              make_build):
    """A token of the wrong SA (the service expects another email) → the demos app's 503 page."""
    google.metadata_email = "intruder@ai-agent-boilerplate0.iam.gserviceaccount.com"
    b = make_build(status="succeeded", demo_status="ready")
    demos = await _demos(app)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=demos),
                                 base_url="http://testserver") as c:
        r = await c.get(f"/apps/{b.id}/", headers={"Accept": "text/html"})
    assert r.status_code == 503 and "unavailable" in r.text.lower()


async def test_metadata_server_down_gives_the_unavailable_page(google, app, make_build):
    google.identity_status = 500
    b = make_build(status="succeeded", demo_status="ready")
    demos = await _demos(app)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=demos),
                                 base_url="http://testserver") as c:
        r = await c.get(f"/apps/{b.id}/", headers={"Accept": "text/html"})
    assert r.status_code == 503 and "unavailable" in r.text.lower()


# ---- the production entry: python -m code0 demos ---------------------------------------------------

def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _prod_env(tmp_path: Path, **extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CODE0_", "GCE_"))}
    env.update({"CODE0_ENV": "production", "CODE0_ENV_FILE": "", "CODE0_DATA_DIR": str(tmp_path),
                "CODE0_HOST": "127.0.0.1"})
    env.update(extra)
    return env


@pytest.mark.parametrize("missing", ["CODE0_INTERNAL_URL", "CODE0_DEMOS_URL"])
def test_production_demos_entry_refuses_without_its_urls(tmp_path, missing):
    env = _prod_env(tmp_path, CODE0_PORT=str(_free_port()),
                    CODE0_INTERNAL_URL="https://code0-870371939888.us-central1.run.app",
                    CODE0_DEMOS_URL="https://code0-demos-870371939888.us-central1.run.app")
    env.pop(missing)
    r = subprocess.run([sys.executable, "-m", "code0", "demos"], cwd=str(ROOT), env=env,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 2, r.stderr[-2000:]
    assert "refusing to start" in r.stderr and missing in r.stderr and "Traceback" not in r.stderr


def test_production_demos_entry_needs_no_secret_and_asks_with_a_metadata_token(tmp_path, google):
    """``python -m code0 demos`` with only the demos service's env (no session secret, no DB): serves
    ``/health`` and asks ``CODE0_INTERNAL_URL`` with an ID token from the metadata server."""
    port = _free_port()
    internal = google.url                    # answers 404 to /internal/demos/* → "no demo"
    env = _prod_env(tmp_path, CODE0_PORT=str(port), CODE0_INTERNAL_URL=internal,
                    CODE0_DEMOS_URL=f"http://127.0.0.1:{port}", GCE_METADATA_HOST=google.metadata_host)
    log = tmp_path / "demos.log"
    with open(log, "w") as out:
        proc = subprocess.Popen([sys.executable, "-m", "code0", "demos"], cwd=str(ROOT), env=env,
                                stdout=out, stderr=subprocess.STDOUT)
    try:
        deadline = time.monotonic() + 60
        while True:
            try:
                r = httpx.get(f"http://127.0.0.1:{port}/health", timeout=2)
                break
            except httpx.HTTPError:
                if proc.poll() is not None or time.monotonic() > deadline:
                    raise AssertionError(log.read_text()[-3000:]) from None
                time.sleep(0.2)
        assert r.status_code == 200 and r.json()["ok"] is True
        r = httpx.get(f"http://127.0.0.1:{port}/apps/b_aaaaaaaaaa/", headers={"Accept": "text/html"},
                      timeout=10)
        assert r.status_code == 404                                    # the service said "no demo"
        assert google.identity_requests
        assert google.identity_requests[-1]["params"] == {"audience": internal, "format": "full"}
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()
    text = log.read_text()
    assert "Traceback" not in text, text[-3000:]
    for token in google.minted:
        assert token not in text
