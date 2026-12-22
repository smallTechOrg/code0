"""R2-D — per-login pools end to end (spec/roadmap.md → R2-D required tests 1–12).

``CODE0_CREDENTIALS_STORE=db``; ``CLAUDE_CODE_OAUTH_TOKEN=owner-token-…``; tenants ``smalltech`` (owner),
``acme`` (fallback: no login of its own), ``beta`` and ``gamma`` (own saved logins)."""

from __future__ import annotations

import shlex
import sys
import threading
import uuid
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select, update

from code0.builds import queue, worker_ops
from code0.claude import credentials, limits, policy
from code0.config import reset_settings
from code0.db.engine import session_scope
from code0.db.models import Build, ClaudePoolStatus, utcnow
from code0.tenants import service as tenants
from code0.tenants.store import reset_store

OWNER_TOKEN = "owner-token-" + "Ow9" * 10
BETA_TOKEN = "beta-token-" + "Be2" * 10
SMALLTECH_TOKEN = "smalltech-token-" + "St1" * 10
FIX = Path(__file__).resolve().parents[2] / "fixtures"
PROBE = Path(__file__).resolve().parents[1] / "tenants" / "claude_env_probe.py"
PROD = {"CODE0_ENV": "production", "CODE0_SESSION_SECRET": "p" * 40,
        "CODE0_DEMOS_URL": "https://demos.example.test"}


@pytest.fixture(autouse=True)
def world(monkeypatch, app):
    monkeypatch.setenv("CODE0_CREDENTIALS_STORE", "db")
    monkeypatch.setenv("CODE0_CREDENTIALS_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", OWNER_TOKEN)
    reset_settings()
    reset_store()
    tenants.save_token("beta", BETA_TOKEN, None)
    tenants.save_token("gamma", "gamma-token-" + "Ga3" * 10, None)

    class Runner:
        def __init__(self):
            self.started: list[str] = []
            self.envs: dict[str, dict] = {}

        def start(self, build_id, env):
            self.started.append(build_id)
            self.envs[build_id] = dict(env)
            return f"local:{900000 + len(self.started)}"

        def is_alive(self, ref):
            return True

        def stop(self, ref):
            pass

    runner = Runner()
    app.state.dispatcher = queue.Dispatcher(runner)
    # tick.run_tick builds its own dispatcher when the lifespan did not run; never with the real LocalRunner
    from code0.builds import runner as runner_mod, tick

    monkeypatch.setattr(runner_mod, "get_runner", lambda: runner)
    tick.reset_state()
    yield SimpleNamespace(runner=runner, dispatcher=app.state.dispatcher)
    tick.reset_state()
    reset_store()


@pytest.fixture
def dispatcher(world):
    return world.dispatcher


@pytest.fixture
def production(monkeypatch):
    for k, v in PROD.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN")
    reset_settings()


@pytest.fixture
def person(make_user):
    from code0.auth.sessions import create_session

    def _p(role="editor", tenant="smalltech"):
        user = make_user(email=f"{role}-{uuid.uuid4().hex[:6]}@{tenant}.example", tenant=tenant)
        with session_scope() as s:
            cookie, row = create_session(s, user.id, role)
            return SimpleNamespace(user=user, tenant=tenant, h={"Cookie": f"code0_session={cookie}",
                                                                "X-CSRF-Token": row.csrf_token})

    return _p


@pytest.fixture
def probe(tmp_path, fake_claude, monkeypatch):
    import json

    path = tmp_path / "probe.jsonl"
    monkeypatch.setenv("CODE0_CLAUDE_BIN", f"{shlex.quote(sys.executable)} {shlex.quote(str(PROBE))}")
    monkeypatch.setenv("FAKE_CLAUDE_ENV_PROBE", str(path))
    reset_settings()

    class Probe:
        def calls(self):
            return [json.loads(x) for x in path.read_text().splitlines() if x.strip()] if path.exists() else []

    return Probe()


def sha(value: str) -> str:
    import hashlib

    return hashlib.sha256(value.encode()).hexdigest()


def load(build_id) -> Build:
    with session_scope() as s:
        b = s.get(Build, build_id)
        s.expunge(b)
        return b


