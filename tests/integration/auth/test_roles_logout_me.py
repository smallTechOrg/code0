"""Role dependencies, /api/me, logout — against the real app and DB."""

from __future__ import annotations

from datetime import timedelta

import pytest
from fastapi import Depends
from sqlalchemy import select, update

from code0.auth.routes import require_admin, require_editor, require_viewer
from code0.db.engine import session_scope
from code0.db.models import WebSession, utcnow


@pytest.fixture
def guarded_app(app):
    @app.get("/api/_t/read")
    def read(user=Depends(require_viewer)):
        return {"role": user.role.value}

    @app.post("/api/_t/builds", status_code=201)
    def start_build(user=Depends(require_editor)):
        return {"by": user.email}

    @app.post("/api/_t/settings")
    def settings_(user=Depends(require_admin)):
        return {"ok": True}

    return app


@pytest.fixture
async def gclient(guarded_app):
    import httpx

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=guarded_app),
                                 base_url="http://testserver") as c:
        yield c


async def test_viewer_reads_but_cannot_start_builds(gclient, sign_in):
    v = sign_in("viewer")
    assert (await gclient.get("/api/_t/read", headers=v.cookie_header)).json() == {"role": "viewer"}
    resp = await gclient.post("/api/_t/builds", headers=v.cookie_header | v.headers)
    assert resp.status_code == 403 and resp.json()["error"]["code"] == "forbidden"


async def test_editor_starts_builds_admin_does_settings(gclient, sign_in):
    e = sign_in("editor")
    assert (await gclient.post("/api/_t/builds", headers=e.cookie_header | e.headers)).status_code == 201
    assert (await gclient.post("/api/_t/settings", headers=e.cookie_header | e.headers)).status_code == 403
    a = sign_in("admin")
    assert (await gclient.post("/api/_t/builds", headers=a.cookie_header | a.headers)).status_code == 201
    assert (await gclient.post("/api/_t/settings", headers=a.cookie_header | a.headers)).status_code == 200


async def test_editor_without_csrf_is_refused(gclient, sign_in):
    e = sign_in("editor")
    resp = await gclient.post("/api/_t/builds", headers=e.cookie_header)
    assert resp.status_code == 403 and resp.json()["error"]["code"] == "csrf"


async def test_me_requires_session(client):
    resp = await client.get("/api/me")
    assert resp.status_code == 401 and resp.json()["error"]["code"] == "unauthenticated"


async def test_me_with_expired_session_is_401(client, sign_in):
    v = sign_in("viewer")
    with session_scope() as db:
        db.execute(update(WebSession).values(expires_at=utcnow() - timedelta(seconds=1)))
    assert (await client.get("/api/me", headers=v.cookie_header)).status_code == 401


async def test_me_shape(client, sign_in):
    e = sign_in("editor", email="ed@smalltech.in")
    body = (await client.get("/api/me", headers=e.cookie_header)).json()
    assert set(body) == {"user", "tenant", "owner_tenant", "claude_login", "role", "csrf_token", "dev",
                         "prefs", "notify_available"}  # Phase 3 (3B), R2-B
    assert body["owner_tenant"] is True and body["claude_login"]["shared"] is False
    assert body["prefs"] == {"notify_default": False} and body["notify_available"] is False
    assert set(body["user"]) == {"id", "email", "name", "picture"}
    assert body["user"]["id"] == str(e.user_id) and body["csrf_token"] == e.csrf


async def test_logout_ends_session(client, sign_in):
    v = sign_in("viewer")
    resp = await client.post("/auth/logout", headers=v.cookie_header | v.headers)
    assert resp.status_code == 302 and resp.headers["location"] == "/login"
    assert 'code0_session=""' in resp.headers["set-cookie"] or "Max-Age=0" in resp.headers["set-cookie"]
    with session_scope() as db:
        assert db.execute(select(WebSession)).first() is None
    assert (await client.get("/api/me", headers=v.cookie_header)).status_code == 401


async def test_logout_accepts_form_csrf(client, sign_in):
    v = sign_in("viewer")
    resp = await client.post("/auth/logout", headers=v.cookie_header, data={"csrf_token": v.csrf})
    assert resp.status_code == 302


async def test_logout_without_csrf_is_refused(client, sign_in):
    v = sign_in("viewer")
    resp = await client.post("/auth/logout", headers=v.cookie_header)
    assert resp.status_code == 403 and resp.json()["error"]["code"] == "csrf"
    assert (await client.get("/api/me", headers=v.cookie_header)).status_code == 200


async def test_logout_without_session_is_401(client):
    assert (await client.post("/auth/logout")).status_code == 401
