"""5H (H2/M7) — a revision's code is its ``repo.bundle``, else its ``base.bundle`` (spec/architecture.md
→ "A revision's code"). A revision cancelled while queued, or failed before its first commit, still has
code: BuildDetail offers iterate + download, iterate copies that code, download zips it. BuildDetail
makes no storage call once ``bundle_kind`` is known; a terminal NULL is looked up once and persisted.
Real app over ASGI, real Postgres, real git bundles in the real ``LocalBucket``."""

from __future__ import annotations

import io
import zipfile
from pathlib import Path

import pytest

from code0.builds import code, queue
from code0.db.engine import session_scope
from code0.db.models import Build
from code0.storage import base_bundle_key, bundle_key, get_storage

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"
REQUEST = "Add an endpoint GET /api/ping that returns {\"pong\": \"mango\"}."


def _row(build_id):
    with session_scope() as s:
        b = s.get(Build, build_id)
        s.expunge(b)
        return b


async def _iterate(client, user, build_id):
    return await client.post(f"/api/builds/{build_id}/iterate", json={"request": REQUEST},
                             headers=user.h)


async def _detail(client, user, build_id):
    r = await client.get(f"/api/builds/{build_id}", headers=user.h)
    assert r.status_code == 200, r.text
    return r.json()


async def _revision(client, editor, seed_parent):
    """A parent with code and its queued revision 2 (only ``base.bundle``)."""
    p = seed_parent()
    r = await _iterate(client, editor, p.build.id)
    assert r.status_code == 201, r.text
    return p, r.json()["id"]


def _set(build_id, **fields):
    with session_scope() as s:
        b = queue.lock_build(s, build_id)
        for k, v in fields.items():
            setattr(b, k, v)


async def _assert_code_fallback(client, editor, p, rev2):
    storage = get_storage()
    assert not storage.exists(bundle_key(rev2)) and _row(rev2).bundle_kind == "base"
    d = await _detail(client, editor, rev2)
    assert d["can_iterate"] is True
    assert d["download_url"] == f"/api/builds/{rev2}/download.zip"

    # its download.zip holds the parent's code
    z = await client.get(d["download_url"], headers=editor.h)
    assert z.status_code == 200, z.text
    names = zipfile.ZipFile(io.BytesIO(z.content)).namelist()
    assert any(n.endswith("/code0.json") for n in names)
    code0_json = next(n for n in names if n.endswith("/code0.json"))
    assert zipfile.ZipFile(io.BytesIO(z.content)).read(code0_json) == (
        FIXTURES / "mvp_fastapi" / "code0.json").read_bytes()

    # iterate on revision 1 → 409 "latest is rev 2" (unchanged rule)
    r = await _iterate(client, editor, p.build.id)
    assert r.status_code == 409
    assert r.json()["error"]["message"] == f"Iterate on the latest revision: {rev2}"

    # iterate on it → 201, the child's base.bundle is a copy of its base.bundle
    r = await _iterate(client, editor, rev2)
    assert r.status_code == 201, r.text
    rev3 = r.json()["id"]
    assert r.json()["revision"] == 3
    assert storage.get_bytes(base_bundle_key(rev3)) == storage.get_bytes(base_bundle_key(rev2))
    assert storage.get_bytes(base_bundle_key(rev3)) == p.bundle.read_bytes()
    assert _row(rev3).bundle_kind == "base"


async def test_revision_cancelled_while_queued_keeps_its_parents_code(client, sign_in_tenant,
                                                                      seed_parent):
    editor = sign_in_tenant("editor")
    p, rev2 = await _revision(client, editor, seed_parent)
    r = await client.post(f"/api/builds/{rev2}/cancel", headers=editor.h)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "cancelled"
    await _assert_code_fallback(client, editor, p, rev2)


async def test_revision_failed_before_its_first_commit_with_retries_used_up(client, sign_in_tenant,
                                                                            seed_parent):
    editor = sign_in_tenant("editor")
    p, rev2 = await _revision(client, editor, seed_parent)
    _set(rev2, status="failed", stage="phase", failure_kind="agent_blocked",
         failure_reason="stuck", retry_count=3)
    d = await _detail(client, editor, rev2)
    assert d["can_retry"] is False
    await _assert_code_fallback(client, editor, p, rev2)


async def test_a_build_without_any_code_still_cannot_be_iterated(client, sign_in_tenant, seed_parent):
    editor = sign_in_tenant("editor")
    p = seed_parent(status="failed", bundle=False)
    d = await _detail(client, editor, p.build.id)
    assert (d["can_iterate"], d["download_url"]) == (False, None)
    assert _row(p.build.id).bundle_kind == "none"
    r = await _iterate(client, editor, p.build.id)
    assert r.status_code == 409 and r.json()["error"]["detail"] == {"reason": "no_code"}


# ---- M7: no storage call in BuildDetail once bundle_kind is known ------------------------------------


@pytest.fixture
def storage_spy(monkeypatch):
    storage = get_storage()
    calls: list[tuple[str, str]] = []
    for name in ("exists", "get_file", "get_bytes", "grant"):
        real = getattr(storage, name)

        def spy(*a, _real=real, _name=name, **kw):
            calls.append((_name, a[0] if a else ""))
            return _real(*a, **kw)

        monkeypatch.setattr(storage, name, spy)
    code.clear_cache()
    return calls


@pytest.mark.parametrize("kind", ["repo", "none"])
async def test_detail_makes_no_storage_call_when_bundle_kind_is_set(client, sign_in_tenant,
                                                                    seed_parent, storage_spy, kind):
    viewer = sign_in_tenant("viewer")
    p = seed_parent(bundle_kind=kind)
    storage_spy.clear()
    d = await _detail(client, viewer, p.build.id)
    assert storage_spy == []
    assert d["can_iterate"] is (kind == "repo")


async def test_terminal_null_bundle_kind_is_looked_up_once_then_persisted(client, sign_in_tenant,
                                                                          seed_parent, storage_spy):
    viewer = sign_in_tenant("viewer")
    p = seed_parent()
    assert _row(p.build.id).bundle_kind is None
    storage_spy.clear()
    d = await _detail(client, viewer, p.build.id)
    assert d["can_iterate"] is True
    assert storage_spy == [("exists", bundle_key(p.build.id))]
    assert _row(p.build.id).bundle_kind == "repo"
    storage_spy.clear()
    await _detail(client, viewer, p.build.id)
    assert storage_spy == []
