"""4C, rewritten for R2-D — per-tenant Claude logins reach the CLI: ``POST /api/builds`` is refused (409) only
when there is no owner login at all (a team without its own login builds on the owner login), intake calls
and the worker's claim carry the pool's token as ``CLAUDE_CODE_OAUTH_TOKEN``, local dev (no token anywhere)
keeps the logged-in CLI, and the sentinel token never shows up in logs, responses or the database in
plaintext."""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import func, select, text

from code0.builds import queue, worker_ops
from code0.db.engine import session_scope
from code0.db.models import Build, utcnow
from code0.intake import service as intake
from code0.tenants import service

SENTINEL = "sk-ant-oat01-SENTINEL" + "Zq7" * 12
OWNER = "sk-ant-oat01-OWNER" + "Ow9" * 12
FIX = Path(__file__).resolve().parents[2] / "fixtures"


def sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def build_count() -> int:
    with session_scope() as s:
        return s.execute(select(func.count()).select_from(Build)).scalar_one()


async def create(client, u, idea="a shared grocery list for a flat"):
    return await client.post("/api/builds", json={"idea": idea}, headers=u.h)


def slot_build(make_build, make_user, tenant: str):
    """A build of ``tenant`` holding its slot, with a fresh claim code."""
    now = utcnow()
    user = make_user(email=f"owner@{tenant}.example", tenant=tenant)
    b = make_build(status="running", title="T", brief="B", phase1_path="p", started_at=now,
                   queued_at=now, heartbeat_at=now, tenant=tenant, user=user)
    with session_scope() as s:
        code = worker_ops.issue_claim(s.get(Build, b.id))
    return b, code


async def claim(client, build_id, code):
    r = await client.post(f"/internal/builds/{build_id}/claim", json={"execution": "local:4242"},
                          headers={"Authorization": f"Bearer {code}"})
    assert r.status_code == 200, r.text
    return r.json()


@pytest.fixture
def _quiet_dispatch(app):
    class Runner:
        def start(self, build_id, env):
            return "local:999999"

        def is_alive(self, ref):
            return False

        def stop(self, ref):
            pass

    app.state.dispatcher = queue.Dispatcher(Runner())


# ---- POST /api/builds gate ------------------------------------------------------------------------------


async def test_no_owner_login_gets_409_and_nothing_is_created(client, sign_in_tenant, use_store,
                                                              fake_claude):
    use_store("db", CODE0_CREDENTIALS_KEY=Fernet.generate_key().decode(), CODE0_ENV="production",
              CODE0_SESSION_SECRET="p" * 40,
              CODE0_DEMOS_URL="https://demos.example.test")
    e = sign_in_tenant("editor", tenant="acme")
    r = await create(client, e)
    assert r.status_code == 409
    err = r.json()["error"]
    assert err["code"] == "conflict"
    assert err["message"] == "No Claude login for this team yet — a code0 admin can add one in Settings."
    assert err["detail"] == {"reason": "no_claude_login"}
    assert build_count() == 0 and fake_claude.calls() == []


async def test_other_tenant_without_its_own_login_builds_on_the_owner_login(client, sign_in_tenant,
                                                                           use_store, probe, fake_claude):
    use_store("db", CLAUDE_CODE_OAUTH_TOKEN=OWNER)
    e = sign_in_tenant("editor", tenant="acme")
    r = await create(client, e)
    assert r.status_code == 201, r.text         # R2-D: was a 409 before the owner fallback
    fake_claude.use(FIX / "intake" / "e2e")
    assert intake.run_round(r.json()["id"]) == "questions"
    assert probe.calls()[0]["token_sha256"] == sha(OWNER)


async def test_other_tenant_with_its_login_builds_with_its_token(client, sign_in_tenant, db_store,
                                                                 probe, fake_claude):
    admin = sign_in_tenant("admin", tenant="acme")
    editor = sign_in_tenant("editor", tenant="acme")
    assert (await client.put("/api/tenant/claude", json={"token": SENTINEL},
                             headers=admin.h)).status_code == 200
    r = await create(client, editor)
    assert r.status_code == 201, r.text
    bid = r.json()["id"]
    fake_claude.use(FIX / "intake" / "e2e")
    assert intake.run_round(bid) == "questions"
    [p] = probe.calls()
    assert p["token_sha256"] == sha(SENTINEL) and all(SENTINEL not in a for a in p["argv"])


