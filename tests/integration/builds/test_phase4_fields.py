"""Slice 4A (spec/api.md → Builds → "Phase 4 additions"): BuildSummary/BuildDetail carry the revision,
lineage, origin and export fields; the Phase-4 settings; the 4B–4F stubs are registered and inert
(``/mcp`` → 404, ``create_revision`` / worker iterate raise ``NotImplementedError``)."""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest

from code0.db.engine import session_scope
from code0.db.models import Export, utcnow

SUMMARY_P4 = {"revision", "root_build_id", "parent_build_id", "origin"}
DETAIL_P4 = {"change_request", "lineage", "latest_revision_id", "can_iterate", "exports",
             "github_available", "download_url"}


def _put_bundle(build_id: str) -> None:
    from code0.storage import bundle_key, get_storage

    get_storage().put_bytes(bundle_key(build_id), b"not really a bundle")


def _add_export(build, user_id, status: str, minutes_ago: int, **fields) -> str:
    with session_scope() as s:
        row = Export(build_id=build.id, root_build_id=build.root_build_id, status=status,
                     created_by=user_id, created_at=utcnow() - timedelta(minutes=minutes_ago),
                     **fields)
        s.add(row)
        s.flush()
        return str(row.id)


# ---- defaults on an original build ---------------------------------------------------------------


async def test_summary_and_detail_defaults_for_an_original_build(client, sign_in, make_build):
    v = sign_in("viewer")
    b = make_build(status="queued")
    r = await client.get("/api/builds", headers=v.cookie_header)
    [row] = r.json()["builds"]
    assert {k: row[k] for k in SUMMARY_P4} == {"revision": 1, "root_build_id": b.id,
                                               "parent_build_id": None, "origin": "web"}
    d = (await client.get(f"/api/builds/{b.id}", headers=v.cookie_header)).json()
    assert SUMMARY_P4 | DETAIL_P4 <= set(d)
    assert d["change_request"] is None and d["exports"] == [] and d["download_url"] is None
    assert d["latest_revision_id"] == b.id and d["can_iterate"] is False  # not terminal
    assert d["github_available"] is False
    [entry] = d["lineage"]
    assert entry == {"id": b.id, "revision": 1, "change_request": None, "status": "queued",
                     "created_at": d["created_at"], "created_by": {"name": "Ana"}}


async def test_post_builds_returns_phase4_fields(client, sign_in, monkeypatch):
    """The 201 body of ``POST /api/builds`` (intake) is a BuildDetail with the Phase-4 fields."""
    from code0.builds import queue

    monkeypatch.setattr(queue, "ON_BUILD_CREATED", [])   # no background intake in this test
    e = sign_in("editor")
    r = await client.post("/api/builds", headers=e.cookie_header | e.headers,
                          json={"idea": "a shared grocery list for our flat", "skip_intake": True})
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["revision"] == 1 and body["root_build_id"] == body["id"]
    assert body["origin"] == "web" and body["parent_build_id"] is None
    assert body["download_url"] is None and body["can_iterate"] is False


# ---- lineage, latest revision, can_iterate, download_url ----------------------------------------


async def test_lineage_oldest_first_and_only_the_latest_can_iterate(client, sign_in, make_build,
                                                                    make_user):
    v = sign_in("viewer")
    bo = make_user(email="bo@smalltech.in", name="Bo")
    root = make_build(status="succeeded", demo_status="ready")
    rev2 = make_build(status="succeeded", user=bo, parent_build_id=root.id, root_build_id=root.id,
                      revision=2, change_request="add a footer saying hello", idea="add a footer")
    for b in (root, rev2):
        _put_bundle(b.id)
    make_build(status="succeeded")  # another lineage: never listed

    d = (await client.get(f"/api/builds/{rev2.id}", headers=v.cookie_header)).json()
    assert [(x["id"], x["revision"], x["change_request"], x["created_by"]["name"])
            for x in d["lineage"]] == [(root.id, 1, None, "Ana"),
                                       (rev2.id, 2, "add a footer saying hello", "Bo")]
    assert d["revision"] == 2 and d["parent_build_id"] == root.id and d["root_build_id"] == root.id
    assert d["change_request"] == "add a footer saying hello"
    assert d["latest_revision_id"] == rev2.id and d["can_iterate"] is True
    assert d["download_url"] == f"/api/builds/{rev2.id}/download.zip"

    p = (await client.get(f"/api/builds/{root.id}", headers=v.cookie_header)).json()
    assert [x["id"] for x in p["lineage"]] == [root.id, rev2.id]
    assert p["latest_revision_id"] == rev2.id
    assert p["can_iterate"] is False                       # not the lineage's latest revision
    assert p["download_url"] == f"/api/builds/{root.id}/download.zip"   # older code still downloads


