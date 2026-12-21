"""Dev login (local only) through the app: real DB writes, session cookie, refusal outside local."""

from __future__ import annotations

import pytest
from sqlalchemy import select

from code0.db.engine import session_scope
from code0.db.models import User, WebSession


@pytest.fixture
def dev_on(monkeypatch):
    from code0.config import reset_settings

    monkeypatch.setenv("CODE0_DEV_LOGIN", "1")
    reset_settings()


GATE = {"email": "gate@smalltech.in", "name": "Gate", "role": "editor"}


async def test_dev_login_happy_path(dev_on, client):
    resp = await client.post("/auth/dev", data=GATE)
    assert resp.status_code == 302 and resp.headers["location"] == "/"
    assert "code0_session=" in resp.headers["set-cookie"]
    me = (await client.get("/api/me")).json()
    assert me["role"] == "editor" and me["dev"] is True and me["tenant"] == "smalltech"
    assert me["user"]["email"] == "gate@smalltech.in" and me["user"]["name"] == "Gate"
    with session_scope() as db:
        user = db.execute(select(User)).scalar_one()
        assert (user.tenant, user.sub) == ("smalltech", "dev:gate@smalltech.in")
        assert db.execute(select(WebSession.role)).scalar_one() == "editor"


async def test_dev_login_twice_reuses_user(dev_on, client):
    await client.post("/auth/dev", data=GATE)
    await client.post("/auth/dev", data=GATE | {"email": "GATE@smalltech.in ", "role": "viewer"})
    with session_scope() as db:
        assert len(db.execute(select(User)).scalars().all()) == 1
        # the browser's first session row was deleted, not left behind
        assert db.execute(select(WebSession.role)).scalars().all() == ["viewer"]
    assert (await client.get("/api/me")).json()["role"] == "viewer"


async def test_dev_login_form_is_labelled(dev_on, client):
    resp = await client.get("/auth/dev")
    assert resp.status_code == 200
    assert "DEV SIGN-IN — local only" in resp.text and 'name="role"' in resp.text


async def test_dev_login_tenant_field(dev_on, client):
    resp = await client.post("/auth/dev", data=GATE | {"tenant": "acme"})
    assert resp.status_code == 302
    assert (await client.get("/api/me")).json()["tenant"] == "acme"
    with session_scope() as db:
        user = db.execute(select(User)).scalar_one()
        assert (user.tenant, user.sub) == ("acme", "dev:gate@smalltech.in")


async def test_dev_login_empty_tenant_is_owner(dev_on, client):
    resp = await client.post("/auth/dev", data=GATE | {"tenant": ""})
    assert resp.status_code == 302
    assert (await client.get("/api/me")).json()["tenant"] == "smalltech"


async def test_dev_login_bad_tenant_is_422(dev_on, client):
    resp = await client.post("/auth/dev", data=GATE | {"tenant": "Acme Corp"})
    assert resp.status_code == 422
    err = resp.json()["error"]
    assert err["code"] == "validation" and err["detail"]["field"] == "tenant"
    assert err["message"] == ("Enter a team id: 2–31 lowercase letters, digits or dashes, "
                              "starting with a letter or digit.")
    with session_scope() as db:
        assert db.execute(select(User)).first() is None


async def test_dev_form_has_tenant_input(dev_on, client):
    assert '<input name="tenant"' in (await client.get("/auth/dev")).text


async def test_unknown_role_gets_least_privilege(dev_on, client):
    await client.post("/auth/dev", data=GATE | {"role": "superuser"})
    assert (await client.get("/api/me")).json()["role"] == "viewer"


async def test_dev_login_next_is_path_only(dev_on, client):
    resp = await client.post("/auth/dev", data=GATE | {"next": "/b/7"})
    assert resp.headers["location"] == "/b/7"
    resp = await client.post("/auth/dev", data=GATE | {"next": "//evil.example"})
    assert resp.headers["location"] == "/"


async def test_dev_login_bad_email_is_validation_error(dev_on, client):
    resp = await client.post("/auth/dev", data={"email": "nope", "role": "editor"})
    assert resp.status_code == 422 and resp.json()["error"]["code"] == "validation"
    resp = await client.post("/auth/dev", data={"role": "editor"})
    assert resp.status_code == 422
    with session_scope() as db:
        assert db.execute(select(User)).first() is None


async def test_dev_login_off_is_404(client):
    assert (await client.get("/auth/dev")).status_code == 404
    resp = await client.post("/auth/dev", data=GATE)
    assert resp.status_code == 404 and resp.json()["error"]["code"] == "not_found"
    with session_scope() as db:
        assert db.execute(select(User)).first() is None


async def test_dev_login_404_in_production(monkeypatch):
    import httpx

    from code0.config import reset_settings
    from code0.main import create_app

    monkeypatch.setenv("CODE0_ENV", "production")
    monkeypatch.setenv("CODE0_DEMOS_URL", "https://demos.example.test")  # Phase 5: required there
    reset_settings()
    app = create_app()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        assert (await c.post("/auth/dev", data=GATE)).status_code == 404


def test_dev_login_in_production_refuses_to_start(monkeypatch):
    from code0.config import ConfigError, reset_settings
    from code0.main import create_app

    monkeypatch.setenv("CODE0_ENV", "production")
    monkeypatch.setenv("CODE0_DEV_LOGIN", "1")
    reset_settings()
    with pytest.raises((ConfigError, ValueError), match="CODE0_DEV_LOGIN=1 is only allowed"):
        create_app()
