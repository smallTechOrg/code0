"""Full Zer0 OIDC sign-in through the app against a real local fake issuer (real HTTP, real RS256, real DB)."""

from __future__ import annotations

import base64
import hashlib
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from sqlalchemy import select

from code0.db.engine import session_scope
from code0.db.models import User, WebSession


async def _start(client, next_path: str = "/") -> httpx.Response:
    resp = await client.get("/auth/zer0/start", params={"next": next_path})
    assert resp.status_code == 302, resp.text
    return resp


async def _authorize(location: str) -> str:
    """Follow the authorize redirect at the fake issuer → the callback path+query."""
    async with httpx.AsyncClient() as http:
        resp = await http.get(location)
    assert resp.status_code == 302
    target = urlsplit(resp.headers["location"])
    assert target.path == "/auth/zer0/callback"
    return f"{target.path}?{target.query}"


async def _sign_in(client, next_path: str = "/") -> httpx.Response:
    start = await _start(client, next_path)
    callback = await _authorize(start.headers["location"])
    return await client.get(callback, headers={"accept": "text/html"})


def _rows():
    with session_scope() as db:
        users = db.execute(select(User)).scalars().all()
        sessions = db.execute(select(WebSession)).scalars().all()
        return [(u.tenant, u.sub, u.email, u.name, u.picture) for u in users], [s.role for s in sessions]


async def test_valid_flow_creates_user_session_and_redirects(fake_issuer, client):
    resp = await _sign_in(client, "/b/42")
    assert resp.status_code == 302
    assert resp.headers["location"] == "/b/42"
    set_cookie = resp.headers.get_list("set-cookie")
    session_cookie = next(c for c in set_cookie if c.startswith("code0_session="))
    assert "HttpOnly" in session_cookie and "samesite=lax" in session_cookie.lower()
    assert any(c.startswith("code0_login=") and "Max-Age=0" in c for c in set_cookie)  # cleared

    users, roles = _rows()
    assert users == [("smalltech", fake_issuer.subject, "ana@smalltech.in", "Ana Rao",
                      "https://example.test/ana.png")]
    assert roles == ["editor"]

    me = await client.get("/api/me")
    assert me.status_code == 200
    body = me.json()
    assert body["role"] == "editor" and body["tenant"] == "smalltech" and body["dev"] is False
    assert body["user"]["email"] == "ana@smalltech.in" and body["csrf_token"]

    # PKCE: verifier sent to the token endpoint hashes (S256) to the challenge sent to authorize.
    challenge = fake_issuer.authorize_params[0]["code_challenge"]
    verifier = fake_issuer.token_requests[0]["form"]["code_verifier"]
    assert base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode() \
        == challenge
    assert fake_issuer.token_requests[0]["authorization"].startswith("Basic ")
    params = fake_issuer.authorize_params[0]
    assert "tenant" not in params and params["scope"] == "openid email profile"
    assert params["code_challenge_method"] == "S256" and params["client_id"] == "code0"


async def test_second_sign_in_refreshes_role_and_keeps_one_user(fake_issuer, client):
    await _sign_in(client)
    fake_issuer.claims = {"roles": ["viewer"], "email": "ana.new@smalltech.in"}
    resp = await _sign_in(client)
    assert resp.status_code == 302
    users, roles = _rows()
    assert len(users) == 1 and users[0][2] == "ana.new@smalltech.in"  # keyed on (tenant, sub)
    assert roles == ["viewer"]  # signing in again replaced this browser's previous session row
    assert (await client.get("/api/me")).json()["role"] == "viewer"


@pytest.mark.parametrize("next_path", ["//evil.example/x", "https://evil.example/", "/\\evil.example"])
async def test_open_redirect_on_next_is_blocked(fake_issuer, client, next_path):
    resp = await _sign_in(client, next_path)
    assert resp.status_code == 302
    assert resp.headers["location"] == "/"


async def test_state_mismatch_refused(fake_issuer, client):
    start = await _start(client)
    callback = await _authorize(start.headers["location"])
    q = parse_qs(urlsplit(callback).query)
    resp = await client.get("/auth/zer0/callback", params={"code": q["code"][0], "state": "forged"},
                            headers={"accept": "text/html"})
    assert resp.status_code == 403
    assert "Sign-in expired, try again." in resp.text
    assert _rows() == ([], [])
    assert fake_issuer.token_requests == []  # code never exchanged


async def test_missing_login_cookie_refused(fake_issuer, client):
    start = await _start(client)
    callback = await _authorize(start.headers["location"])
    client.cookies.clear()
    resp = await client.get(callback, headers={"accept": "text/html"})
    assert resp.status_code == 403 and "Sign-in expired" in resp.text
    assert _rows() == ([], [])


@pytest.mark.parametrize("claims,reason", [
    ({"nonce": "not-the-one"}, "Sign-in expired, try again."),
    ({"tenant": "Acme"}, "This sign-in could not be verified. Try again."),
    ({"roles": []}, "You don&#x27;t have access to code0 in smalltech. Ask a Zer0 admin."),
    ({"aud": "sales0"}, "This sign-in was not issued for code0."),
])
async def test_bad_token_refused_with_plain_reason(fake_issuer, client, claims, reason):
    fake_issuer.claims = claims
    resp = await _sign_in(client)
    assert resp.status_code == 403
    assert reason in resp.text
    assert "Try again" in resp.text
    assert _rows() == ([], [])
    assert (await client.get("/api/me")).status_code == 401


