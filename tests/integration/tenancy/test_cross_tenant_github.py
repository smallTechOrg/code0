"""R3-C required test 10 — GitHub access is per tenant: each tenant's requests use only its own delegations
and only its own org (the fake Zer0 records the tenant of every exchange)."""

from __future__ import annotations

from datetime import timedelta


from code0.db.engine import session_scope
from code0.db.models import Zer0Delegation, utcnow
from code0.github import access


async def test_status_uses_only_the_session_tenants_delegation(github_world, fake_exchange, client):
    w = github_world
    for tenant, org in ((w.B, "acme-org"), (w.A, "smallTechOrg")):
        fake_exchange.requests.clear()
        for person in (tenant.editor, tenant.admin, tenant.viewer):
            r = await client.get("/api/github/status", headers=person.h)
            assert r.status_code == 200 and r.json()["account"] == org, r.text
        assert {q["tenant"] for q in fake_exchange.requests} == {tenant.name}
        assert all(q["decision"] == "ok" for q in fake_exchange.requests)


async def test_status_ignores_a_tenant_query_parameter(github_world, fake_exchange, client):
    r = await client.get("/api/github/status", params={"tenant": "smalltech"}, headers=github_world.B.editor.h)
    assert r.json()["account"] == "acme-org"
    assert {q["tenant"] for q in fake_exchange.requests} == {"acme"}


async def test_repos_never_include_another_tenants_repos(github_world, fake_exchange, client):
    w = github_world
    b = await client.get("/api/github/repos", headers=w.B.editor.h)
    a = await client.get("/api/github/repos", headers=w.A.editor.h)
    assert [x["full_name"] for x in b.json()["repos"]] == ["acme-org/rocket"] and b.json()["account"] == "acme-org"
    assert [x["full_name"] for x in a.json()["repos"]] == ["smallTechOrg/payroll"]
    assert [(q["tenant"], q["scope"]) for q in fake_exchange.requests] == [
        ("acme", "github:read"), ("smalltech", "github:read")]
    for key, value in (("tenant", "smalltech"), ("account", "smallTechOrg"), ("q", "payroll")):
        r = await client.get("/api/github/repos", params={key: value}, headers=w.B.editor.h)
        assert "smallTechOrg" not in r.text and "payroll" not in r.text


async def test_a_delegation_row_of_another_tenant_is_unusable(github_world, fake_exchange, client,
                                                              monkeypatch):
    """A's delegation copied onto B's editor row (tenant column of A) must not be used for B (production
    shaped, so the local dev-login subject is not a way around it)."""
    from code0.config import get_settings, reset_settings

    monkeypatch.setattr(type(get_settings()), "is_local", property(lambda self: False))
    reset_settings()
    w = github_world
    with session_scope() as s:
        row = s.get(Zer0Delegation, w.B.editor.user_id)
        row.tenant = "smalltech"
    access.reset_caches()
    body = (await client.get("/api/github/status", headers=w.B.editor.h)).json()
    assert body["available"] is False and body["reason"] == "no_delegation"
    assert fake_exchange.requests == []
    r = await client.get("/api/github/repos", headers=w.B.editor.h)
    assert r.status_code == 409 and r.json()["error"]["detail"]["reason"] == "github_no_delegation"


async def test_a_borrowed_token_reaches_only_its_own_org(github_world, fake_exchange, fake_github):
    from code0.github import access as acc

    w = github_world
    with session_scope() as s:
        from code0.db.models import User

        user_b = s.get(User, w.B.editor.user_id)
        token = acc.get_access().borrow(s, user_b, ["github:read"])
    client = acc.client_for(token)
    assert client.get_repo("acme-org/rocket") is not None
    assert client.get_repo("smallTechOrg/payroll") is None            # the fake answers 404 like GitHub
    assert [r.full_name for r in client.list_installation_repos()] == ["acme-org/rocket"]


async def test_the_delegations_of_two_tenants_do_not_expire_each_other(github_world):
    with session_scope() as s:
        s.get(Zer0Delegation, github_world.A.editor.user_id).expires_at = utcnow() - timedelta(hours=1)
    with session_scope() as s:
        from code0.db.models import User
        from code0.github import delegations

        a = s.get(User, github_world.A.editor.user_id)
        b = s.get(User, github_world.B.editor.user_id)
        assert delegations.load(s, a) is None and delegations.load(s, b) is not None