def queued(make_build, tenant, ago_s=0, **fields):
    now = utcnow() - timedelta(seconds=ago_s)
    return make_build(status="queued", tenant=tenant, title="T", brief="B", queued_at=now, created_at=now,
                      **fields)


def set_status(build_id, status, **fields):
    with session_scope() as s:
        s.execute(update(Build).where(Build.id == build_id).values(status=status, **fields))


def pool_row(pool):
    with session_scope() as s:
        row = s.get(ClaudePoolStatus, pool)
        if row is not None:
            s.expunge(row)
        return row


async def claim(client, build_id, code, execution="local:4242"):
    return await client.post(f"/internal/builds/{build_id}/claim", json={"execution": execution},
                             headers={"Authorization": f"Bearer {code}"})


def slot(make_build, tenant, **fields):
    now = utcnow()
    b = make_build(status="running", tenant=tenant, title="T", brief="B", phase1_path="p", started_at=now,
                   queued_at=now, heartbeat_at=now, **fields)
    with session_scope() as s:
        code = worker_ops.issue_claim(s.get(Build, b.id))
    return b, code


# ---- 1. pools and FIFO ------------------------------------------------------------------------------


async def test_pools_start_independently_and_the_owner_pool_is_fifo(client, dispatcher, make_build, person):
    s1 = queued(make_build, "smalltech", 40)
    a1 = queued(make_build, "acme", 30)
    b1 = queued(make_build, "beta", 20)
    a2 = queued(make_build, "acme", 10)
    g1 = queued(make_build, "gamma", 5)
    assert sorted(dispatcher.dispatch()) == sorted([s1.id, b1.id, g1.id])
    assert [load(i).claude_pool for i in (s1.id, b1.id, g1.id)] == ["owner", "tenant:beta", "tenant:gamma"]
    assert load(a1.id).status == load(a2.id).status == "queued"
    acme = person("viewer", "acme")
    rows = {b["id"]: b["queue_position"] for b in (await client.get("/api/builds", headers=acme.h)).json()["builds"]}
    assert rows == {a1.id: 1, a2.id: 2}
    detail = (await client.get(f"/api/builds/{a2.id}", headers=acme.h)).json()
    assert detail["queue_position"] == 2
    set_status(s1.id, "succeeded", finished_at=utcnow())
    assert dispatcher.dispatch() == [a1.id] and load(a1.id).claude_pool == "owner"


# ---- 2. per-pool limit state ----------------------------------------------------------------------------


async def test_a_limited_owner_pool_stops_smalltech_and_acme_but_not_beta(client, dispatcher, make_build, person):
    resets = utcnow() + timedelta(hours=2)
    with session_scope() as s:
        limits.apply_pool_signal(s, "owner", limits.LimitSignal("limit", 1, resets), tz="UTC")
    s1, a1, b1 = (queued(make_build, t) for t in ("smalltech", "acme", "beta"))
    assert dispatcher.dispatch() == [b1.id]
    got = {}
    for tenant in ("acme", "smalltech", "beta"):
        r = await client.get("/api/claude/status", headers=person("viewer", tenant).h)
        got[tenant] = r.json()
    assert (got["acme"]["state"], got["acme"]["login"], got["acme"]["shared"]) == ("limited", "owner", True)
    assert (got["smalltech"]["state"], got["smalltech"]["shared"]) == ("limited", False)
    assert (got["beta"]["state"], got["beta"]["login"]) == ("ok", "tenant")
    with session_scope() as s:       # the watchdog resets it after resets_at
        s.execute(update(ClaudePoolStatus).where(ClaudePoolStatus.pool == "owner")
                  .values(resets_at=utcnow() - timedelta(seconds=1)))
    dispatcher.reset_expired_limits()
    assert pool_row("owner").state == "ok"
    assert dispatcher.dispatch() == [s1.id]


async def test_a_limited_beta_pool_leaves_the_owner_pool_alone(client, dispatcher, make_build, person):
    with session_scope() as s:
        limits.apply_pool_signal(s, "tenant:beta", limits.LimitSignal("limit", 1, utcnow() + timedelta(hours=2)))
    s1, a1, b1 = (queued(make_build, t) for t in ("smalltech", "acme", "beta"))
    assert dispatcher.dispatch() == [s1.id]
    for tenant in ("acme", "smalltech"):
        assert (await client.get("/api/claude/status", headers=person("viewer", tenant).h)).json()["state"] == "ok"
    assert (await client.get("/api/claude/status", headers=person("viewer", "beta").h)).json()["state"] == "limited"
    assert load(b1.id).status == "queued"


