"""Slice 5B (B1) — the origin guard on the code0 service (spec/api.md → "Origin guard").

Cross-site browser calls to ``/api/*``, ``/internal/*`` and non-GET ``/auth/*`` are refused with 403
``forbidden``; server-to-server callers (no ``Sec-Fetch-*``/``Origin``: the worker, the demos app, the
scheduler, curl), same-origin browser calls and top-level navigations to code0's pages keep working.
"""

from __future__ import annotations

import logging

import pytest

from code0.builds import queue, worker_ops
from code0.db.engine import session_scope
from code0.db.models import Build, utcnow

DEMOS = "http://127.0.0.1:8002"         # the default local demos origin
REFUSED = "This request came from another site."


def _refused(r) -> bool:
    return (r.status_code == 403 and r.json()["error"]["code"] == "forbidden"
            and r.json()["error"]["message"] == REFUSED)


@pytest.mark.parametrize("headers", [
    {"Sec-Fetch-Site": "cross-site"},
    {"Sec-Fetch-Site": "same-site"},                     # 127.0.0.1:8002 → 127.0.0.1:8001 (ports ignored)
    {"Origin": DEMOS},
    {"Origin": "null"},                                  # a sandboxed / opaque document
    {"Origin": "https://evil.example"},
    {"Referer": f"{DEMOS}/apps/b_aaaaaaaaaa/"},
    {"Sec-Fetch-Site": "same-origin", "Origin": DEMOS},  # any one signal is enough
], ids=["cross-site", "same-site", "origin-demos", "origin-null", "origin-other", "referer-demos",
        "mixed"])
async def test_api_me_with_a_session_is_refused_cross_site(client, sign_in, headers, caplog):
    e = sign_in("editor")
    with caplog.at_level(logging.WARNING, logger="code0.origin_guard"):
        r = await client.get("/api/me", headers=e.cookie_header | headers)
    assert _refused(r), r.text
    assert "csrf_token" not in r.text
    assert any(rec.message == "origin_refused" for rec in caplog.records)


@pytest.mark.parametrize("headers", [
    {},                                                  # no browser headers at all (curl, servers)
    {"Sec-Fetch-Site": "same-origin"},
    {"Sec-Fetch-Site": "none"},                          # typed URL / bookmark
    {"Sec-Fetch-Site": "same-origin", "Origin": "http://testserver"},   # the request's own origin
    {"Origin": "http://localhost:8001"},                 # CODE0_PUBLIC_URL's origin
    {"Referer": "http://testserver/b/b_aaaaaaaaaa"},
], ids=["none", "same-origin", "fetch-none", "own-origin", "public-origin", "own-referer"])
async def test_api_me_same_origin_and_server_calls_pass(client, sign_in, headers):
    e = sign_in("editor")
    r = await client.get("/api/me", headers=e.cookie_header | headers)
    assert r.status_code == 200, r.text
    assert r.json()["csrf_token"] == e.csrf


async def test_state_changing_api_and_auth_posts_are_refused_cross_site(client, sign_in):
    e = sign_in("editor")
    r = await client.post("/api/builds", json={"idea": "a booking page for rooms"},
                          headers=e.cookie_header | e.headers | {"Sec-Fetch-Site": "same-site"})
    assert _refused(r)
    r = await client.post("/auth/logout", headers=e.cookie_header | e.headers | {"Origin": DEMOS})
    assert _refused(r)
    with session_scope() as s:
        assert s.query(Build).count() == 0


async def test_pages_and_get_auth_are_not_guarded(client, sign_in, make_build):
    e = sign_in("viewer")
    b = make_build()
    cross = {"Sec-Fetch-Site": "cross-site", "Accept": "text/html"}
    home = await client.get("/", headers=e.cookie_header | cross)
    assert home.status_code == 200 and "<html" in home.text.lower()
    page = await client.get(f"/b/{b.id}", headers=e.cookie_header | cross)
    assert page.status_code == 200
    login = await client.get("/login", headers=cross)
    assert login.status_code == 200
    # a GET under /auth/ (e.g. Zer0's callback redirect) is a navigation, never refused by the guard
    cb = await client.get("/auth/zer0/callback?code=x&state=y", headers=cross)
    assert REFUSED not in cb.text
    health = await client.get("/health", headers=cross)
    assert health.status_code == 200


# ---- the worker's endpoints: no browser headers → unaffected ---------------------------------------


@pytest.fixture
def _quiet_dispatch(app):
    class Runner:
        def start(self, build_id, env):
            return "local:999999"

        def is_alive(self, ref):
            return False

        def stop(self, ref):
            pass

    app.state.dispatcher = queue.Dispatcher(Runner())


