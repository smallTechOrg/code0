"""4C — the admin-only tenant settings API (spec/api.md → Tenant settings;
spec/capabilities/tenant-settings.md): ``GET/PUT/DELETE /api/tenant/claude``,
``POST /api/tenant/claude/check``."""

from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path

import pytest

from code0.db.engine import session_scope
from code0.db.models import TenantSettings
from code0.tenants import service

SENTINEL = "sk-ant-oat01-SENTINEL" + "Zq7" * 12
FIX = Path(__file__).resolve().parents[2] / "fixtures"


def sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


ENDPOINTS = [("GET", "/api/tenant/claude", None), ("PUT", "/api/tenant/claude", {"token": SENTINEL}),
             ("DELETE", "/api/tenant/claude", None), ("POST", "/api/tenant/claude/check", None)]


def row(tenant: str) -> TenantSettings | None:
    with session_scope() as s:
        r = s.get(TenantSettings, tenant)
        if r is not None:
            s.expunge(r)
        return r


async def call(client, method, path, h, body=None):
    return await client.request(method, path, headers=h, json=body)


# ---- authorisation ---------------------------------------------------------------------------------


@pytest.mark.parametrize("role", ["viewer", "editor"])
async def test_viewer_and_editor_get_403_on_every_endpoint(client, sign_in_tenant, db_store, role,
                                                           fake_claude):
    u = sign_in_tenant(role)
    for method, path, body in ENDPOINTS:
        r = await call(client, method, path, u.h, body)
        assert r.status_code == 403, (method, path)
        assert r.json()["error"]["code"] == "forbidden"
        assert SENTINEL not in r.text
    assert row("smalltech") is None and fake_claude.calls() == []


async def test_signed_out_gets_401(client, db_store):
    for method, path, body in ENDPOINTS:
        r = await client.request(method, path, json=body)
        assert r.status_code == 401, (method, path)


async def test_admin_without_csrf_is_refused(client, sign_in_tenant, db_store):
    a = sign_in_tenant("admin")
    r = await client.put("/api/tenant/claude", json={"token": SENTINEL},
                         headers={"Cookie": a.h["Cookie"]})
    assert r.status_code == 403 and row("smalltech") is None


# ---- save / read / delete ---------------------------------------------------------------------------