async def test_cannot_iterate_while_another_revision_runs_or_without_code(client, sign_in,
                                                                         make_build):
    v = sign_in("viewer")
    root = make_build(status="failed")
    _put_bundle(root.id)
    d = (await client.get(f"/api/builds/{root.id}", headers=v.cookie_header)).json()
    assert d["can_iterate"] is True                        # a failed build with code can be changed

    no_code = make_build(status="succeeded")
    d = (await client.get(f"/api/builds/{no_code.id}", headers=v.cookie_header)).json()
    assert d["can_iterate"] is False and d["download_url"] is None

    rev2 = make_build(status="running", parent_build_id=root.id, root_build_id=root.id, revision=2)
    d = (await client.get(f"/api/builds/{root.id}", headers=v.cookie_header)).json()
    assert d["latest_revision_id"] == rev2.id and d["can_iterate"] is False
    d = (await client.get(f"/api/builds/{rev2.id}", headers=v.cookie_header)).json()
    assert d["can_iterate"] is False                       # itself not terminal


async def test_storage_error_reads_as_no_bundle(client, sign_in, make_build, monkeypatch):
    """A failing bucket must not break the build page: download/iterate simply aren't offered."""
    from code0.builds import routes
    from code0.storage import StorageError

    class Broken:
        def exists(self, key):
            raise StorageError("bucket unreachable")

    monkeypatch.setattr(routes, "get_storage", lambda: Broken())
    v = sign_in("viewer")
    b = make_build(status="succeeded")
    r = await client.get(f"/api/builds/{b.id}", headers=v.cookie_header)
    assert r.status_code == 200
    assert r.json()["download_url"] is None and r.json()["can_iterate"] is False


async def test_lineage_is_tenant_scoped(client, sign_in, make_build, make_user):
    v = sign_in("viewer")
    other = make_build(tenant="othertenant", user=make_user(email="o@o.in", tenant="othertenant"),
                       status="succeeded")
    r = await client.get(f"/api/builds/{other.id}", headers=v.cookie_header)
    assert r.status_code == 404


# ---- exports + origin + github_available ---------------------------------------------------------


async def test_exports_are_the_lineage_newest_first_at_most_five(client, sign_in, make_build):
    v = sign_in("viewer")
    root = make_build(status="succeeded")
    rev2 = make_build(status="succeeded", parent_build_id=root.id, root_build_id=root.id, revision=2)
    ids = [_add_export(root, root.created_by, "done", minutes_ago=60 - i,
                       repo_full_name="smallTechOrg/groceries-aaaa",
                       repo_url="https://github.com/smallTechOrg/groceries-aaaa", pushed_sha="a" * 40)
           for i in range(5)]
    newest = _add_export(rev2, root.created_by, "failed", minutes_ago=1, error="GitHub said no.")
    other = make_build(status="succeeded")
    _add_export(other, other.created_by, "done", minutes_ago=0)

    d = (await client.get(f"/api/builds/{root.id}", headers=v.cookie_header)).json()
    assert [x["id"] for x in d["exports"]] == [newest, *reversed(ids[1:])]
    first = d["exports"][0]
    assert set(first) == {"id", "status", "repo_full_name", "repo_url", "pushed_sha", "error",
                          "created_at"}
    assert (first["status"], first["error"]) == ("failed", "GitHub said no.")
    assert d["exports"][1]["repo_url"] == "https://github.com/smallTechOrg/groceries-aaaa"
    d2 = (await client.get(f"/api/builds/{rev2.id}", headers=v.cookie_header)).json()
    assert [x["id"] for x in d2["exports"]] == [x["id"] for x in d["exports"]]


async def test_origin_mcp_and_github_available(client, sign_in, make_build, monkeypatch):
    from code0.config import reset_settings

    monkeypatch.setenv("CODE0_GITHUB_TOKEN", "ghp_" + "x" * 36)
    reset_settings()
    v = sign_in("viewer")
    b = make_build(status="queued", origin="mcp")
    d = (await client.get(f"/api/builds/{b.id}", headers=v.cookie_header)).json()
    assert d["origin"] == "mcp" and d["github_available"] is True
    assert "ghp_" not in str(d)


# ---- settings ---------------------------------------------------------------------------------


