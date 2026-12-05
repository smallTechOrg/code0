"""4C audit follow-ups owned by 4D: the worker claim and the hint & retry both respect the tenant's
Claude login (``tenants.service.require_claude_login``'s rule: source ``none`` → refused; the home
tenant's owner fallback counts as a login).

- claim, tenant without a login → 403, and the build is failed (``auth``) with a plain reason instead
  of handing ``{}`` to the worker;
- claim, credential store unreadable → 503 (not 500), nothing changed, the claim still redeemable;
- ``POST /api/builds/{id}/retry``, tenant without a login → 409 "No Claude login…" before the
  transition."""

from __future__ import annotations

from datetime import timedelta

from code0 import events
from code0.builds import queue, worker_ops
from code0.db.engine import session_scope
from code0.db.models import Build, utcnow
from code0.tenants import service as tenants
from code0.tenants.store import CredentialStoreError


def _row(build_id):
    with session_scope() as s:
        b = s.get(Build, build_id)
        s.expunge(b)
        return b


def _slot_build(make_build, make_user, tenant):
    now = utcnow()
    user = make_user(email=f"owner-{tenant}@example.com", tenant=tenant)
    b = make_build(status="running", title="T", brief="B", phase1_path="p", started_at=now,
                   queued_at=now, heartbeat_at=now, tenant=tenant, user=user)
    with session_scope() as s:
        code = worker_ops.issue_claim(s.get(Build, b.id))
    return b, code


async def _claim(client, build_id, code):
    return await client.post(f"/internal/builds/{build_id}/claim", json={"execution": "local:4242"},
                             headers={"Authorization": f"Bearer {code}"})


# ---- claim ----------------------------------------------------------------------------------------------


async def test_claim_for_a_tenant_without_a_login_fails_the_build_cleanly(client, make_build, make_user,
                                                                          use_store):
    use_store("db")
    b, code = _slot_build(make_build, make_user, "acme")
    r = await _claim(client, b.id, code)
    assert r.status_code == 403 and r.json()["error"]["code"] == "forbidden"
    assert "token" not in r.text and "claude_env" not in r.text
    row = _row(b.id)
    assert (row.status, row.failure_kind) == ("failed", "auth")
    assert row.failure_reason == worker_ops.NO_LOGIN_FAILURE
    assert "Claude login" in row.failure_reason and "Settings" in row.failure_reason
    assert row.finished_at is not None and row.claim_hash is None
    assert row.bridge_token_hash is None or row.bridge_token_hash.startswith(queue.RETIRED_PREFIX)
    with session_scope() as s:
        evs = [events.to_dict(e) for e in events.since(s, b.id, 0)]
    assert evs[-1]["kind"] == "failed" and evs[-1]["detail"]["failure_kind"] == "auth"
    # the claim is dead: a second try is refused too
    assert (await _claim(client, b.id, code)).status_code == 403


async def test_claim_for_the_home_tenant_without_its_own_token_uses_the_owner(client, make_build,
                                                                              make_user, use_store):
    use_store("db")
    b, code = _slot_build(make_build, make_user, "smalltech")
    r = await _claim(client, b.id, code)
    assert r.status_code == 200, r.text
    assert _row(b.id).status == "running"


async def test_claim_with_an_unreadable_credential_store_is_503_and_retryable(client, make_build,
                                                                              make_user, monkeypatch):
    from code0.claude import credentials

    class Broken:
        def source(self, tenant):
            raise CredentialStoreError("unavailable", "Secret Manager didn't answer.")

        def env_for(self, tenant):
            raise CredentialStoreError("unavailable", "Secret Manager didn't answer.")

    b, code = _slot_build(make_build, make_user, "smalltech")
    real = credentials.get_credential_provider
    monkeypatch.setattr(credentials, "get_credential_provider", lambda settings=None: Broken())
    r = await _claim(client, b.id, code)
    assert r.status_code == 503, r.text
    assert r.json()["error"]["code"] == "unavailable"
    row = _row(b.id)
    assert row.status == "running" and row.claim_hash is not None and row.bridge_token_hash is None

    monkeypatch.setattr(credentials, "get_credential_provider", real)
    r = await _claim(client, b.id, code)
    assert r.status_code == 200 and r.json()["token"]


# ---- retry ------------------------------------------------------------------------------------------------


def _failed(make_build, make_user, tenant):
    now = utcnow()
    user = make_user(email=f"f-{tenant}@example.com", tenant=tenant)
    return make_build(status="failed", title="T", brief="b", failure_kind="agent_blocked",
                      failure_reason="The build agent got stuck.", started_at=now - timedelta(hours=1),
                      queued_at=now - timedelta(hours=1), finished_at=now, tenant=tenant, user=user)


async def test_retry_without_a_claude_login_is_409_before_the_transition(client, make_build, make_user,
                                                                        sign_in_tenant, use_store):
    use_store("db")
    b = _failed(make_build, make_user, "acme")
    editor = sign_in_tenant("editor", tenant="acme")
    r = await client.post(f"/api/builds/{b.id}/retry", json={"hint": "use plain HTML"},
                          headers=editor.h)
    assert r.status_code == 409 and r.json()["error"]["message"] == tenants.NO_LOGIN_MESSAGE
    row = _row(b.id)
    assert (row.status, row.retry_count, row.retry_pending, row.hints) == ("failed", 0, False, [])


async def test_retry_for_the_home_tenant_still_works(client, make_build, make_user, sign_in_tenant,
                                                     use_store):
    use_store("db")
    b = _failed(make_build, make_user, "smalltech")
    editor = sign_in_tenant("editor")
    r = await client.post(f"/api/builds/{b.id}/retry", json={"hint": "use plain HTML"},
                          headers=editor.h)
    assert r.status_code == 202, r.text
    assert _row(b.id).status == "queued"