async def test_status_for_a_tenant_with_no_login_is_ok_none(client, production, person):
    r = await client.get("/api/claude/status", headers=person("viewer", "acme").h)
    assert r.json() == {"state": "ok", "resets_at": None, "message": "", "login": "none", "shared": False}


# ---- 3. the shared-pool clamp -----------------------------------------------------------------------------


async def test_shared_pool_reports_are_clamped_to_five_hours(client, make_build, caplog):
    import logging

    caplog.set_level(logging.INFO)
    far = utcnow() + timedelta(days=3)
    b, code = slot(make_build, "acme", claude_pool="owner")
    token = (await claim(client, b.id, code)).json()["token"]
    bearer = {"Authorization": f"Bearer {token}"}
    before = utcnow()
    r = await client.post(f"/internal/builds/{b.id}/claude-status", headers=bearer,
                          json={"state": "limited", "resets_at": far.isoformat(), "shape": 1})
    assert r.status_code == 200
    assert pool_row("owner").resets_at <= before + timedelta(hours=5, seconds=1)
    assert any(r.getMessage() == "limit_clamped_shared" for r in caplog.records)
    # a fallback team's own paused_until is clamped to 5 h too (it must not hold the shared slot for days)
    caplog.clear()
    r = await client.post(f"/internal/builds/{b.id}/transition", headers=bearer, json={
        "to": "paused", "resets_at": far.isoformat(), "paused_until": far.isoformat(), "shape": 1})
    assert r.json()["applied"] is True
    assert load(b.id).paused_until <= utcnow() + timedelta(hours=5, seconds=1)
    assert load(b.id).paused_until - before >= timedelta(hours=4, minutes=59)
    rec = [r for r in caplog.records if r.getMessage() == "paused_until_clamped_shared"]
    assert len(rec) == 1 and OWNER_TOKEN not in str(rec[0].__dict__) and token not in str(rec[0].__dict__)
    assert pool_row("owner").resets_at <= utcnow() + timedelta(hours=5, seconds=1)


async def test_a_parked_fallback_build_frees_the_shared_slot_after_five_hours(
        client, dispatcher, make_build, world):
    far = utcnow() + timedelta(days=3)
    a, code = slot(make_build, "acme", claude_pool="owner")
    token = (await claim(client, a.id, code)).json()["token"]
    bearer = {"Authorization": f"Bearer {token}"}
    r = await client.post(f"/internal/builds/{a.id}/transition", headers=bearer, json={
        "to": "paused", "resets_at": far.isoformat(), "paused_until": far.isoformat(), "shape": 1})
    assert r.json()["applied"] is True
    assert (await client.post(f"/internal/builds/{a.id}/transition", headers=bearer,
                              json={"to": "parked"})).json()["applied"] is True
    s1 = queued(make_build, "smalltech")
    assert dispatcher.dispatch_next() == [] and load(s1.id).status == "queued"
    # the test clock: five hours (and a minute) later
    jump = timedelta(hours=5, minutes=1)
    with session_scope() as s:
        s.execute(update(Build).where(Build.id == a.id).values(paused_until=Build.paused_until - jump,
                                                               parked_at=utcnow() - jump))
        s.execute(update(ClaudePoolStatus).where(ClaudePoolStatus.pool == "owner")
                  .values(resets_at=ClaudePoolStatus.resets_at - jump))
    assert dispatcher.dispatch_next() == [a.id]                 # the parked build is re-dispatched
    assert load(a.id).status == "running" and load(s1.id).status == "queued"
    set_status(a.id, "succeeded", finished_at=utcnow())         # it is done (or parks again): the slot frees
    assert dispatcher.dispatch_next() == [s1.id] and load(s1.id).status == "running"


async def test_a_near_limit_report_without_a_time_keeps_resets_at_none(client, make_build):
    b, code = slot(make_build, "acme", claude_pool="owner")
    token = (await claim(client, b.id, code)).json()["token"]
    r = await client.post(f"/internal/builds/{b.id}/claude-status",
                          headers={"Authorization": f"Bearer {token}"},
                          json={"state": "near_limit", "resets_at": None, "shape": 1})
    assert r.status_code == 200
    row = pool_row("owner")
    assert row.state == "near_limit" and row.resets_at is None


