"""R2-C — the JSON API across tenants: B's (``acme``) session on A's (``smalltech``) ids answers exactly
like an unknown id (spec/api.md → "Round 2 R2 isolation"); every 404 body is compared byte for byte
with the same request for ``b_zzzzzzzzzz``."""

from __future__ import annotations

from sqlalchemy import select

from code0.db.engine import session_scope
from code0.db.models import Build, User

from .conftest import UNKNOWN_ID, assert_unknown_404

BODY = {
    "retry": {"hint": "try again, but keep it small"},
    "iterate": {"request": "add a footer to every page"},
    "answer": {"let_code0_decide": True},
    "notify": {"enabled": True},
}


async def call(client, method, path, who, body=None):
    return await client.request(method, path, headers=who.h, json=body)


async def test_detail_of_another_tenants_build_is_the_unknown_id_404(client, world):
    B = world.B.editor
    unknown = await call(client, "GET", f"/api/builds/{UNKNOWN_ID}", B)
    assert unknown.json()["error"] == {"code": "not_found", "message": "Build not found.", "detail": {}}
    for build in world.A.builds:
        for who in (world.B.editor, world.B.admin, world.B.viewer):
            r = await call(client, "GET", f"/api/builds/{build.id}", who)
            assert_unknown_404(r, unknown)
        # A's own session still reads it
        own = await call(client, "GET", f"/api/builds/{build.id}", world.A.viewer)
        assert own.status_code == 200 and own.json()["id"] == build.id
    # B's own detail never carries A's data
    r = await call(client, "GET", f"/api/builds/{world.B.succeeded.id}", B)
    assert r.status_code == 200
    assert "Smalltech" not in r.text and world.A.succeeded.id not in r.text


async def test_list_shows_only_the_session_tenants_builds(client, world):
    a_ids = {b.id for b in world.A.builds}
    b_ids = {b.id for b in world.B.builds}
    for query in ("", "?status=succeeded", "?status=queued,failed,running,intake&limit=200"):
        r = await call(client, "GET", f"/api/builds{query}", world.B.viewer)
        assert r.status_code == 200
        got = {x["id"] for x in r.json()["builds"]}
        assert got and got <= b_ids and not got & a_ids, query
        assert "Smalltech" not in r.text
        mine = await call(client, "GET", f"/api/builds{query}", world.A.viewer)
        assert not {x["id"] for x in mine.json()["builds"]} & b_ids
    full = await call(client, "GET", "/api/builds", world.B.editor)
    assert {x["id"] for x in full.json()["builds"]} == b_ids


async def test_answer_cross_tenant(client, world, snap):
    A, B = world.A, world.B
    before = snap(A.intake.id)
    path = f"/api/builds/{A.intake.id}/questions/{A.card_id}/answer"
    unknown = await call(client, "POST", f"/api/builds/{UNKNOWN_ID}/questions/{A.card_id}/answer",
                         B.editor, BODY["answer"])
    r = await call(client, "POST", path, B.editor, BODY["answer"])
    assert_unknown_404(r, unknown)
    # A's card id on B's own build: the card is not that build's
    r = await call(client, "POST", f"/api/builds/{B.intake.id}/questions/{A.card_id}/answer",
                   B.editor, BODY["answer"])
    assert r.status_code == 404
    assert r.json()["error"] == {"code": "not_found", "message": "Question card not found.",
                                 "detail": {}}
    # …byte for byte like an unknown card id on B's own build
    r2 = await call(client, "POST",
                    f"/api/builds/{B.intake.id}/questions/00000000-0000-0000-0000-000000000000/answer",
                    B.editor, BODY["answer"])
    assert r.content == r2.content
    # A's build with an unknown card id: still the build 404
    r3 = await call(client, "POST", f"/api/builds/{A.intake.id}/questions/"
                    "00000000-0000-0000-0000-000000000000/answer", B.editor, BODY["answer"])
    assert_unknown_404(r3, unknown)
    assert snap(A.intake.id) == before          # A's card is still pending, nothing recorded


async def test_cancel_cross_tenant_leaves_the_build_alone(client, world, snap):
    unknown = await call(client, "POST", f"/api/builds/{UNKNOWN_ID}/cancel", world.B.editor)
    for build in (world.A.running, world.A.queued, world.A.intake):
        before = snap(build.id)
        r = await call(client, "POST", f"/api/builds/{build.id}/cancel", world.B.editor)
        assert_unknown_404(r, unknown)
        assert snap(build.id) == before