async def test_home_tenant_without_its_own_token_uses_the_owner_token(client, sign_in_tenant, use_store,
                                                                      probe, fake_claude):
    use_store("db", CLAUDE_CODE_OAUTH_TOKEN=OWNER)
    e = sign_in_tenant("editor")
    r = await create(client, e)
    assert r.status_code == 201
    fake_claude.use(FIX / "intake" / "e2e")
    assert intake.run_round(r.json()["id"]) == "questions"
    assert probe.calls()[0]["token_sha256"] == sha(OWNER)


async def test_local_dev_no_token_anywhere_keeps_the_logged_in_cli(client, sign_in_tenant, db_store,
                                                                   probe, fake_claude, settings):
    """``CODE0_CREDENTIALS_STORE=db`` locally, no CLAUDE_CODE_OAUTH_TOKEN, no tenant token: the home
    tenant still builds, and the CLI gets no token (it uses the developer's own login)."""
    from code0.config import get_settings

    assert get_settings().claude_code_oauth_token is None
    e = sign_in_tenant("editor")
    r = await create(client, e)
    assert r.status_code == 201
    fake_claude.use(FIX / "intake" / "e2e")
    assert intake.run_round(r.json()["id"]) == "questions"
    [p] = probe.calls()
    assert p["token_sha256"] is None


async def test_default_env_store_is_unchanged(client, sign_in_tenant, fake_claude):
    """``CODE0_CREDENTIALS_STORE`` unset (``env``): every tenant runs on the owner login, as in
    Phases 1–3 — no 409."""
    e = sign_in_tenant("editor", tenant="acme")
    assert (await create(client, e)).status_code == 201


async def test_login_removed_after_creation_moves_the_round_to_the_owner_login(
        client, sign_in_tenant, use_store, fake_claude, probe):
    use_store("db", CLAUDE_CODE_OAUTH_TOKEN=OWNER)
    admin = sign_in_tenant("admin", tenant="acme")
    editor = sign_in_tenant("editor", tenant="acme")
    await client.put("/api/tenant/claude", json={"token": SENTINEL}, headers=admin.h)
    bid = (await create(client, editor)).json()["id"]
    await client.delete("/api/tenant/claude", headers=admin.h)
    fake_claude.use(FIX / "intake" / "e2e")
    assert intake.run_round(bid) == "questions"     # new work falls back to the shared owner pool
    assert probe.calls()[0]["token_sha256"] == sha(OWNER)


async def test_intake_with_no_owner_login_left_is_an_error_card_without_a_cli_call(
        client, sign_in_tenant, use_store, fake_claude):
    use_store("db", CODE0_CREDENTIALS_KEY=Fernet.generate_key().decode(), CODE0_ENV="production",
              CODE0_SESSION_SECRET="p" * 40,
              CODE0_DEMOS_URL="https://demos.example.test")
    admin = sign_in_tenant("admin", tenant="acme")
    editor = sign_in_tenant("editor", tenant="acme")
    await client.put("/api/tenant/claude", json={"token": SENTINEL}, headers=admin.h)
    bid = (await create(client, editor)).json()["id"]
    await client.delete("/api/tenant/claude", headers=admin.h)
    assert intake.run_round(bid) == "error"
    assert fake_claude.calls() == []
    with session_scope() as s:
        [card] = intake.intake_cards(s, bid)
        assert service.NO_LOGIN_MESSAGE in card.error


# ---- the worker's claim ------------------------------------------------------------------------------


@pytest.mark.usefixtures("_quiet_dispatch")
async def test_claim_carries_the_tenant_token(client, make_build, make_user, db_store):
    service.save_token("acme", SENTINEL, None)          # the flag + the store: acme has its own pool
    b, code = slot_build(make_build, make_user, "acme")
    body = await claim(client, b.id, code)
    assert body["claude_env"] == {"CLAUDE_CODE_OAUTH_TOKEN": SENTINEL}


