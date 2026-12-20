from datetime import timedelta

import pytest
from fastapi import Depends, FastAPI

from code0.auth import sessions
from code0.db.engine import session_scope
from code0.db.models import User, WebSession
from code0.errors import install_error_handlers


@pytest.fixture
async def guarded():
    import httpx

    app = FastAPI()
    install_error_handlers(app)

    @app.get("/v")
    def v(user=Depends(sessions.require_role("viewer"))):
        return {"role": user.role, "email": user.email}

    @app.post("/e")
    def e(user=Depends(sessions.require_role("editor"))):
        return {"ok": True}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        yield c


async def test_no_session_is_401(guarded):
    r = await guarded.get("/v")
    assert r.status_code == 401 and r.json()["error"]["code"] == "unauthenticated"


async def test_viewer_reads_but_cannot_post(guarded, sign_in):
    v = sign_in("viewer")
    r = await guarded.get("/v", headers=v.cookie_header)
    assert r.status_code == 200 and r.json()["role"] == "viewer"
    r = await guarded.post("/e", headers={**v.cookie_header, **v.headers})
    assert r.status_code == 403 and r.json()["error"]["code"] == "forbidden"


async def test_editor_post_needs_csrf(guarded, sign_in):
    ed = sign_in("editor")
    r = await guarded.post("/e", headers=ed.cookie_header)
    assert r.status_code == 403 and r.json()["error"]["code"] == "csrf"
    r = await guarded.post("/e", headers={**ed.cookie_header, "X-CSRF-Token": "wrong"})
    assert r.json()["error"]["code"] == "csrf"
    r = await guarded.post("/e", headers={**ed.cookie_header, **ed.headers})
    assert r.status_code == 200


async def test_admin_satisfies_editor(guarded, sign_in):
    ad = sign_in("admin")
    assert (await guarded.post("/e", headers={**ad.cookie_header, **ad.headers})).status_code == 200


async def test_expired_session_is_401(guarded, sign_in):
    ed = sign_in("editor")
    with session_scope() as s:
        row = s.get(WebSession, sessions.hash_token(ed.cookie))
        row.expires_at = row.created_at - timedelta(seconds=1)
    assert (await guarded.get("/v", headers=ed.cookie_header)).status_code == 401


def test_cookie_is_stored_hashed_and_deletable(sign_in):
    ed = sign_in("editor")
    with session_scope() as s:
        assert s.get(WebSession, ed.cookie) is None
        assert s.get(WebSession, sessions.hash_token(ed.cookie)) is not None
        sessions.delete_session(s, ed.cookie)
    with session_scope() as s:
        assert sessions.load_session(s, ed.cookie) is None


def test_upsert_user_keys_on_tenant_and_sub_not_email():
    with session_scope() as s:
        a = sessions.upsert_user(s, tenant="smalltech", sub="u_1", email="a@x.in", name="A")
        b = sessions.upsert_user(s, tenant="smalltech", sub="u_1", email="new@x.in", name="A2")
        c = sessions.upsert_user(s, tenant="smalltech", sub="u_2", email="new@x.in", name="C")
        assert a.id == b.id != c.id
        assert s.get(User, a.id).email == "new@x.in"


def test_invalid_role_rejected():
    with pytest.raises(ValueError):
        sessions.require_role("owner")


def test_a_new_session_lives_12_hours_and_the_cookie_says_so(sign_in):
    from fastapi import Response

    assert sessions.SESSION_LIFETIME == timedelta(hours=12)
    ed = sign_in("editor")
    with session_scope() as s:
        row = s.get(WebSession, sessions.hash_token(ed.cookie))
        assert row.expires_at - row.created_at == timedelta(hours=12)
    resp = Response()
    sessions.set_session_cookie(resp, "v")
    assert "Max-Age=43200" in resp.headers["set-cookie"]