async def test_intake_retry_cross_tenant(client, world, snap):
    unknown = await call(client, "POST", f"/api/builds/{UNKNOWN_ID}/intake/retry", world.B.editor)
    before = snap(world.A.intake.id)
    r = await call(client, "POST", f"/api/builds/{world.A.intake.id}/intake/retry", world.B.editor)
    assert_unknown_404(r, unknown)
    assert snap(world.A.intake.id) == before


async def test_retry_cross_tenant_calls_nothing_writes_nothing(client, world, snap, build_count,
                                                                fake_claude, monkeypatch):
    from code0.builds import retry
    from code0.errors import AppError

    gate_calls = []

    def gate(tenant, *a, **k):
        gate_calls.append(tenant)
        raise AppError("conflict", "gate reached")

    monkeypatch.setattr(retry, "require_claude_login", gate)
    unknown = await call(client, "POST", f"/api/builds/{UNKNOWN_ID}/retry", world.B.editor, BODY["retry"])
    before, n = snap(world.A.failed.id), build_count()
    r = await call(client, "POST", f"/api/builds/{world.A.failed.id}/retry", world.B.editor, BODY["retry"])
    assert_unknown_404(r, unknown)
    assert gate_calls == []                      # the 404 comes before the Claude-login check
    assert fake_claude.calls() == []             # no CLI call
    assert snap(world.A.failed.id) == before and build_count() == n


async def test_iterate_cross_tenant_calls_nothing_writes_nothing(client, world, snap, build_count,
                                                                  fake_claude, monkeypatch):
    from code0.builds import iterate
    from code0.tenants import service

    gate_calls, storage_calls = [], []

    def gate(tenant, *a, **k):
        gate_calls.append(tenant)

    def storage():
        storage_calls.append(1)
        raise AssertionError("storage must not be read")

    monkeypatch.setattr(service, "require_claude_login", gate)
    monkeypatch.setattr(iterate, "get_storage", storage)
    unknown = await call(client, "POST", f"/api/builds/{UNKNOWN_ID}/iterate", world.B.editor,
                         BODY["iterate"])
    before, n = snap(world.A.succeeded.id), build_count()
    r = await call(client, "POST", f"/api/builds/{world.A.succeeded.id}/iterate", world.B.editor,
                   BODY["iterate"])
    assert_unknown_404(r, unknown)
    assert gate_calls == [] and storage_calls == []
    assert fake_claude.calls() == []
    assert snap(world.A.succeeded.id) == before and build_count() == n


async def test_create_ignores_a_tenant_body_field(client, world):
    r = await call(client, "POST", "/api/builds", world.B.editor,
                   {"idea": "a shared grocery list for a flat", "tenant": "smalltech",
                    "created_by": str(world.A.editor.user_id)})
    assert r.status_code == 201, r.text
    with session_scope() as s:
        build = s.get(Build, r.json()["id"])
        assert build.tenant == "acme"
        creator = s.get(User, build.created_by)
        assert (creator.tenant, creator.id) == ("acme", world.B.editor.user_id)
    listed = await call(client, "GET", "/api/builds", world.A.viewer)
    assert r.json()["id"] not in {x["id"] for x in listed.json()["builds"]}


async def test_me_is_the_sessions_own_user(client, world):
    r = await call(client, "GET", "/api/me", world.B.editor)
    body = r.json()
    assert body["tenant"] == "acme" and body["owner_tenant"] is False
    assert body["user"]["email"] == world.B.editor.email
    assert world.A.editor.email not in r.text
    mine = (await call(client, "GET", "/api/me", world.A.editor)).json()
    assert (mine["tenant"], mine["owner_tenant"]) == ("smalltech", True)


async def test_prefs_change_only_the_sessions_own_row(client, world):
    r = await call(client, "PUT", "/api/me/prefs", world.B.editor, {"notify_default": True})
    assert r.status_code == 200 and r.json() == {"prefs": {"notify_default": True}}
    with session_scope() as s:
        flags = {u.email: u.notify_default for u in s.execute(select(User)).scalars()}
    assert flags.pop(world.B.editor.email) is True
    assert not any(flags.values()), flags       # nobody else's row (A's people, B's admin/viewer)
