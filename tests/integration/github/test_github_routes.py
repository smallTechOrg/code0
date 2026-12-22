"""R3-C required tests 6-7: ``GET /api/github/status`` and ``GET /api/github/repos``."""

from __future__ import annotations

import logging
from datetime import timedelta

import pytest

from code0.auth.sessions import create_session, upsert_user
from code0.db.engine import session_scope
from code0.db.models import utcnow
from code0.github import access, delegations
from code0.github.exchange import Delegation


@pytest.fixture(autouse=True)
def _guard(caplog):
    caplog.set_level(logging.DEBUG)
    access.reset_caches()
    yield
    access.reset_caches()
    blob = caplog.text + " ".join(str(r.__dict__) for r in caplog.records)
    assert "z0d_" not in blob and "ghs_" not in blob


@pytest.fixture
def zer0(fake_exchange):
    fake_exchange.connected["acme"] = "acme-org"
    fake_exchange.connected["smalltech"] = "smallTechOrg"
    return fake_exchange


def _real_user(tenant, role, ex=None, delegate=True):
    with session_scope() as s:
        user = upsert_user(s, tenant=tenant, sub=f"u_{role}_{tenant}", email=f"{role}@{tenant}.example", name=role)
        cookie, row = create_session(s, user.id, role)
        if delegate:
            delegations.save(s, user, Delegation(token=ex.make_delegation(tenant, user.sub),
                                                 expires_at=utcnow() + timedelta(hours=12)))
        return {"Cookie": f"code0_session={cookie}", "X-CSRF-Token": row.csrf_token}


async def test_status_for_a_connected_team(zer0, client):
    h = _real_user("acme", "editor", zer0)
    r = await client.get("/api/github/status", headers=h)
    assert r.status_code == 200
    assert r.json() == {"available": True, "source": "zer0", "account": "acme-org", "reason": None,
                        "message": None, "zer0_message": None}
    assert "ghs_" not in r.text and "z0d_" not in r.text
    (req,) = zer0.requests
    assert req["scope"] == "github:read" and req["tenant"] == "acme"
    await client.get("/api/github/status", headers=h)                 # cached 60 s per user
    assert len(zer0.requests) == 1


async def test_status_viewer_allowed_and_anonymous_refused(zer0, client):
    h = _real_user("acme", "viewer", zer0)
    assert (await client.get("/api/github/status", headers=h)).json()["available"] is True
    assert (await client.get("/api/github/status")).status_code == 401


async def test_status_for_a_team_without_a_connection(zer0, client):
    h = _real_user("beta", "editor", zer0)
    r = await client.get("/api/github/status", headers=h)
    body = r.json()
    assert r.status_code == 200 and body["available"] is False and body["account"] is None
    assert body["reason"] == "not_connected" and body["message"] == "Connect GitHub for your team in Zer0 first."
    assert "GitHub is not connected for beta" in body["zer0_message"]


async def test_status_without_a_delegation(zer0, client):
    h = _real_user("acme", "editor", zer0, delegate=False)
    body = (await client.get("/api/github/status", headers=h)).json()
    assert body["available"] is False and body["reason"] == "no_delegation"
    assert body["message"] == "Sign out and sign in again so code0 can use GitHub for you."
    assert zer0.requests == []


async def test_status_without_an_issuer(client, sign_in):
    s = sign_in("viewer", tenant="acme")
    body = (await client.get("/api/github/status", headers=s.cookie_header)).json()
    assert body["available"] is False and body["reason"] == "not_configured"
    assert body["message"] == "GitHub via Zer0 isn't set up for this code0 yet."


async def test_status_when_zer0_is_down(zer0, client):
    h = _real_user("acme", "editor", zer0)
    zer0.fail_next(1, "server_error", 500)
    r = await client.get("/api/github/status", headers=h)
    assert r.status_code == 200 and r.json()["reason"] == "unavailable"


async def test_status_pat_source(client, monkeypatch, sign_in):
    from code0.config import reset_settings

    monkeypatch.setenv("CODE0_GITHUB_SOURCE", "pat")
    monkeypatch.setenv("CODE0_GITHUB_TOKEN", "ghp_pat_value")
    monkeypatch.setenv("CODE0_GITHUB_ORG", "localOrg")
    reset_settings()
    s = sign_in("viewer", tenant="acme")
    body = (await client.get("/api/github/status", headers=s.cookie_header)).json()
    assert body["available"] is True and body["source"] == "pat" and body["account"] == "localOrg"
    assert "ghp_pat_value" not in str(body)