async def test_a_pre_r2_holder_gets_its_pool_written_at_claim(client, make_build):
    b, code = slot(make_build, "acme")
    assert load(b.id).claude_pool is None
    token = (await claim(client, b.id, code)).json()["token"]
    assert load(b.id).claude_pool == "owner"
    r = await client.post(f"/internal/builds/{b.id}/claude-status",
                          headers={"Authorization": f"Bearer {token}"},
                          json={"state": "limited", "resets_at": None, "shape": 1})
    assert r.status_code == 200
    assert pool_row("owner").state == "limited" and pool_row("tenant:acme") is None


async def test_the_owner_tenant_and_own_login_pools_are_not_clamped(client, make_build):
    far = utcnow() + timedelta(days=3)
    for tenant, pool in (("smalltech", "owner"), ("beta", "tenant:beta")):
        b, code = slot(make_build, tenant, claude_pool=pool)
        token = (await claim(client, b.id, code)).json()["token"]
        r = await client.post(f"/internal/builds/{b.id}/claude-status",
                              headers={"Authorization": f"Bearer {token}"},
                              json={"state": "limited", "resets_at": far.isoformat(), "shape": 1})
        assert r.status_code == 200
        assert pool_row(pool).resets_at - utcnow() >= timedelta(days=2, hours=23), pool
    assert pool_row("tenant:smalltech") is None


async def test_a_limited_report_without_a_time_on_the_shared_pool_is_five_hours(client, make_build):
    b, code = slot(make_build, "acme", claude_pool="owner")
    token = (await claim(client, b.id, code)).json()["token"]
    await client.post(f"/internal/builds/{b.id}/claude-status", headers={"Authorization": f"Bearer {token}"},
                      json={"state": "limited", "resets_at": None, "shape": 1})
    row = pool_row("owner")
    assert timedelta(hours=4, minutes=59) <= row.resets_at - utcnow() <= timedelta(hours=5, seconds=1)


# ---- 4. the claim env -------------------------------------------------------------------------------------


async def test_claim_env_carries_the_pools_token(client, make_build):
    for tenant, pool, expect in (("acme", "owner", OWNER_TOKEN), ("beta", "tenant:beta", BETA_TOKEN)):
        b, code = slot(make_build, tenant, claude_pool=pool)
        r = await claim(client, b.id, code)
        assert r.status_code == 200 and r.json()["claude_env"] == {"CLAUDE_CODE_OAUTH_TOKEN": expect}
    tenants.save_token("smalltech", SMALLTECH_TOKEN, None)          # the owner login changes for everyone
    for tenant in ("smalltech", "acme"):
        b, code = slot(make_build, tenant, claude_pool="owner")
        assert (await claim(client, b.id, code)).json()["claude_env"] == {
            "CLAUDE_CODE_OAUTH_TOKEN": SMALLTECH_TOKEN}


async def test_a_login_removed_between_dispatch_and_claim_fails_the_build_auth(client, make_build, fake_claude):
    b, code = slot(make_build, "beta", claude_pool="tenant:beta")
    tenants.delete_token("beta", None)
    r = await claim(client, b.id, code)
    assert r.status_code == 403
    row = load(b.id)
    assert (row.status, row.failure_kind) == ("failed", "auth")
    assert row.failure_reason == ("This team's saved Claude login is missing — a code0 admin can save it "
                                  "again in Settings; then retry the build.")
    assert fake_claude.calls() == []


# ---- 5. a build keeps its pool ------------------------------------------------------------------------------


