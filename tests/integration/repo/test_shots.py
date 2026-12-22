"""R3-G required test 9 — the public ``/shots/<id>/<key>/<name>`` route: the right key serves a PNG with the
exact security headers and no cookie; every other case is the same 404, and the key is checked before any
storage read."""

from __future__ import annotations

import secrets

import pytest

from code0.storage import get_storage

PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 40


@pytest.fixture
def shot(make_change):
    b = make_change("publishing", next_session="change")
    from code0.db.engine import session_scope
    from code0.db.models import RepoChange

    with session_scope() as s:
        key = s.get(RepoChange, b.id).shots_key
    get_storage().put_bytes(f"builds/{b.id}/shots/before-1.png", PNG)
    return b.id, key


async def test_the_right_key_serves_the_png_without_a_cookie(client, shot):
    build_id, key = shot
    r = await client.get(f"/shots/{build_id}/{key}/before-1.png")
    assert r.status_code == 200 and r.content == PNG
    assert dict(r.headers) | {} and r.headers["content-type"] == "image/png"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["content-security-policy"] == "default-src 'none'; sandbox"
    assert r.headers["cache-control"] == "public, max-age=300"
    assert r.headers["referrer-policy"] == "no-referrer"
    assert "set-cookie" not in r.headers


async def test_every_miss_is_the_same_404(client, shot, make_build):
    build_id, key = shot
    storage = get_storage()
    storage.put_bytes(f"builds/{build_id}/shots/after-1.png", b"not a png at all")
    mvp = make_build(status="succeeded")
    storage.put_bytes(f"builds/{mvp.id}/shots/before-1.png", PNG)
    urls = [f"/shots/{build_id}/{secrets.token_urlsafe(32)}/before-1.png",      # wrong key
            f"/shots/{build_id}/{key}/before-6.png", f"/shots/{build_id}/{key}/mock-5.png",
            f"/shots/{build_id}/{key}/x.png", f"/shots/{build_id}/{key}/..%2fx",
            f"/shots/{mvp.id}/{key}/before-1.png",                                # an mvp build
            f"/shots/{build_id}/{key}/before-2.png",                              # no object
            f"/shots/{build_id}/{key}/after-1.png",                               # not a PNG
            "/shots/b_unknown/key/before-1.png"]
    bodies = {(await client.get(u)).content for u in urls}
    statuses = {(await client.get(u)).status_code for u in urls}
    assert statuses == {404} and len(bodies) == 1


async def test_the_key_is_checked_before_any_storage_read(client, shot, monkeypatch):
    build_id, key = shot
    storage = get_storage()
    reads = []
    real = storage.get_bytes
    monkeypatch.setattr(storage, "get_bytes", lambda k: reads.append(k) or real(k))
    monkeypatch.setattr(storage, "exists", lambda k: reads.append(k) or True)
    r = await client.get(f"/shots/{build_id}/{secrets.token_urlsafe(32)}/before-1.png")
    assert r.status_code == 404 and reads == []
    assert (await client.get(f"/shots/{build_id}/{key}/before-1.png")).status_code == 200 and len(reads) == 1