async def test_dev_login_user_borrows_locally(zer0, client, sign_in):
    s = sign_in("editor", tenant="acme")
    body = (await client.get("/api/github/status", headers=s.cookie_header)).json()
    assert body["available"] is True and body["account"] == "acme-org"
    assert zer0.requests[0]["subject_kind"] == "dev"


@pytest.fixture
def acme_repos(fake_github):
    for i in range(150):
        fake_github.stub_repo(f"acme-org/app-{i:03d}", archived=i in (7, 8),
                              pushed_at=f"2026-01-{1 + i // 10:02d}T00:{i % 10:02d}:00Z",
                              description="d" * 300)
    fake_github.stub_repo("smallTechOrg/payroll")
    fake_github.stub_repo("acme-org/Greeter-Service", pushed_at="2025-01-01T00:00:00Z")
    return fake_github


async def test_repos_lists_the_teams_org_only_newest_first(zer0, client, acme_repos):
    h = _real_user("acme", "editor", zer0)
    r = await client.get("/api/github/repos", headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    pages = [p for m, p, ok in acme_repos.requests if p == "/installation/repositories"]
    assert len(pages) == 2                                             # 151 acme repos: 100 + 51
    assert body["account"] == "acme-org" and body["total"] == 149      # 151 - 2 archived
    assert len(body["repos"]) == 100
    names = [x["full_name"] for x in body["repos"]]
    assert "acme-org/app-007" not in names and "acme-org/app-008" not in names
    assert not any(n.startswith("smallTechOrg/") for n in names)
    pushed = [x["pushed_at"] for x in body["repos"]]
    assert pushed == sorted(pushed, reverse=True)
    first = body["repos"][0]
    assert set(first) == {"full_name", "name", "private", "description", "default_branch", "pushed_at",
                          "html_url"} and len(first["description"]) == 200
    assert first["name"] == first["full_name"].split("/")[1]
    assert "ghs_" not in r.text


async def test_repos_query_filters_case_insensitively(zer0, client, acme_repos):
    h = _real_user("acme", "editor", zer0)
    body = (await client.get("/api/github/repos", params={"q": "greeter"}, headers=h)).json()
    assert [x["full_name"] for x in body["repos"]] == ["acme-org/Greeter-Service"] and body["total"] == 1
    body = (await client.get("/api/github/repos", params={"q": "ACME-ORG/APP-00"}, headers=h)).json()
    assert body["total"] == 8                                          # app-000..009 minus archived 7, 8
    assert (await client.get("/api/github/repos", params={"q": "x" * 101}, headers=h)).status_code == 422


async def test_repos_needs_an_editor(zer0, client, acme_repos):
    h = _real_user("acme", "viewer", zer0)
    assert (await client.get("/api/github/repos", headers=h)).status_code == 403
    assert (await client.get("/api/github/repos")).status_code == 401
    assert zer0.requests == []


async def test_repos_github_access_errors(zer0, client, acme_repos):
    h = _real_user("beta", "editor", zer0)
    r = await client.get("/api/github/repos", headers=h)
    assert r.status_code == 409
    err = r.json()["error"]
    assert err["code"] == "conflict" and err["message"] == "Connect GitHub for your team in Zer0 first."
    assert err["detail"]["reason"] == "github_not_connected" and "not connected for beta" in err["detail"]["zer0"]
    h2 = _real_user("acme", "editor", zer0)
    zer0.fail_next(1, "temporarily_unavailable", 400)
    r = await client.get("/api/github/repos", headers=h2)
    assert r.status_code == 503 and r.json()["error"]["detail"]["reason"] == "github_unavailable"
    acme_repos.fail_next(1, 500)
    r = await client.get("/api/github/repos", headers=h2)
    assert r.status_code == 503 and r.json()["error"]["detail"]["reason"] == "github_unavailable"
    h3 = _real_user("acme", "admin", zer0, delegate=False)
    r = await client.get("/api/github/repos", headers=h3)
    assert r.status_code == 409 and r.json()["error"]["detail"]["reason"] == "github_no_delegation"