def test_phase4_settings_defaults(monkeypatch):
    from code0.config import Settings

    for name in ("CODE0_SIGNED_URL_TTL_S", "CODE0_SERVICE_ACCOUNT_EMAIL", "CODE0_CREDENTIALS_STORE",
                 "CODE0_CREDENTIALS_KEY", "CODE0_GITHUB_TOKEN", "CODE0_GITHUB_ORG",
                 "CODE0_GITHUB_API_URL", "CODE0_GITHUB_PRIVATE", "CODE0_MCP_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    s = Settings(_env_file=None)
    assert (s.signed_url_ttl_s, s.service_account_email, s.credentials_store, s.credentials_key,
            s.github_token, s.github_org, s.github_api_url, s.github_private, s.mcp_token) == (
        900, None, "env", None, None, "smallTechOrg", "https://api.github.com", True, None)
    assert s.github_available is False and s.mcp_enabled is False


def test_phase4_settings_from_env_keep_secrets_secret(monkeypatch):
    from code0.config import Settings

    monkeypatch.setenv("CODE0_STORAGE", "service")
    monkeypatch.setenv("CODE0_CREDENTIALS_STORE", "secretmanager")
    monkeypatch.setenv("CODE0_GITHUB_TOKEN", "ghp_sentinel_token_value")
    monkeypatch.setenv("CODE0_MCP_TOKEN", "mcp_sentinel_token_value")
    monkeypatch.setenv("CODE0_GITHUB_ORG", "")        # empty → default
    monkeypatch.setenv("CODE0_GITHUB_PRIVATE", "false")
    s = Settings(_env_file=None)
    assert s.storage == "service" and s.credentials_store == "secretmanager"
    assert s.github_org == "smallTechOrg" and s.github_private is False
    assert s.github_available and s.mcp_enabled
    assert "sentinel" not in repr(s) and "sentinel" not in str(s.model_dump())


@pytest.mark.parametrize("name,value", [("CODE0_CREDENTIALS_STORE", "vault"),
                                        ("CODE0_STORAGE", "s3"),
                                        ("CODE0_SIGNED_URL_TTL_S", "5")])
def test_phase4_settings_refuse_bad_values(monkeypatch, name, value):
    from pydantic import ValidationError

    from code0.config import Settings

    monkeypatch.setenv(name, value)
    with pytest.raises(ValidationError):
        Settings(_env_file=None)


def test_db_credentials_store_needs_a_key_in_production(monkeypatch):
    from code0.config import ConfigError, Settings, as_process_role

    monkeypatch.setenv("CODE0_ENV", "production")
    monkeypatch.setenv("CODE0_SESSION_SECRET", "s" * 40)
    monkeypatch.setenv("CODE0_CREDENTIALS_STORE", "db")
    monkeypatch.delenv("CODE0_CREDENTIALS_KEY", raising=False)
    with pytest.raises((ConfigError, ValueError), match="CODE0_CREDENTIALS_KEY"):
        Settings(_env_file=None)
    monkeypatch.setenv("CODE0_CREDENTIALS_KEY", "k" * 44)
    assert Settings(_env_file=None).credentials_key is not None
    monkeypatch.delenv("CODE0_CREDENTIALS_KEY")
    with as_process_role("worker"):                      # the worker never decrypts tokens
        assert Settings(_env_file=None).credentials_key is None


# ---- stubs ------------------------------------------------------------------------------------


async def test_mcp_is_404_until_4f(client):
    assert (await client.post("/mcp", json={})).status_code == 404
    assert (await client.get("/mcp")).status_code == 404


def test_phase4_stub_modules_are_registered():
    from code0.main import MOUNT_MODULES, SLICE_MODULES

    for name in ("code0.builds.iterate", "code0.export.routes", "code0.tenants.routes"):
        assert name in SLICE_MODULES
    assert SLICE_MODULES.index("code0.tenants.routes") < SLICE_MODULES.index("code0.web.routes")
    assert MOUNT_MODULES == ("code0.zer0.server",)


def test_iterate_stubs_raise_not_implemented(make_build):
    from code0.builds import iterate
    from code0.worker import iterate as worker_iterate

    with pytest.raises(NotImplementedError):
        iterate.create_revision(None, make_build(), None, "add a footer", None)
    with pytest.raises(NotImplementedError):
        worker_iterate.prepare_workspace(None, "token", None, None)
    with pytest.raises(NotImplementedError):
        worker_iterate.render_prompt(None, None)


def test_worker_iterate_never_imports_the_db_engine():
    import subprocess
    import sys

    code = ("import sys; sys.modules['code0.db.engine'] = None; "
            "import code0.worker.iterate")
    assert subprocess.run([sys.executable, "-c", code], capture_output=True).returncode == 0


async def test_unknown_export_id_is_a_plain_404(client, sign_in, make_build):
    """No export routes before 4E: the API answers the standard not_found envelope."""
    v = sign_in("viewer")
    b = make_build(status="succeeded")
    r = await client.get(f"/api/builds/{b.id}/exports/{uuid.uuid4()}", headers=v.cookie_header)
    assert r.status_code == 404 and r.json()["error"]["code"] == "not_found"
