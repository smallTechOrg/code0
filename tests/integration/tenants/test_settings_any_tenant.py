"""R2-E — Settings for any team (spec/roadmap.md → R2-E required tests 2–4): status shape for the owner
tenant and a fallback team, role gates on every route, per-tenant secret creation over the API."""

from __future__ import annotations

import pytest

from code0.claude import policy
from code0.db.engine import session_scope
from code0.db.models import Build, TenantSettings, utcnow
from code0.builds import worker_ops
from code0.tenants.store import SECRET_PREFIX, secret_id

SENTINEL = "sk-ant-oat01-SENTINEL" + "Zq7" * 12
OWNER_SAVED = "smalltech-saved-" + "St1" * 10
SLUGS = ["smalltech", "acme", "a1", "a-b", "0x", "a" + "b" * 30]


@pytest.mark.parametrize("slug", SLUGS)
def test_secret_id_is_prefix_plus_slug(slug):
    assert secret_id(slug) == "code0-claude-token-" + slug == SECRET_PREFIX + slug


def row(tenant):
    with session_scope() as s:
        r = s.get(TenantSettings, tenant)
        if r is not None:
            s.expunge(r)
        return r


def slot_build(make_build, make_user, tenant):
    now = utcnow()
    user = make_user(email=f"owner@{tenant}.example", tenant=tenant)
    b = make_build(status="running", title="T", brief="B", phase1_path="p", started_at=now,
                   queued_at=now, heartbeat_at=now, tenant=tenant, user=user)
    with session_scope() as s:
        code = worker_ops.issue_claim(s.get(Build, b.id))
    return b, code


async def claim_env(client, build, code):
    r = await client.post(f"/internal/builds/{build.id}/claim", json={"execution": "local:4242"},
                          headers={"Authorization": f"Bearer {code}"})
    assert r.status_code == 200, r.text
    return r.json()["claude_env"]


async def test_fallback_team_status_save_and_remove(client, sign_in_tenant, db_store):
    a = sign_in_tenant("admin", tenant="acme")
    body = (await client.get("/api/tenant/claude", headers=a.h)).json()
    assert (body["source"], body["shared"], body["default_for_others"]) == ("owner", True, False)

    r = await client.put("/api/tenant/claude", json={"token": SENTINEL}, headers=a.h)
    assert r.status_code == 200
    body = r.json()
    assert (body["source"], body["shared"], body["default_for_others"]) == ("tenant", False, False)
    assert policy.get_policy().decide("acme", "build").pool == "tenant:acme"

    body = (await client.delete("/api/tenant/claude", headers=a.h)).json()
    assert (body["source"], body["shared"]) == ("owner", True)
    assert policy.get_policy().decide("acme", "build").pool == "owner"


async def test_owner_tenant_status_and_its_login_is_the_default_for_others(
        client, sign_in_tenant, make_build, make_user, db_store):
    o = sign_in_tenant("admin", tenant="smalltech")
    body = (await client.get("/api/tenant/claude", headers=o.h)).json()
    assert (body["shared"], body["default_for_others"]) == (False, True)
    body = (await client.put("/api/tenant/claude", json={"token": OWNER_SAVED}, headers=o.h)).json()
    assert (body["source"], body["shared"], body["default_for_others"]) == ("tenant", False, True)
    b, code = slot_build(make_build, make_user, "acme")        # acme has no login of its own
    assert (await claim_env(client, b, code)) == {"CLAUDE_CODE_OAUTH_TOKEN": OWNER_SAVED}


@pytest.mark.parametrize("role", ["viewer", "editor"])
async def test_non_admins_of_another_team_get_403_everywhere(client, sign_in_tenant, db_store, role,
                                                             fake_claude):
    u = sign_in_tenant(role, tenant="acme")
    for method, path, body in [("GET", "/api/tenant/claude", None),
                               ("PUT", "/api/tenant/claude", {"token": SENTINEL}),
                               ("DELETE", "/api/tenant/claude", None),
                               ("POST", "/api/tenant/claude/check", None)]:
        r = await client.request(method, path, headers=u.h, json=body)
        assert r.status_code == 403, (method, path)
    assert row("acme") is None and fake_claude.calls() == []


async def test_shared_login_team_cannot_test_login(client, sign_in_tenant, db_store, fake_claude):
    a = sign_in_tenant("admin", tenant="acme")
    r = await client.post("/api/tenant/claude/check", headers=a.h)
    assert r.status_code == 409
    assert r.json()["error"]["detail"]["reason"] == "claude_login_refused"
    assert "smallTech's shared login" in r.json()["error"]["message"]
    assert fake_claude.calls() == []


async def test_first_save_creates_the_secret_over_the_api(client, sign_in_tenant, sm_store, fake_sm):
    a = sign_in_tenant("admin", tenant="acme")
    r = await client.put("/api/tenant/claude", json={"token": SENTINEL}, headers=a.h)
    assert r.status_code == 200 and r.json()["source"] == "tenant" and SENTINEL not in r.text
    [c] = fake_sm.create_requests
    assert c["secret_id"] == "code0-claude-token-acme"
    assert c["labels"] == {"product": "code0", "env": "local", "code0_tenant": "acme"}
    assert row("acme").claude_token_set is True


async def test_refused_creation_is_a_plain_409_and_nothing_is_saved(client, sign_in_tenant, sm_store,
                                                                    fake_sm):
    fake_sm.deny_create = True
    a = sign_in_tenant("admin", tenant="acme")
    r = await client.put("/api/tenant/claude", json={"token": SENTINEL}, headers=a.h)
    assert r.status_code == 409 and r.json()["error"]["code"] == "conflict"
    assert r.json()["error"]["detail"]["reason"] == "missing_secret"
    assert r.json()["error"]["message"] == ("code0 can't create this team's secret yet — ask the code0 "
                                            "operator to allow it.")
    assert SENTINEL not in r.text
    assert row("acme") is None or row("acme").claude_token_set is False


async def test_missing_grant_403_on_first_add_is_a_plain_409(client, sign_in_tenant, sm_store, fake_sm):
    fake_sm.deny_all_for_unknown = True
    a = sign_in_tenant("admin", tenant="acme")
    r = await client.put("/api/tenant/claude", json={"token": SENTINEL}, headers=a.h)
    assert r.status_code == 409 and r.json()["error"]["code"] == "conflict"
    assert r.json()["error"]["detail"]["reason"] == "missing_secret"
    assert SENTINEL not in r.text
    assert row("acme") is None or row("acme").claude_token_set is False