async def test_code_exchange_4xx_refused(fake_issuer, client):
    fake_issuer.token_status = 400
    resp = await _sign_in(client)
    assert resp.status_code == 403 and "Sign-in expired, try again." in resp.text
    assert _rows() == ([], [])


async def test_wrong_client_secret_refused(fake_issuer, client, monkeypatch):
    from code0.config import reset_settings

    monkeypatch.setenv("CODE0_ZER0_CLIENT_SECRET", "wrong")
    reset_settings()
    resp = await _sign_in(client)
    assert resp.status_code == 403
    assert _rows() == ([], [])


async def test_authorize_error_param_refused(fake_issuer, client):
    start = await _start(client)
    state = parse_qs(urlsplit(start.headers["location"]).query)["state"][0]
    resp = await client.get("/auth/zer0/callback", params={"error": "access_denied", "state": state},
                            headers={"accept": "text/html"})
    assert resp.status_code == 403 and "did not complete" in resp.text


async def test_discovery_down_shows_unavailable_with_retry(fake_issuer, client):
    fake_issuer.discovery_down = True
    resp = await client.get("/auth/zer0/start", params={"next": "/b/1"}, headers={"accept": "text/html"})
    assert resp.status_code == 503
    assert "Zer0 sign-in is unavailable right now." in resp.text
    assert 'href="/auth/zer0/start?next=/b/1"' in resp.text


async def test_retry_link_url_encodes_next(fake_issuer, client):
    fake_issuer.discovery_down = True
    resp = await client.get("/auth/zer0/start", params={"next": "/b/1?x=1&tab=q a"},
                            headers={"accept": "text/html"})
    assert resp.status_code == 503
    assert 'href="/auth/zer0/start?next=/b/1%3Fx%3D1%26tab%3Dq%20a"' in resp.text


async def test_not_configured_says_so(client):
    resp = await client.get("/auth/zer0/start", headers={"accept": "text/html"})
    assert resp.status_code == 404
    assert "Sign-in is not configured." in resp.text
    resp = await client.get("/auth/zer0/callback?code=x&state=y")
    assert resp.status_code == 404


async def test_other_tenant_signs_in_and_is_shared(fake_issuer, client):
    fake_issuer.tenant = "acme"
    fake_issuer.claims = {"roles": ["editor"]}
    resp = await _sign_in(client, "/b/1")
    assert resp.status_code == 302 and resp.headers["location"] == "/b/1"
    assert all("tenant" not in p for p in fake_issuer.authorize_params)
    users, _ = _rows()
    assert [(u[0], u[1]) for u in users] == [("acme", fake_issuer.subject)]
    body = (await client.get("/api/me")).json()
    assert body["tenant"] == "acme" and body["owner_tenant"] is False
    assert body["claude_login"] == {"source": "owner", "shared": True}


async def test_owner_tenant_is_not_shared(fake_issuer, client):
    fake_issuer.tenant = "smalltech"
    assert (await _sign_in(client)).status_code == 302
    body = (await client.get("/api/me")).json()
    assert body["owner_tenant"] is True and body["claude_login"]["shared"] is False


async def test_same_sub_in_two_tenants_is_two_users(fake_issuer, app):
    import httpx

    out = {}
    for tenant in ("smalltech", "acme"):
        fake_issuer.tenant = tenant
        transport = httpx.ASGITransport(app=app)
        c = httpx.AsyncClient(transport=transport, base_url="http://testserver")
        assert (await _sign_in(c)).status_code == 302
        out[tenant] = c
    users, sessions = _rows()
    assert sorted(u[0] for u in users) == ["acme", "smalltech"] and len(sessions) == 2
    for tenant, c in out.items():
        assert (await c.get("/api/me")).json()["tenant"] == tenant
    first = out["smalltech"]
    resp = await first.post("/auth/logout", headers={"X-CSRF-Token": (await first.get("/api/me")).json()["csrf_token"]})
    assert resp.status_code == 302
    assert (await first.get("/api/me")).status_code == 401
    assert (await out["acme"].get("/api/me")).status_code == 200
    for c in out.values():
        await c.aclose()


@pytest.mark.parametrize("claim", [None, "Acme", "a", "x" * 32, 7, ["acme"]])
async def test_bad_tenant_claim_refused(fake_issuer, client, claim, caplog):
    import logging

    caplog.set_level(logging.INFO)
    fake_issuer.claims = {"tenant": claim}
    resp = await _sign_in(client)
    assert resp.status_code == 403
    assert "This sign-in could not be verified. Try again." in resp.text
    assert "code0_session=" not in resp.headers.get("set-cookie", "")
    assert _rows() == ([], [])
    lines = [r for r in caplog.records if r.getMessage() == "auth"]
    assert lines and lines[-1].decision == "bad_tenant"


async def test_other_tenant_without_role_names_that_tenant(fake_issuer, client):
    fake_issuer.tenant = "acme"
    fake_issuer.claims = {"roles": []}
    resp = await _sign_in(client)
    assert resp.status_code == 403
    assert "You don&#x27;t have access to code0 in acme. Ask a Zer0 admin." in resp.text
    assert _rows() == ([], [])