async def test_a_parked_build_keeps_its_pool_while_new_work_follows_the_new_login(
        client, dispatcher, make_build, world):
    parked, _ = slot(make_build, "acme", claude_pool="owner")
    set_status(parked.id, "paused", parked_at=utcnow(), paused_until=utcnow() - timedelta(seconds=1),
               runner_ref=None)
    tenants.save_token("acme", "acme-own-" + "Ac4" * 10, None)      # acme now has its own login
    fresh = queued(make_build, "acme")
    started = dispatcher.dispatch()
    assert sorted(started) == sorted([parked.id, fresh.id])
    assert load(parked.id).claude_pool == "owner" and load(fresh.id).claude_pool == "tenant:acme"
    r = await claim(client, parked.id, world.runner.envs[parked.id]["CODE0_BUILD_CLAIM"],
                    load(parked.id).runner_ref)
    assert r.status_code == 200, r.text
    assert r.json()["claude_env"] == {"CLAUDE_CODE_OAUTH_TOKEN": OWNER_TOKEN}
    r = await claim(client, fresh.id, world.runner.envs[fresh.id]["CODE0_BUILD_CLAIM"],
                    load(fresh.id).runner_ref)
    assert r.json()["claude_env"] == {"CLAUDE_CODE_OAUTH_TOKEN": "acme-own-" + "Ac4" * 10}


# ---- 6/7. pre-R2 holder, claude_pool lifecycle (also in unit/builds/test_queue_pools.py) ---------------------


async def test_a_pre_r2_holder_keeps_acme_queued(dispatcher, make_build):
    holder, _ = slot(make_build, "smalltech")
    assert holder and load(holder.id).claude_pool is None
    a1 = queued(make_build, "acme")
    assert dispatcher.dispatch() == [] and load(a1.id).status == "queued"


async def test_hint_and_retry_clear_the_pool_and_the_next_dispatch_sets_it(client, dispatcher, make_build, person):
    now = utcnow()
    b = make_build(status="failed", tenant="acme", title="T", brief="b", failure_kind="agent_blocked",
                   failure_reason="stuck", started_at=now - timedelta(hours=1), finished_at=now,
                   queued_at=now - timedelta(hours=1), claude_pool="owner")
    editor = person("editor", "acme")
    r = await client.post(f"/api/builds/{b.id}/retry", json={"hint": "use plain HTML"}, headers=editor.h)
    assert r.status_code == 202 and load(b.id).claude_pool is None
    assert dispatcher.dispatch() == [b.id] and load(b.id).claude_pool == "owner"


# ---- 8. intake on the policy ----------------------------------------------------------------------------------


async def test_an_acme_intake_round_runs_with_the_owner_env(client, person, probe, fake_claude):
    from code0.intake import service as intake

    editor = person("editor", "acme")
    bid = (await client.post("/api/builds", json={"idea": "a shared grocery list for a flat"},
                             headers=editor.h)).json()["id"]
    fake_claude.use(FIX / "intake" / "e2e")
    assert intake.run_round(bid) == "questions"
    assert probe.calls()[0]["token_sha256"] == sha(OWNER_TOKEN)


async def test_intake_on_a_limited_owner_pool_shows_the_limit_and_makes_no_call(client, person, fake_claude):
    from code0.intake import service as intake

    editor = person("editor", "acme")
    bid = (await client.post("/api/builds", json={"idea": "a shared grocery list for a flat"},
                             headers=editor.h)).json()["id"]
    with session_scope() as s:
        limits.apply_pool_signal(s, "owner", limits.LimitSignal("limit", 1, utcnow() + timedelta(hours=2)))
    assert intake.run_round(bid) == "limited"
    assert fake_claude.calls() == []


async def test_a_limit_hit_inside_acmes_round_marks_the_owner_pool(client, person, fake_claude, tmp_path):
    from code0.intake import service as intake

    editor = person("editor", "acme")
    bid = (await client.post("/api/builds", json={"idea": "a shared grocery list for a flat"},
                             headers=editor.h)).json()["id"]
    import shutil

    sdir = tmp_path / "scenario"
    sdir.mkdir()
    shutil.copy(FIX / "intake" / "limit_reply.json", sdir / "call_1.json")
    fake_claude.use(sdir)
    assert intake.run_round(bid) == "limited"
    assert pool_row("owner").state == "limited" and pool_row("tenant:acme") is None


# ---- 9. fallback allowed, policy refusals honoured ------------------------------------------------------------------


class Quota:
    name = "quota"

    def decide(self, tenant, kind, *, session=None):
        shared = tenant != "smalltech" and tenant not in ("beta", "gamma")
        if shared:
            return policy.LoginDecision(tenant, "owner", "owner", True, False, "Quota used")
        return policy.LoginDecision(tenant, "owner", "owner", False, True)

    def pools(self, session, tenants):
        return {t: "owner" for t in tenants}