async def test_worker_claim_heartbeat_and_blob_put_still_work(client, make_build, _quiet_dispatch):
    now = utcnow()
    b = make_build(status="running", title="T", brief="B", phase1_path="p", started_at=now,
                   queued_at=now, heartbeat_at=now)
    with session_scope() as s:
        code = worker_ops.issue_claim(s.get(Build, b.id))
    r = await client.post(f"/internal/builds/{b.id}/claim", json={"execution": "local:4242"},
                          headers={"Authorization": f"Bearer {code}"})
    assert r.status_code == 200, r.text
    token = r.json()["token"]
    bearer = {"Authorization": f"Bearer {token}"}
    assert (await client.post(f"/internal/builds/{b.id}/heartbeat", headers=bearer)).status_code == 200
    key = f"builds/{b.id}/repo.bundle"
    r = await client.post(f"/internal/builds/{b.id}/storage/grants", headers=bearer,
                          json={"ops": [{"method": "PUT", "key": key}]})
    assert r.status_code == 200, r.text
    put = await client.put(r.json()["grants"][0]["url"], content=b"bundle-bytes")
    assert put.status_code == 200, put.text
    # ... and the same heartbeat from a browser on another site is refused
    r = await client.post(f"/internal/builds/{b.id}/heartbeat",
                          headers=bearer | {"Sec-Fetch-Site": "cross-site"})
    assert _refused(r)


def test_guarded_paths():
    from code0.origin_guard import guarded

    assert guarded("/api/me", "GET") and guarded("/internal/demos/x", "GET")
    assert guarded("/auth/logout", "POST") and guarded("/auth/dev", "POST")
    assert not guarded("/auth/zer0/callback", "GET") and not guarded("/auth/zer0/login", "HEAD")
    for path in ("/", "/b/b_aaaaaaaaaa", "/static/app.js", "/health", "/healthz", "/mcp",
                 "/apps/b_aaaaaaaaaa/", "/login", "/settings"):
        assert not guarded(path, "POST"), path


# ---- Round 2 R1-D: production config — the custom domain and the run.app origin are both "own" ------

PROD_PUBLIC = "https://code0.smalltech.in"
PROD_INTERNAL = "https://code0-870371939888.us-central1.run.app"
PROD_DEMOS = "https://code0-demos-870371939888.us-central1.run.app"


@pytest.fixture
def prod_transport(monkeypatch):
    import httpx

    from code0.config import reset_settings
    from code0.main import create_app

    monkeypatch.setenv("CODE0_ENV", "production")
    monkeypatch.setenv("CODE0_PUBLIC_URL", PROD_PUBLIC)
    monkeypatch.setenv("CODE0_INTERNAL_URL", PROD_INTERNAL)
    monkeypatch.setenv("CODE0_DEMOS_URL", PROD_DEMOS)
    reset_settings()
    yield httpx.ASGITransport(app=create_app())
    reset_settings()


@pytest.fixture
def prod_client(prod_transport):
    import httpx

    return httpx.AsyncClient(transport=prod_transport, base_url=PROD_PUBLIC)


async def test_prod_public_origin_is_allowed(prod_client, sign_in):
    e = sign_in("editor")
    async with prod_client as c:
        r = await c.get("/api/me", headers=e.cookie_header | {"Origin": PROD_PUBLIC})
    assert r.status_code == 200, r.text


async def test_prod_internal_origin_is_allowed_behind_the_tls_proxy(prod_transport, sign_in):
    """Real Cloud Run: the container sees scheme http, the browser's Origin is https. Only the
    CODE0_INTERNAL_URL allowance (not the request's own scheme://host) lets this through."""
    import httpx

    e = sign_in("editor")
    host = PROD_INTERNAL.split("//", 1)[1]
    async with httpx.AsyncClient(transport=prod_transport, base_url=f"http://{host}") as c:
        r = await c.get("/api/me", headers=e.cookie_header | {"Origin": PROD_INTERNAL})
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("headers", [
    {"Origin": "https://zer0.smalltech.in"},
    {"Sec-Fetch-Site": "same-site"},                     # another *.smalltech.in page
    {"Origin": PROD_DEMOS},
], ids=["other-smalltech-host", "same-site", "demos-origin"])
async def test_prod_other_origins_are_refused(prod_client, sign_in, headers):
    e = sign_in("editor")
    async with prod_client as c:
        r = await c.get("/api/me", headers=e.cookie_header | headers)
    assert _refused(r), r.text