async def test_admin_save_read_delete_round_trip_home_tenant(client, sign_in_tenant, db_store):
    a = sign_in_tenant("admin", name="Ana Admin")
    r = await client.get("/api/tenant/claude", headers=a.h)
    assert r.status_code == 200
    assert r.json() == {"store": "db", "source": "owner", "updated_at": None, "updated_by": None,
                        "check": None, "problem": None}

    r = await client.put("/api/tenant/claude", json={"token": SENTINEL}, headers=a.h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["source"] == "tenant" and body["store"] == "db"
    assert body["updated_by"] == {"name": "Ana Admin"} and body["updated_at"]
    assert SENTINEL not in r.text
    saved = row("smalltech")
    assert saved.claude_token_set is True and saved.claude_token_updated_by == a.user_id
    blob = bytes(saved.claude_token_ciphertext)
    assert blob.startswith(b"gAAAAA") and SENTINEL.encode() not in blob     # Fernet token, version 0x80

    got = await client.get("/api/tenant/claude", headers=a.h)
    assert got.json() == body and SENTINEL not in got.text

    r = await client.delete("/api/tenant/claude", headers=a.h)
    assert r.status_code == 200 and r.json()["source"] == "owner"            # home → owner fallback
    saved = row("smalltech")
    assert saved.claude_token_set is False and saved.claude_token_ciphertext is None


async def test_other_tenant_falls_to_the_owner_login_after_delete(client, sign_in_tenant, db_store):
    a = sign_in_tenant("admin", tenant="acme")
    assert (await client.get("/api/tenant/claude", headers=a.h)).json()["source"] == "owner"   # R2-D
    r = await client.put("/api/tenant/claude", json={"token": "  " + SENTINEL + "\n"}, headers=a.h)
    assert r.json()["source"] == "tenant"
    assert row("smalltech") is None                                          # tenant-scoped
    r = await client.delete("/api/tenant/claude", headers=a.h)
    assert r.json()["source"] == "owner"


@pytest.mark.parametrize("body", [{"token": "short"}, {"token": "x" * 1001},
                                  {"token": SENTINEL[:30] + " " + SENTINEL[30:]}, {"token": 123},
                                  {}, {"token": None}])
async def test_bad_token_is_422_and_never_echoed(client, sign_in_tenant, db_store, body):
    a = sign_in_tenant("admin")
    r = await client.put("/api/tenant/claude", json=body, headers=a.h)
    assert r.status_code == 422 and r.json()["error"]["code"] == "validation"
    assert SENTINEL[:30] not in r.text and SENTINEL[30:] not in r.text
    assert row("smalltech") is None


async def test_non_json_body_is_422_without_echo(client, sign_in_tenant, db_store):
    a = sign_in_tenant("admin")
    r = await client.put("/api/tenant/claude", content=SENTINEL.encode(),
                         headers=a.h | {"Content-Type": "application/json"})
    assert r.status_code == 422 and SENTINEL not in r.text


async def test_env_store_refuses_to_store_a_token(client, sign_in_tenant, use_store):
    use_store("env")
    a = sign_in_tenant("admin")
    r = await client.get("/api/tenant/claude", headers=a.h)
    assert r.json()["store"] == "env" and r.json()["source"] == "owner"
    r = await client.put("/api/tenant/claude", json={"token": SENTINEL}, headers=a.h)
    assert r.status_code == 409 and r.json()["error"]["code"] == "conflict"
    assert row("smalltech") is None


async def test_wrong_key_shows_a_problem_and_saving_again_fixes_it(client, sign_in_tenant, use_store):
    from cryptography.fernet import Fernet

    use_store("db", CODE0_CREDENTIALS_KEY=Fernet.generate_key().decode())
    a = sign_in_tenant("admin", tenant="acme")
    await client.put("/api/tenant/claude", json={"token": SENTINEL}, headers=a.h)
    blob = bytes(row("acme").claude_token_ciphertext).decode()
    use_store("db", CODE0_CREDENTIALS_KEY=Fernet.generate_key().decode())   # key "rotated" by mistake
    r = await client.get("/api/tenant/claude", headers=a.h)
    assert r.status_code == 200 and r.json()["source"] == "tenant"
    assert "credentials key" in r.json()["problem"] and blob not in r.text
    r = await client.put("/api/tenant/claude", json={"token": SENTINEL + "b"}, headers=a.h)
    assert r.status_code == 200 and r.json()["problem"] is None


# ---- Secret Manager store over the API ---------------------------------------------------------------


async def test_secretmanager_store_over_the_api(client, sign_in_tenant, sm_store, fake_sm):
    a = sign_in_tenant("admin", tenant="acme")
    r = await client.put("/api/tenant/claude", json={"token": SENTINEL}, headers=a.h)
    assert r.status_code == 409 and r.json()["error"]["code"] == "conflict"
    assert r.json()["error"]["message"] == "Ask the operator to provision the tenant's secret."
    assert row("acme") is None

    fake_sm.create_secret("test-project", "code0-claude-token-acme")
    r = await client.put("/api/tenant/claude", json={"token": "first-" + "f" * 30}, headers=a.h)
    assert r.status_code == 200 and r.json()["store"] == "secretmanager"
    r = await client.put("/api/tenant/claude", json={"token": SENTINEL}, headers=a.h)
    assert r.json()["source"] == "tenant" and SENTINEL not in r.text
    assert [(n, st) for n, st, _ in fake_sm.versions("test-project", "code0-claude-token-acme")] == \
        [(1, "DISABLED"), (2, "ENABLED")]
    saved = row("acme")
    assert saved.claude_token_set is True and saved.claude_token_ciphertext is None  # not in the DB
    r = await client.delete("/api/tenant/claude", headers=a.h)
    assert r.json()["source"] == "owner"            # removing a team's login moves new work to the owner
    assert {st for _, st, _ in fake_sm.versions("test-project", "code0-claude-token-acme")} == {"DISABLED"}


async def test_secretmanager_outage_is_503(client, sign_in_tenant, sm_store, fake_sm):
    fake_sm.create_secret("test-project", "code0-claude-token-acme")
    a = sign_in_tenant("admin", tenant="acme")
    fake_sm.fail_next(500, 503)
    r = await client.put("/api/tenant/claude", json={"token": SENTINEL}, headers=a.h)
    assert r.status_code == 503 and SENTINEL not in r.text


# ---- "Test login" -----------------------------------------------------------------------------------


async def test_check_runs_one_credential_check_with_the_token_in_env_never_argv(
        client, sign_in_tenant, db_store, probe, fake_claude, caplog):
    caplog.set_level(logging.INFO)
    a = sign_in_tenant("admin", tenant="acme")
    await client.put("/api/tenant/claude", json={"token": SENTINEL}, headers=a.h)
    r = await client.post("/api/tenant/claude/check", headers=a.h)
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "message": "Claude login works"}
    [p] = probe.calls()
    assert p["token_sha256"] == sha(SENTINEL)                              # the token is in its env…
    assert all(SENTINEL not in arg for arg in p["argv"])                  # …and never on argv
    [c] = fake_claude.calls()
    assert c["stdin"] == "Reply with exactly: OK" and SENTINEL not in json.dumps(c)
    assert c["argv"][c["argv"].index("--tools") + 1] == ""
    kinds = [r.__dict__.get("kind") for r in caplog.records if r.getMessage() == "claude_call"]
    assert kinds == ["credential_check"]
    saved = row("acme")
    assert (saved.check_ok, saved.check_message) == (True, "Claude login works") and saved.check_at
    status = (await client.get("/api/tenant/claude", headers=a.h)).json()
    assert status["check"]["ok"] is True and status["check"]["message"] == "Claude login works"

    again = await client.post("/api/tenant/claude/check", headers=a.h)    # at most one per 60 s
    assert again.status_code == 409 and again.json()["error"]["message"] == "Try again in a minute."
    assert len(fake_claude.calls()) == 1