def _terminal(make_build, tenant="acme"):
    now = utcnow()
    return make_build(status="failed", tenant=tenant, title="T", brief="b", failure_kind="agent_blocked",
                      failure_reason="stuck", started_at=now - timedelta(hours=1), finished_at=now,
                      queued_at=now - timedelta(hours=1))


async def test_the_fallback_team_may_build_iterate_and_retry(client, make_build, person, monkeypatch):
    editor = person("editor", "acme")
    assert (await client.post("/api/builds", json={"idea": "a shared grocery list for a flat"},
                              headers=editor.h)).status_code == 201
    failed = _terminal(make_build)
    r = await client.post(f"/api/builds/{failed.id}/retry", json={"hint": "use plain HTML"}, headers=editor.h)
    assert r.status_code == 202, r.text
    done = make_build(status="succeeded", tenant="acme", title="T", brief="b", finished_at=utcnow(),
                      bundle_kind="repo")
    from code0.storage import get_storage

    monkeypatch.setattr("code0.builds.code.code_key", lambda session, parent, storage: "k")
    monkeypatch.setattr("code0.builds.iterate.copy_bundle", lambda storage, src, dest: True)
    r = await client.post(f"/api/builds/{done.id}/iterate", json={"request": "make the header blue please"},
                          headers=editor.h)
    assert r.status_code == 201, r.text
    assert get_storage() is not None


async def test_a_refusing_policy_is_a_409_before_any_row(client, make_build, person):
    editor = person("editor", "acme")
    failed, done = _terminal(make_build), make_build(status="succeeded", tenant="acme", title="T",
                                                      brief="b", finished_at=utcnow())
    policy.set_policy(Quota())
    with session_scope() as s:
        before = len(s.execute(select(Build.id)).all())
    for method, url, body in (("POST", "/api/builds", {"idea": "a shared grocery list for a flat"}),
                              ("POST", f"/api/builds/{done.id}/iterate", {"request": "make the header blue"}),
                              ("POST", f"/api/builds/{failed.id}/retry", {"hint": "use plain HTML"})):
        r = await client.request(method, url, json=body, headers=editor.h)
        assert r.status_code == 409, (url, r.text)
        err = r.json()["error"]
        assert err["message"] == "Quota used" and err["detail"] == {"reason": "claude_login_refused"}
    with session_scope() as s:
        assert len(s.execute(select(Build.id)).all()) == before
    assert load(failed.id).status == "failed"


# ---- 10. no owner login -----------------------------------------------------------------------------------------


async def test_without_an_owner_login_only_own_login_teams_can_build(client, production, person):
    for tenant in ("smalltech", "acme"):
        r = await client.post("/api/builds", json={"idea": "a shared grocery list for a flat"},
                              headers=person("editor", tenant).h)
        assert r.status_code == 409 and r.json()["error"]["detail"] == {"reason": "no_claude_login"}, tenant
    r = await client.post("/api/builds", json={"idea": "a shared grocery list for a flat"},
                          headers=person("editor", "beta").h)
    assert r.status_code == 201


# ---- 11. Test login -----------------------------------------------------------------------------------------------


async def test_test_login_per_tenant(client, person, probe, fake_claude):
    fake_claude.use(FIX / "intake" / "e2e")
    r = await client.post("/api/tenant/claude/check", headers=person("admin", "acme").h)
    assert r.status_code == 409 and r.json()["error"]["message"] == policy.CHECK_SHARED
    assert probe.calls() == []
    r = await client.post("/api/tenant/claude/check", headers=person("admin", "beta").h)
    assert r.status_code == 200, r.text
    [call] = probe.calls()
    assert call["token_sha256"] == sha(BETA_TOKEN)
    r = await client.post("/api/tenant/claude/check", headers=person("admin", "smalltech").h)
    assert r.status_code == 200, r.text
    assert probe.calls()[-1]["token_sha256"] == sha(OWNER_TOKEN)


# ---- 12. concurrency ---------------------------------------------------------------------------------------------------


