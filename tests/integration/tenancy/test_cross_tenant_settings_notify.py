"""R2-C — notify toggle, the status endpoints, the Claude-login settings and the notification outbox
across tenants, plus the static pages (no build data in the HTML)."""

from __future__ import annotations

import hashlib
import shlex
import sys
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from code0 import events
from code0.claude import limits
from code0.db.engine import session_scope
from code0.db.models import Build, NotificationRow, TenantSettings, utcnow
from code0.tenants import store as store_mod

from .conftest import A_TENANT, B_LOGIN, B_TENANT, UNKNOWN_ID, assert_unknown_404

A_LOGIN = "sk-ant-oat01-SMALLTECH-OWN-" + "Rk4" * 10
PROBE = Path(__file__).resolve().parents[1] / "tenants" / "claude_env_probe.py"


def sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


class SpyStore:
    """Delegates to the real store and records which tenant each call named."""

    def __init__(self, inner):
        self.inner = inner
        self.name = inner.name
        self.puts, self.deletes, self.gets = [], [], []

    def get(self, tenant):
        self.gets.append(tenant)
        return self.inner.get(tenant)

    def put(self, tenant, token):
        self.puts.append(tenant)
        return self.inner.put(tenant, token)

    def delete(self, tenant):
        self.deletes.append(tenant)
        return self.inner.delete(tenant)

    def invalidate(self, tenant=None):
        return self.inner.invalidate(tenant)


@pytest.fixture
def spy():
    s = SpyStore(store_mod.get_store())
    store_mod.set_store(s)
    return s


def _row(tenant):
    with session_scope() as s:
        r = s.get(TenantSettings, tenant)
        if r is not None:
            s.expunge(r)
        return r


# ---- notify toggle -------------------------------------------------------------------------------------


async def test_notify_toggle_cross_tenant(client, world, snap):
    A, B = world.A, world.B
    unknown = await client.post(f"/api/builds/{UNKNOWN_ID}/notify", json={"enabled": True},
                                headers=B.admin.h)
    for build in (A.running, A.succeeded):
        before = snap(build.id)
        for who in (B.editor, B.admin):                       # even a B admin
            r = await client.post(f"/api/builds/{build.id}/notify", json={"enabled": True},
                                  headers=who.h)
            assert_unknown_404(r, unknown)
        assert snap(build.id) == before
    own = await client.post(f"/api/builds/{B.running.id}/notify", json={"enabled": True},
                            headers=B.editor.h)
    assert own.status_code == 200 and own.json() == {"notify": True}


# ---- claude status (usage-limit state) -----------------------------------------------------------------


async def test_claude_status_is_the_session_tenants_only(client, world):
    from code0.tenants import service

    service.save_token("beta", "sk-ant-oat01-BETA-" + "Lm5" * 10, None)    # a third tenant with a login
    limit = limits.LimitSignal(kind="limit", shape=1, resets_at=utcnow() + timedelta(hours=3))
    with session_scope() as s:      # R2-D: the pool API — beta's own login pool and the shared owner pool
        for pool in ("tenant:beta", "owner"):
            limits.apply_pool_signal(s, pool, limit)
    b = await client.get("/api/claude/status", headers=world.B.viewer.h)   # B has its own login (tenant:acme)
    assert b.status_code == 200 and b.json() == {"state": "ok", "resets_at": None, "message": "",
                                                 "login": "tenant", "shared": False}
    a = await client.get("/api/claude/status", headers=world.A.viewer.h)
    assert a.json()["state"] == "limited"
    with session_scope() as s:
        limits.apply_pool_signal(s, "tenant:acme", limits.LimitSignal(kind="near_limit", shape=1))
    assert (await client.get("/api/claude/status", headers=world.B.viewer.h)).json()["state"] == "near_limit"
    assert (await client.get("/api/claude/status", headers=world.A.viewer.h)).json()["state"] == "limited"


# ---- /api/tenant/claude --------------------------------------------------------------------------------


async def test_tenant_claude_status_is_the_session_tenants_own(client, world):
    before = (await client.get("/api/tenant/claude", headers=world.B.admin.h)).json()
    assert before["source"] == "tenant" and before["updated_by"] == {"name": world.B.admin.name}
    saved = await client.put("/api/tenant/claude", json={"token": A_LOGIN}, headers=world.A.admin.h)
    assert saved.status_code == 200
    after = (await client.get("/api/tenant/claude", headers=world.B.admin.h)).json()
    assert after == before                                    # A's save never reaches B's status
    assert A_LOGIN not in str(after) and B_LOGIN not in saved.text
    # a query parameter naming another tenant is ignored: there is no tenant parameter
    other = await client.get("/api/tenant/claude?tenant=smalltech", headers=world.B.admin.h)
    assert other.json() == before
    for who in (world.B.editor, world.B.viewer):              # admin-only, as before
        assert (await client.get("/api/tenant/claude", headers=who.h)).status_code == 403


