"""Slice 5B — ``GET /internal/demos/{id}?bundle=0|1`` on the service (spec/api.md → "Phase 5 — internal
callers"): what the demos origin may serve, plus a short-lived grant for the build's code."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from urllib.parse import urlsplit

import pytest

from code0 import events
from code0.db.engine import session_scope

A = "abc1234"


def local_auth() -> dict[str, str]:
    from code0.auth.google_idtoken import local_token

    return {"Authorization": f"Bearer {local_token()}"}


async def test_no_or_wrong_token_is_401_without_saying_why(client, make_build, caplog):
    b = make_build(status="succeeded", demo_status="ready")
    from code0.auth.google_idtoken import local_token

    with caplog.at_level(logging.INFO, logger="code0.auth"):
        for headers in ({}, {"Authorization": "Bearer nope"}, {"Authorization": local_token()},
                        {"Authorization": "Basic " + local_token()},
                        {"Authorization": "Bearer " + local_token() + "x"}):
            r = await client.get(f"/internal/demos/{b.id}?bundle=1", headers=headers)
            assert r.status_code == 401, headers
            assert r.json()["error"] == {"code": "unauthenticated", "message": "Not allowed.",
                                         "detail": {}}
    assert local_token() not in caplog.text          # never logged
    assert any(rec.message == "internal_auth" for rec in caplog.records)


async def test_succeeded_build_serves_main_with_a_bundle_url_that_downloads_the_bundle(
        client, make_build, make_snapshot):
    from code0.storage import bundle_key, get_storage

    b = make_build(status="succeeded", demo_status="ready", title="Secret title")
    make_snapshot("mvp_fastapi", b.id)
    r = await client.get(f"/internal/demos/{b.id}?bundle=1", headers=local_auth())
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == {"build_id", "ref", "kind", "bundle"}          # no tenant, title, …
    assert (body["build_id"], body["ref"], body["kind"]) == (b.id, None, "main")
    assert "Secret title" not in r.text and "smalltech" not in r.text
    grant = body["bundle"]
    assert set(grant) == {"url", "headers", "expires_at"}
    assert urlsplit(grant["url"]).path == f"/internal/blob/builds/{b.id}/repo.bundle"
    left = (datetime.fromisoformat(grant["expires_at"]) - datetime.now(UTC)).total_seconds()
    assert 280 < left <= 301                                           # TTL 300 s
    got = await client.get(grant["url"], headers=grant["headers"])     # no browser headers → OK
    assert got.status_code == 200
    assert got.content == get_storage().get_bytes(bundle_key(b.id))


async def test_bundle_0_answers_without_a_grant(client, make_build):
    b = make_build(status="succeeded", demo_status="ready")
    r = await client.get(f"/internal/demos/{b.id}?bundle=0", headers=local_auth())
    assert r.status_code == 200 and r.json()["bundle"] is None
    r = await client.get(f"/internal/demos/{b.id}", headers=local_auth())     # default: no bundle
    assert r.status_code == 200 and r.json()["bundle"] is None


async def test_failed_build_with_a_gated_commit_is_partial_with_its_sha(client, make_build):
    b = make_build(status="failed", failure_kind="crashed", failure_reason="x")
    with session_scope() as s:
        events.append(s, b.id, "gate_pass", "Tests: 5 passed", {})
        events.append(s, b.id, "commit", "Committed: phase-1: MVP", {"sha": A})
    r = await client.get(f"/internal/demos/{b.id}?bundle=0", headers=local_auth())
    assert r.status_code == 200, r.text
    assert r.json() == {"build_id": b.id, "ref": A, "kind": "partial", "bundle": None}


@pytest.mark.parametrize("fields", [
    {"status": "queued"},
    {"status": "running"},
    {"status": "succeeded", "demo_status": "none"},
    {"status": "failed", "failure_kind": "crashed", "failure_reason": "x"},   # no gated commit
    {"status": "cancelled"},
])
async def test_not_demoable_builds_are_404(client, make_build, fields):
    b = make_build(**fields)
    r = await client.get(f"/internal/demos/{b.id}?bundle=1", headers=local_auth())
    assert r.status_code == 404 and r.json()["error"]["code"] == "not_found"


async def test_unknown_and_invalid_ids_are_404(client):
    for bid in ("b_aaaaaaaaaa", "B_AAAAAAAAAA", "b_short", "..%2Fetc"):
        r = await client.get(f"/internal/demos/{bid}", headers=local_auth())
        assert r.status_code == 404, bid


async def test_the_121st_call_in_a_minute_is_429(client, make_build):
    b = make_build(status="succeeded", demo_status="ready")
    for i in range(120):
        r = await client.get(f"/internal/demos/{b.id}?bundle=0", headers=local_auth())
        assert r.status_code == 200, (i, r.text)
    r = await client.get(f"/internal/demos/{b.id}?bundle=0", headers=local_auth())
    assert r.status_code == 429 and r.json()["error"]["code"] == "rate_limited"
    assert 1 <= int(r.headers["retry-after"]) <= 61


async def test_storage_that_cannot_sign_is_503(client, make_build, monkeypatch):
    from code0.storage import get_storage
    from code0.storage.base import StorageError

    b = make_build(status="succeeded", demo_status="ready")
    storage = get_storage()

    def refuse(*a, **kw):
        raise StorageError("no signer")

    monkeypatch.setattr(storage, "grant", refuse)
    r = await client.get(f"/internal/demos/{b.id}?bundle=1", headers=local_auth())
    assert r.status_code == 503 and r.json()["error"]["code"] == "unavailable"


async def test_the_local_token_is_refused_outside_local(client, make_build, monkeypatch):
    """In production the per-process local token does not exist."""
    from code0.auth.google_idtoken import local_token, verify_internal_caller
    from code0.config import get_settings
    from code0.errors import AppError

    settings = get_settings().model_copy(update={"env": "production"})
    with pytest.raises(AppError) as err:
        verify_internal_caller(f"Bearer {local_token()}", "demos", settings)
    assert err.value.status == 401
    ok = verify_internal_caller(f"Bearer {local_token()}", "scheduler", get_settings())
    assert ok.role == "scheduler"


def test_the_local_token_does_not_exist_in_production(monkeypatch):
    """Lazily generated, and only with CODE0_ENV=local: a production process never has one."""
    import subprocess
    import sys
    from pathlib import Path

    from code0.auth import google_idtoken
    from code0.config import get_settings

    prod = get_settings().model_copy(update={"env": "production"})
    with pytest.raises(RuntimeError):
        google_idtoken.local_token(prod)

    monkeypatch.setattr(google_idtoken, "_local_token", None)        # a fresh process's state
    from code0.errors import AppError

    with pytest.raises(AppError):
        google_idtoken.verify_internal_caller("Bearer anything", "demos", prod)
    assert google_idtoken._local_token is None                       # refusing never creates one
    first = google_idtoken.local_token(get_settings())               # local: created on first use
    assert len(first) >= 43 and google_idtoken.local_token() == first   # then stable per process

    # importing the module (as every process does) generates nothing
    code = ("import code0.auth.google_idtoken as g, code0.demos.app, code0.main; "
            "assert g._local_token is None; print('ok')")
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=60,
                       cwd=str(Path(__file__).resolve().parents[3]))
    assert r.returncode == 0 and r.stdout.strip() == "ok", r.stderr[-2000:]