async def test_check_reports_an_auth_failure_as_a_fixed_sentence(client, sign_in_tenant, db_store,
                                                                 fake_claude):
    fake_claude.use(FIX / "intake" / "auth_error.json")
    a = sign_in_tenant("admin", tenant="acme")
    await client.put("/api/tenant/claude", json={"token": SENTINEL}, headers=a.h)
    r = await client.post("/api/tenant/claude/check", headers=a.h)
    assert r.status_code == 200 and r.json() == {"ok": False, "message": service.CHECK_AUTH}
    assert "Invalid API key" not in r.text                                 # never the CLI's own text
    saved = row("acme")
    assert saved.check_ok is False and saved.check_message == service.CHECK_AUTH


async def test_check_with_no_answer(client, sign_in_tenant, db_store, fake_claude, tmp_path):
    scen = tmp_path / "exit.json"
    scen.write_text(json.dumps({"_exit": 2, "_stderr": "boom"}))
    fake_claude.use(scen)
    a = sign_in_tenant("admin")        # home tenant on the owner (local: logged-in CLI) login
    r = await client.post("/api/tenant/claude/check", headers=a.h)
    assert r.json() == {"ok": False, "message": "Claude didn't answer"}


async def test_check_on_the_shared_login_is_409_and_makes_no_call(client, sign_in_tenant, db_store,
                                                                  fake_claude):
    """R2-D (was "without any login"): a team on the shared owner login may not exercise it."""
    from code0.claude.policy import CHECK_SHARED

    a = sign_in_tenant("admin", tenant="acme")
    r = await client.post("/api/tenant/claude/check", headers=a.h)
    assert r.status_code == 409 and r.json()["error"]["message"] == CHECK_SHARED
    assert fake_claude.calls() == [] and row("acme") is None


async def test_check_with_no_owner_login_at_all_is_the_no_login_409(client, sign_in_tenant, use_store,
                                                                    fake_claude):
    from cryptography.fernet import Fernet

    use_store("db", CODE0_CREDENTIALS_KEY=Fernet.generate_key().decode(), CODE0_ENV="production",
              CODE0_SESSION_SECRET="p" * 40, CODE0_DEMOS_URL="https://demos.example.test")
    a = sign_in_tenant("admin", tenant="acme")
    r = await client.post("/api/tenant/claude/check", headers=a.h)
    assert r.status_code == 409 and r.json()["error"]["message"] == service.NO_LOGIN_MESSAGE
    assert fake_claude.calls() == [] and row("acme") is None


async def test_saving_a_new_token_clears_the_last_check(client, sign_in_tenant, db_store, fake_claude):
    a = sign_in_tenant("admin", tenant="acme")
    await client.put("/api/tenant/claude", json={"token": SENTINEL}, headers=a.h)
    await client.post("/api/tenant/claude/check", headers=a.h)
    r = await client.put("/api/tenant/claude", json={"token": SENTINEL + "2"}, headers=a.h)
    assert r.json()["check"] is None
    r = await client.post("/api/tenant/claude/check", headers=a.h)          # a new login: test it now
    assert r.status_code == 200 and r.json()["ok"] is True