async def test_tenant_claude_put_touches_only_its_own_tenant(client, world, spy):
    r = await client.put("/api/tenant/claude", headers=world.B.admin.h,
                         json={"token": B_LOGIN + "2", "tenant": "smalltech"})   # a tenant field is ignored
    assert r.status_code == 200
    assert spy.puts == ["acme"]
    assert _row(A_TENANT) is None                             # no smalltech settings row appeared
    assert _row(B_TENANT).claude_token_updated_by == world.B.admin.user_id
    assert spy.inner.get("smalltech") is None and spy.inner.get("acme") == B_LOGIN + "2"


async def test_tenant_claude_delete_leaves_the_other_login(client, world, spy):
    assert (await client.put("/api/tenant/claude", json={"token": A_LOGIN},
                             headers=world.A.admin.h)).status_code == 200
    spy.puts.clear()
    r = await client.delete("/api/tenant/claude?tenant=smalltech", headers=world.B.admin.h)
    assert r.status_code == 200
    assert spy.deletes == ["acme"] and spy.puts == []
    assert spy.inner.get("smalltech") == A_LOGIN              # A's token is still readable
    assert spy.inner.get("acme") is None
    assert _row(A_TENANT).claude_token_set is True and _row(B_TENANT).claude_token_set is False


async def test_tenant_claude_check_runs_on_its_own_login(client, world, tmp_path, monkeypatch, fake_claude):
    from code0.config import reset_settings

    record = tmp_path / "probe.jsonl"
    monkeypatch.setenv("CODE0_CLAUDE_BIN", f"{shlex.quote(sys.executable)} {shlex.quote(str(PROBE))}")
    monkeypatch.setenv("FAKE_CLAUDE_ENV_PROBE", str(record))
    reset_settings()
    assert (await client.put("/api/tenant/claude", json={"token": A_LOGIN},
                             headers=world.A.admin.h)).status_code == 200
    r = await client.post("/api/tenant/claude/check", headers=world.B.admin.h)
    assert r.status_code == 200, r.text
    import json

    lines = [json.loads(x) for x in record.read_text().splitlines() if x.strip()]
    assert [x["token_sha256"] for x in lines] == [sha(B_LOGIN)]       # B's login, never A's
    assert _row(A_TENANT).check_ok is None                    # A's check state untouched
    assert _row(B_TENANT).check_ok is True


# ---- notifications -------------------------------------------------------------------------------------


async def test_notification_rows_are_addressed_inside_the_builds_tenant(client, world):
    from code0.notify import outbox

    A, B = world.A, world.B
    for build in (A.running, B.running):
        with session_scope() as s:
            row = s.get(Build, build.id)
            row.notify, row.notify_cursor = True, 0
            events.append(s, build.id, "needs_you", "Needs you", {"card_id": "c"})
        assert outbox.enqueue_build(build.id) == 1
    with session_scope() as s:
        rows = {r.build_id: r for r in s.execute(select(NotificationRow)).scalars()}
    assert (rows[A.running.id].tenant, rows[A.running.id].recipient_sub) == ("smalltech", A.editor.sub)
    assert (rows[B.running.id].tenant, rows[B.running.id].recipient_sub) == ("acme", B.editor.sub)
    assert A.editor.sub != B.editor.sub and len(rows) == 2


# ---- pages ---------------------------------------------------------------------------------------------


async def test_pages_are_static_shells_with_no_build_data(client, world):
    A, B = world.A, world.B
    r = await client.get(f"/b/{A.succeeded.id}", headers=B.editor.h)
    assert r.status_code == 200
    for secret in (A.succeeded.title, "Smalltech", A.succeeded.brief or "", A.succeeded.result_summary or "x"):
        assert secret not in r.text, secret
    own = await client.get(f"/b/{B.succeeded.id}", headers=B.editor.h)
    assert own.status_code == 200 and B.succeeded.title not in own.text   # the shell holds no data either
    assert (await client.get("/settings", headers=B.admin.h)).status_code == 200
