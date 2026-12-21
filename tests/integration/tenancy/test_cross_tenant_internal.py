"""R2-C — ``/internal`` across tenants: the per-build bridge token, the one-time claim code, storage
grants confined to ``builds/<id>/``, local blob URLs bound to one key, and the Google-signed callers
(tick, demos) that a session cookie never satisfies."""

from __future__ import annotations

import pytest

from .conftest import CROSS_TENANT_MATRIX


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def calls(build, card_id: str):
    """Every bridge endpoint that takes a bridge token, with a body each one would accept."""
    return [
        ("POST", "questions", {"context": "c", "questions": [
            {"question": "Which?", "options": [{"label": "a", "description": "a"},
                                               {"label": "b", "description": "b"}],
             "multi_select": False, "default": ["a"]}]}),
        ("GET", f"questions/{card_id}", None),
        ("POST", f"questions/{card_id}/assume", None),
        ("POST", "finished", None),
        ("POST", "heartbeat", None),
        ("GET", "state", None),
        ("POST", "events", {"events": [{"kind": "note", "title": "intruder", "idem": "x-1"}]}),
        ("GET", "events?since=0", None),
        ("POST", "session", {"claude_session_id": "stolen"}),
        ("POST", "claude-status", {"state": "near_limit", "resets_at": None, "message": "", "shape": 1}),
        ("POST", "transition", {"to": "cancelled"}),
        ("POST", "checkpoint", {"head": "a" * 40}),
        ("POST", "storage/grants", {"ops": [{"method": "GET", "key": f"builds/{build.id}/state.json"}]}),
    ]


def _route_key(method: str, tail: str) -> str:
    tail = tail.split("?")[0]
    for part in tail.split("/"):
        if len(part) == 36 and part.count("-") == 4:
            tail = tail.replace(part, "{card_id}")
    return f"{method} /internal/builds/{{build_id}}/{tail}"


async def test_bridge_endpoints_refuse_another_builds_token(client, world, snap):
    A, B = world.A, world.B
    mine = {_route_key(m, t) for m, t, _ in calls(A.running, A.card_id)}
    assert mine <= set(CROSS_TENANT_MATRIX), mine - set(CROSS_TENANT_MATRIX)
    for victim, thief in ((A, B), (B, A)):
        before = snap(victim.running.id)
        cards_before = snap(victim.intake.id)
        for method, tail, body in calls(victim.running, victim.card_id):
            r = await client.request(method, f"/internal/builds/{victim.running.id}/{tail}", json=body,
                                     headers=bearer(thief.token))
            assert r.status_code == 401, (method, tail, r.status_code, r.text)
            assert r.json()["error"]["code"] == "unauthenticated", (method, tail)
        assert snap(victim.running.id) == before            # byte-identical afterwards
        assert snap(victim.intake.id) == cards_before
    # no token, the claim code as a bearer, and the build's own token still behave as before
    for headers in ({}, bearer(A.claim), bearer("")):
        r = await client.post(f"/internal/builds/{A.running.id}/heartbeat", headers=headers)
        assert r.status_code == 401
    assert (await client.post(f"/internal/builds/{A.running.id}/heartbeat",
                              headers=bearer(A.token))).status_code == 200


async def test_claim_code_of_another_build_is_403(client, world, snap):
    A, B = world.A, world.B
    before = snap(A.running.id)
    r = await client.post(f"/internal/builds/{A.running.id}/claim", json={"execution": "local:4242"},
                          headers=bearer(B.claim))
    assert r.status_code == 403 and r.json()["error"]["code"] == "forbidden"
    r = await client.post(f"/internal/builds/{A.running.id}/claim", json={"execution": "local:4242"},
                          headers=bearer(B.token))            # a bridge token is not a claim code
    assert r.status_code == 403
    assert snap(A.running.id) == before                      # A's claim is still unused
    ok = await client.post(f"/internal/builds/{A.running.id}/claim", json={"execution": "local:4242"},
                           headers=bearer(A.claim))
    assert ok.status_code == 200, ok.text                    # …and still redeemable by A's worker


async def test_storage_grants_stay_under_the_builds_own_prefix(client, world):
    A, B = world.A, world.B
    for key in (f"builds/{A.succeeded.id}/repo.bundle", f"builds/{A.running.id}/state.json"):
        r = await client.post(f"/internal/builds/{B.running.id}/storage/grants", headers=bearer(B.token),
                              json={"ops": [{"method": "GET", "key": f"builds/{B.running.id}/state.json"},
                                            {"method": "GET", "key": key}]})
        assert r.status_code == 403, r.text
        assert r.json()["error"] == {"code": "forbidden",
                                     "message": "That storage key is outside this build.", "detail": {}}
        assert "grants" not in r.json()


async def test_local_blob_url_is_bound_to_one_key(client, world):
    from code0.storage import bundle_key, get_storage

    A, B = world.A, world.B
    key = f"builds/{B.running.id}/state.json"
    a_key = bundle_key(A.succeeded.id)
    grant_put = (await client.post(
        f"/internal/builds/{B.running.id}/storage/grants", headers=bearer(B.token),
        json={"ops": [{"method": "PUT", "key": key}]})).json()["grants"][0]
    assert (await client.put(grant_put["url"], content=b"{}")).status_code == 200
    grant = (await client.post(
        f"/internal/builds/{B.running.id}/storage/grants", headers=bearer(B.token),
        json={"ops": [{"method": "GET", "key": key}]})).json()["grants"][0]
    assert (await client.get(grant["url"])).content == b"{}"
    # the same signed query with the path edited to A's key: refused, and A's bytes never served
    # (spec/roadmap.md says 404; the route has always answered 403 for a bad signature — api.md)
    edited = grant["url"].replace(key, a_key)
    assert edited != grant["url"]
    r = await client.get(edited)
    assert r.status_code == 403 and r.content != get_storage().get_bytes(a_key)
    assert (await client.put(grant_put["url"].replace(key, a_key), content=b"evil")).status_code == 403
    assert get_storage().get_bytes(a_key) != b"evil"
    # a GET grant cannot PUT, and an unsigned URL is refused
    assert (await client.put(grant["url"], content=b"evil")).status_code == 403
    assert (await client.get(grant["url"].split("?")[0])).status_code == 403


async def test_tick_and_demos_lookup_refuse_a_session_cookie(client, world):
    A, B = world.A, world.B
    for who in (B.editor, B.admin, A.admin):                  # a session, even the owner tenant's admin
        r = await client.post("/internal/tick", headers=who.h)
        assert r.status_code == 401 and r.json()["error"]["code"] == "unauthenticated"
        r = await client.get(f"/internal/demos/{A.succeeded.id}?bundle=1", headers=who.h)
        assert r.status_code == 401
        assert A.succeeded.title not in r.text and "smalltech" not in r.text
    for path in ("/internal/tick",):
        assert (await client.post(path)).status_code == 401
    assert (await client.get(f"/internal/demos/{A.succeeded.id}")).status_code == 401


async def test_demos_lookup_answers_only_four_keys(client, world):
    from code0.auth.google_idtoken import local_token

    A, B = world.A, world.B
    for build in (A.succeeded, B.succeeded):
        r = await client.get(f"/internal/demos/{build.id}?bundle=1", headers=bearer(local_token()))
        assert r.status_code == 200, r.text
        body = r.json()
        assert set(body) == {"build_id", "ref", "kind", "bundle"}
        assert (body["build_id"], body["ref"], body["kind"]) == (build.id, None, "main")
        for secret in ("smalltech", "acme", "Smalltech Payroll", "Acme Rocket"):
            assert secret not in r.text, secret