@pytest.mark.usefixtures("_quiet_dispatch")
async def test_claim_home_tenant_falls_back_to_owner_then_own_token_wins(client, make_build, make_user,
                                                                         use_store):
    use_store("db", CLAUDE_CODE_OAUTH_TOKEN=OWNER)
    b, code = slot_build(make_build, make_user, "smalltech")
    assert (await claim(client, b.id, code))["claude_env"] == {"CLAUDE_CODE_OAUTH_TOKEN": OWNER}
    service.save_token("smalltech", SENTINEL, None)
    b2, code2 = slot_build(make_build, make_user, "smalltech")
    assert (await claim(client, b2.id, code2))["claude_env"] == {"CLAUDE_CODE_OAUTH_TOKEN": SENTINEL}


@pytest.mark.usefixtures("_quiet_dispatch")
async def test_claim_after_saving_via_api_uses_the_new_token(client, make_build, make_user,
                                                             sign_in_tenant, sm_store, fake_sm):
    """The admin API invalidates the cached value — the very next claim sees the saved token."""
    fake_sm.create_secret("test-project", "code0-claude-token-acme")
    admin = sign_in_tenant("admin", tenant="acme")
    await client.put("/api/tenant/claude", json={"token": "older-" + "o" * 30}, headers=admin.h)
    b, code = slot_build(make_build, make_user, "acme")
    assert (await claim(client, b.id, code))["claude_env"]["CLAUDE_CODE_OAUTH_TOKEN"] == "older-" + "o" * 30
    await client.put("/api/tenant/claude", json={"token": SENTINEL}, headers=admin.h)
    b2, code2 = slot_build(make_build, make_user, "acme")
    assert (await claim(client, b2.id, code2))["claude_env"] == {"CLAUDE_CODE_OAUTH_TOKEN": SENTINEL}


# ---- the token never leaks -----------------------------------------------------------------------------


@pytest.mark.usefixtures("_quiet_dispatch")
async def test_sentinel_token_never_in_logs_responses_or_db_plaintext(
        client, sign_in_tenant, db_store, probe, fake_claude, make_build, make_user, caplog, capfd):
    caplog.set_level(logging.DEBUG)
    admin = sign_in_tenant("admin", tenant="acme")
    editor = sign_in_tenant("editor", tenant="acme")
    viewer = sign_in_tenant("viewer", tenant="acme")
    responses = [
        await client.put("/api/tenant/claude", json={"token": SENTINEL}, headers=admin.h),
        await client.get("/api/tenant/claude", headers=admin.h),
        await client.post("/api/tenant/claude/check", headers=admin.h),
        await client.put("/api/tenant/claude", json={"token": SENTINEL}, headers=viewer.h),
        await client.put("/api/tenant/claude", json={"token": SENTINEL + " x"}, headers=admin.h),
        await create(client, editor),
        await client.get("/api/me", headers=admin.h),
    ]
    bid = responses[5].json()["id"]
    fake_claude.use(FIX / "intake" / "e2e")
    intake.run_round(bid)
    responses.append(await client.get(f"/api/builds/{bid}", headers=editor.h))
    b, code = slot_build(make_build, make_user, "acme")
    claimed = await claim(client, b.id, code)   # the one place the token is meant to travel
    assert claimed["claude_env"] == {"CLAUDE_CODE_OAUTH_TOKEN": SENTINEL}

    for r in responses:
        assert SENTINEL not in r.text, r.request.url
    out, err = capfd.readouterr()
    assert SENTINEL not in caplog.text and SENTINEL not in out and SENTINEL not in err
    assert "claude_login_saved" in caplog.text and "worker_claimed" in caplog.text  # logs were captured
    for rec in caplog.records:
        assert SENTINEL not in repr(rec.__dict__)
    # nothing in the database holds the plaintext (every text/bytea column, every table)
    with session_scope() as s:
        dump = s.execute(text(
            "SELECT string_agg(t::text, ' ') FROM (SELECT row_to_json(x)::text AS t FROM "
            "(SELECT * FROM tenant_settings) x UNION ALL SELECT row_to_json(b)::text FROM builds b "
            "UNION ALL SELECT row_to_json(e)::text FROM events e UNION ALL "
            "SELECT row_to_json(q)::text FROM question_cards q) y")).scalar_one()
        assert dump and SENTINEL not in dump
        blob = s.execute(text("SELECT claude_token_ciphertext FROM tenant_settings "
                              "WHERE tenant = 'acme'")).scalar_one()
        assert SENTINEL.encode() not in bytes(blob)