def test_two_dispatch_pool_calls_start_exactly_one(make_build, world):
    a, b = queued(make_build, "smalltech", 20), queued(make_build, "acme", 10)
    barrier, results = threading.Barrier(2), []

    def go():
        barrier.wait()
        results.append(queue.Dispatcher(world.runner).dispatch_pool("owner"))

    threads = [threading.Thread(target=go) for _ in range(2)]
    [t.start() for t in threads]
    [t.join(timeout=30) for t in threads]
    assert [r for r in results if r] == [a.id]
    assert load(a.id).status == "running" and load(b.id).status == "queued"


async def test_finished_and_tick_dispatch_across_pools(client, make_build, world):
    from code0.builds import tick

    s1, b1 = queued(make_build, "smalltech", 20), queued(make_build, "beta", 10)
    res = tick.run_tick(budget_s=10, wait_intake=False)
    assert res.dispatched == 2 and load(s1.id).status == load(b1.id).status == "running"
    a1 = queued(make_build, "acme")
    running, code = slot(make_build, "gamma", claude_pool="tenant:gamma")
    token = (await claim(client, running.id, code)).json()["token"]
    assert token and load(a1.id).status == "queued"       # smalltech still holds the owner pool

    # /finished: the finishing smalltech build's pool gets its next build (acme) and the idle beta pool
    # (its first build is done) starts its own queued build too
    set_status(b1.id, "succeeded", finished_at=utcnow())
    b2 = queued(make_build, "beta")
    with session_scope() as s:
        s1_code = worker_ops.issue_claim(s.get(Build, s1.id))
    s1_token = (await claim(client, s1.id, s1_code, load(s1.id).runner_ref)).json()["token"]
    bearer = {"Authorization": f"Bearer {s1_token}"}
    r = await client.post(f"/internal/builds/{s1.id}/transition", headers=bearer, json={"to": "succeeded"})
    assert r.json()["applied"] is True
    assert load(a1.id).status == "queued"
    r = await client.post(f"/internal/builds/{s1.id}/finished", headers=bearer)
    assert r.status_code == 200 and r.json() == {"started": 2}
    assert load(a1.id).status == "running" and load(a1.id).claude_pool == "owner"
    assert load(b2.id).status == "running" and load(b2.id).claude_pool == "tenant:beta"


# ---- R2-C audit lows: the lock order ---------------------------------------------------------------------------------


def _row_is_locked(build_id: str) -> bool:
    from sqlalchemy import text
    from sqlalchemy.exc import OperationalError

    with session_scope() as s:
        try:
            s.execute(text("SET LOCAL lock_timeout = '300ms'"))
            s.execute(select(Build.id).where(Build.id == build_id).with_for_update(nowait=True))
        except OperationalError:
            return True
    return False


async def test_retry_and_iterate_check_the_login_before_taking_the_row_lock(client, make_build, person,
                                                                            monkeypatch):
    editor = person("editor", "acme")
    failed = _terminal(make_build)
    done = make_build(status="succeeded", tenant="acme", title="T", brief="b", finished_at=utcnow())
    seen: list[bool] = []
    real = policy.require_login

    def spy(tenant, kind):
        seen.append(_row_is_locked(failed.id) or _row_is_locked(done.id))
        return real(tenant, kind)

    monkeypatch.setattr("code0.builds.retry.require_login", spy)
    monkeypatch.setattr("code0.builds.iterate.require_login", spy)
    await client.post(f"/api/builds/{failed.id}/retry", json={"hint": "use plain HTML"}, headers=editor.h)
    await client.post(f"/api/builds/{done.id}/iterate", json={"request": "make the header blue"},
                      headers=editor.h)
    assert seen == [False, False]


def test_load_build_for_update_never_locks_another_tenants_row(make_build):
    from code0.auth import scope
    from code0.errors import AppError

    other = make_build(status="queued", tenant="smalltech")
    with session_scope() as s:
        with pytest.raises(AppError) as e:
            scope.load_build(s, "acme", other.id, for_update=True)
        assert e.value.code == "not_found"
        assert scope.tenant_build_or_none(s, "acme", other.id, for_update=True) is None
        assert not _row_is_locked(other.id)          # a second connection can lock it at once
        assert scope.load_build(s, "smalltech", other.id, for_update=True).id == other.id
    assert not _row_is_locked(other.id)
