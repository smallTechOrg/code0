"""R2-C / R3-D — GitHub export into each team's own org, export status and download across tenants."""

from __future__ import annotations

import io
import zipfile

from sqlalchemy import func, select

from code0.db.engine import session_scope
from code0.db.models import Export
from code0.export import routes as export_routes
from code0.export import service

from .conftest import UNKNOWN_ID, assert_unknown_404



def _delegate(exchange, *people) -> None:
    """Give each person a stored Zer0 delegation (as the sign-in exchange would)."""
    from datetime import timedelta

    from code0.db.models import User, utcnow
    from code0.github import delegations
    from code0.github.exchange import Delegation

    with session_scope() as s:
        for p in people:
            delegations.save(s, s.get(User, p.user_id),
                             Delegation(token=exchange.make_delegation(p.tenant, p.sub),
                                        expires_at=utcnow() + timedelta(hours=12)))


def _export_count() -> int:
    with session_scope() as s:
        return s.execute(select(func.count()).select_from(Export)).scalar_one()


async def test_export_cross_tenant_into_each_teams_own_org(client, world, fake_exchange, fake_github):
    """R3-D (was ``export_owner_only``): B exports its own build into ``acme-org``; A's build is B's 404;
    B's token never touches A's repos."""
    fake_exchange.connected.update({"smalltech": "smallTechOrg", "acme": "acme-org"})
    A, B = world.A, world.B
    _delegate(fake_exchange, A.editor, B.editor, A.viewer, B.viewer)
    n = _export_count()
    unknown = await client.post(f"/api/builds/{UNKNOWN_ID}/export/github", json={}, headers=B.editor.h)
    # B on A's build: the tenant 404 comes first, and nothing is borrowed
    r = await client.post(f"/api/builds/{A.succeeded.id}/export/github", json={}, headers=B.editor.h)
    assert_unknown_404(r, unknown)
    assert fake_exchange.requests == [] and _export_count() == n
    # B on a build that is not finished: the ordinary rule, no longer "owner only"
    r = await client.post(f"/api/builds/{B.running.id}/export/github", json={}, headers=B.editor.h)
    assert r.status_code == 409 and r.json()["error"]["detail"]["reason"] == "not_terminal"
    assert _export_count() == n
    # B on its OWN finished build: 202 into acme-org
    r = await client.post(f"/api/builds/{B.succeeded.id}/export/github", json={}, headers=B.editor.h)
    assert r.status_code == 202, r.text
    assert service.join_all(60)
    done = await client.get(f"/api/builds/{B.succeeded.id}/exports/{r.json()['export']['id']}",
                            headers=B.viewer.h)
    assert done.json()["status"] == "done", done.json()
    assert done.json()["repo_full_name"].startswith("acme-org/")
    assert {p[4] for p in fake_github.pushes} == {"acme-org"}      # B's token only ever reached acme-org
    assert not any(repo.startswith("smallTechOrg/") for repo in fake_github.repos)
    assert {rq["tenant"] for rq in fake_exchange.requests} == {"acme"}
    # BuildDetail.github_available: true for both teams (each has a delegation)
    got = await client.get(f"/api/builds/{B.succeeded.id}", headers=B.viewer.h)
    assert got.json()["github_available"] is True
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
    # B's own download works for every team
    own = await client.get(f"/api/builds/{B.succeeded.id}/download.zip", headers=B.viewer.h)
    assert own.status_code == 200, own.text
    assert own.headers["content-type"] == "application/zip" and calls == [1]
    names = zipfile.ZipFile(io.BytesIO(own.content)).namelist()
    assert names and not any("smalltech" in n.lower() for n in names)
    # …and detail advertises it only for the build's own tenant
    detail = await client.get(f"/api/builds/{B.succeeded.id}", headers=B.viewer.h)
    assert detail.json()["download_url"] == f"/api/builds/{B.succeeded.id}/download.zip"
