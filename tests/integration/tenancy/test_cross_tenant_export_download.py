"""R2-C — GitHub export (owner tenant only in R2), export status and download across tenants."""

from __future__ import annotations

import io
import zipfile

from sqlalchemy import func, select

from code0.db.engine import session_scope
from code0.db.models import Export
from code0.export import routes as export_routes
from code0.export import service

from .conftest import UNKNOWN_ID, assert_unknown_404

OWNER_ONLY = "GitHub export for your team comes with GitHub via Zer0. Download the code instead."


def _export_count() -> int:
    with session_scope() as s:
        return s.execute(select(func.count()).select_from(Export)).scalar_one()


async def test_export_cross_tenant_and_owner_only(client, world, github_on):
    A, B = world.A, world.B
    n = _export_count()
    unknown = await client.post(f"/api/builds/{UNKNOWN_ID}/export/github", json={}, headers=B.editor.h)
    # B on A's build: the tenant 404 comes first
    r = await client.post(f"/api/builds/{A.succeeded.id}/export/github", json={}, headers=B.editor.h)
    assert_unknown_404(r, unknown)
    # B on its OWN build: refused (GitHub export is the owner tenant's only)
    r = await client.post(f"/api/builds/{B.succeeded.id}/export/github", json={}, headers=B.editor.h)
    assert r.status_code == 409
    assert r.json()["error"] == {"code": "conflict", "message": OWNER_ONLY,
                                 "detail": {"reason": "export_owner_only"}}
    # …before every other rule: a build that is not even finished gets the same answer
    r = await client.post(f"/api/builds/{B.running.id}/export/github", json={}, headers=B.editor.h)
    assert r.status_code == 409 and r.json()["error"]["detail"] == {"reason": "export_owner_only"}
    assert github_on.requests == []                         # the fake GitHub saw nothing
    assert _export_count() == n and service.join_all(5)
    # BuildDetail.github_available: false for B, true for A (token set)
    got = await client.get(f"/api/builds/{B.succeeded.id}", headers=B.viewer.h)
    assert got.json()["github_available"] is False
    got = await client.get(f"/api/builds/{A.succeeded.id}", headers=A.viewer.h)
    assert got.json()["github_available"] is True


async def test_export_status_cross_tenant(client, world):
    A, B = world.A, world.B
    unknown_build = await client.get(f"/api/builds/{UNKNOWN_ID}/exports/{A.export_id}",
                                     headers=B.viewer.h)
    # A's export id under A's build: the build is not B's
    r = await client.get(f"/api/builds/{A.succeeded.id}/exports/{A.export_id}", headers=B.viewer.h)
    assert_unknown_404(r, unknown_build)
    assert r.json()["error"]["message"] == "Build not found."
    # A's export id under B's own build: the export is not that lineage's
    r = await client.get(f"/api/builds/{B.succeeded.id}/exports/{A.export_id}", headers=B.viewer.h)
    assert r.status_code == 404
    assert r.json()["error"] == {"code": "not_found", "message": "Export not found.", "detail": {}}
    unknown_export = await client.get(
        f"/api/builds/{B.succeeded.id}/exports/00000000-0000-0000-0000-000000000000", headers=B.viewer.h)
    assert r.content == unknown_export.content
    # B's own export reads fine, and A's still reads for A
    own = await client.get(f"/api/builds/{B.succeeded.id}/exports/{B.export_id}", headers=B.viewer.h)
    assert own.status_code == 200 and own.json()["repo_full_name"] == "org/acme-app"
    theirs = await client.get(f"/api/builds/{A.succeeded.id}/exports/{A.export_id}", headers=A.viewer.h)
    assert theirs.status_code == 200 and theirs.json()["repo_full_name"] == "org/smalltech-app"


async def test_download_cross_tenant_reads_no_storage(client, world, monkeypatch):
    A, B = world.A, world.B
    unknown = await client.get(f"/api/builds/{UNKNOWN_ID}/download.zip", headers=B.viewer.h)
    calls = []
    real = export_routes.get_storage

    def spy():
        calls.append(1)
        return real()

    monkeypatch.setattr(export_routes, "get_storage", spy)
    r = await client.get(f"/api/builds/{A.succeeded.id}/download.zip", headers=B.viewer.h)
    assert_unknown_404(r, unknown)
    assert calls == []                                      # no storage read for another tenant's build
    # B's own download works for every team (not owner-only)
    own = await client.get(f"/api/builds/{B.succeeded.id}/download.zip", headers=B.viewer.h)
    assert own.status_code == 200, own.text
    assert own.headers["content-type"] == "application/zip" and calls == [1]
    names = zipfile.ZipFile(io.BytesIO(own.content)).namelist()
    assert names and not any("smalltech" in n.lower() for n in names)
    # …and detail advertises it only for the build's own tenant
    detail = await client.get(f"/api/builds/{B.succeeded.id}", headers=B.viewer.h)
    assert detail.json()["download_url"] == f"/api/builds/{B.succeeded.id}/download.zip"
