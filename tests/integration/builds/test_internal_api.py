"""Internal ask-bridge endpoints (bearer per-build token)."""

from __future__ import annotations

import pytest

from code0 import events
from code0.builds import queue
from code0.db.engine import session_scope
from code0.db.models import Build

ASK = {"context": "Need to pick the storage for uploads",
       "questions": [{"question": "Where should uploaded files live?",
                      "options": [{"label": "Local disk", "description": "simple"},
                                  {"label": "SQLite blobs", "description": "one file"}],
                      "multi_select": False, "default": ["Local disk"]}]}


@pytest.fixture
def running_build(make_build):
    def _make(status="running", token="tok-" + "a" * 40):
        b = make_build(status=status, bridge_token_hash=queue.hash_token(token))
        return b, {"Authorization": f"Bearer {token}"}
    return _make


def load(build_id) -> Build:
    with session_scope() as s:
        b = s.get(Build, build_id)
        s.expunge(b)
        return b


def evs(build_id):
    with session_scope() as s:
        return [(e.kind, e.title, e.detail) for e in events.since(s, build_id, 0)]


async def test_token_auth(client, running_build):
    b, auth = running_build()
    other, other_auth = running_build(token="tok-" + "b" * 40)
    url = f"/internal/builds/{b.id}/questions"
    for headers in ({}, {"Authorization": "Bearer wrong"}, {"Authorization": "Basic x"},
                    {"Authorization": "Bearer "}, other_auth):
        r = await client.post(url, json=ASK, headers=headers)
        assert r.status_code == 401 and r.json()["error"]["code"] == "unauthenticated"
    r = await client.post("/internal/builds/b_zzzzzzzzzz/questions", json=ASK, headers=auth)
    assert r.status_code == 401
    done, done_auth = running_build(status="succeeded", token="tok-" + "c" * 40)
    r = await client.post(f"/internal/builds/{done.id}/questions", json=ASK, headers=done_auth)
    assert r.status_code == 401  # valid only while the build is non-terminal
    nohash = (await client.post(f"/internal/builds/{b.id}/questions", json=ASK,
                                headers={"Authorization": "Bearer --"}))
    assert nohash.status_code == 401


async def test_ask_round_trip_answer_via_public_api(client, running_build, sign_in):
    b, auth = running_build()
    r = await client.post(f"/internal/builds/{b.id}/questions", json=ASK, headers=auth)
    assert r.status_code == 201, r.text
    card_id = r.json()["card_id"]
    assert r.json()["deadline_at"].endswith("+00:00")
    assert load(b.id).status == "waiting"
    kinds = evs(b.id)
    assert [k for k, _, _ in kinds] == ["status", "needs_you"]
    assert kinds[1][1] == "The build needs you: Need to pick the storage for uploads"
    assert kinds[1][2]["card_id"] == card_id
    state = (await client.get(f"/internal/builds/{b.id}/questions/{card_id}", headers=auth)).json()
    assert state == {"status": "pending", "answers": None, "answered_by_name": None}
    # a second ask while waiting is refused (build not running)
    r = await client.post(f"/internal/builds/{b.id}/questions", json=ASK, headers=auth)
    assert r.status_code == 409
    e = sign_in("editor")
    r = await client.post(f"/api/builds/{b.id}/questions/{card_id}/answer",
                          json={"answers": [{"question_id": "q1", "selected": ["SQLite blobs"]}]},
                          headers=e.cookie_header | e.headers)
    assert r.status_code == 200
    state = (await client.get(f"/internal/builds/{b.id}/questions/{card_id}", headers=auth)).json()
    assert state["status"] == "answered" and state["answered_by_name"] == "Editor"
    assert state["answers"] == [{"question_id": "q1", "selected": ["SQLite blobs"], "other": None,
                                 "assumed": False}]
    assert load(b.id).status == "running"
    # assume after an answer is a no-op returning the answered state
    r = await client.post(f"/internal/builds/{b.id}/questions/{card_id}/assume", headers=auth)
    assert r.json()["status"] == "answered"


async def test_assume_is_idempotent(client, running_build):
    b, auth = running_build()
    card_id = (await client.post(f"/internal/builds/{b.id}/questions", json=ASK, headers=auth)).json()["card_id"]
    r1 = await client.post(f"/internal/builds/{b.id}/questions/{card_id}/assume", headers=auth)
    assert r1.status_code == 200
    assert r1.json() == {"status": "assumed", "answered_by_name": None, "answers": [
        {"question_id": "q1", "selected": ["Local disk"], "other": None, "assumed": True}]}
    seq_after = load(b.id).last_seq
    r2 = await client.post(f"/internal/builds/{b.id}/questions/{card_id}/assume", headers=auth)
    assert r2.json() == r1.json() and load(b.id).last_seq == seq_after
    got = load(b.id)
    assert got.status == "running"
    assert got.assumptions == ["Where should uploaded files live? → Local disk"]
    assert ("assumed", "Assumed: Where should uploaded files live? → Local disk") in [
        (k, t) for k, t, _ in evs(b.id)]


async def test_ask_needs_running_build_and_valid_input(client, running_build):
    paused, auth = running_build(status="paused")
    r = await client.post(f"/internal/builds/{paused.id}/questions", json=ASK, headers=auth)
    assert r.status_code == 409 and r.json()["error"]["code"] == "conflict"
    b, auth2 = running_build(token="tok-" + "d" * 40)
    bad = {"context": "x", "questions": [{"question": "Q?", "options": [{"label": "only one"}],
                                          "default": ["only one"]}]}
    for payload in (bad, {"questions": []}, "not json"):
        kw = {"content": payload} if isinstance(payload, str) else {"json": payload}
        r = await client.post(f"/internal/builds/{b.id}/questions", headers=auth2, **kw)
        assert r.status_code == 422
        assert r.json()["error"]["message"].startswith("Invalid ask_user input")
    assert load(b.id).status == "running" and load(b.id).last_seq == 0


async def test_unknown_card_404(client, running_build):
    b, auth = running_build()
    import uuid

    for cid in (str(uuid.uuid4()), "nope"):
        assert (await client.get(f"/internal/builds/{b.id}/questions/{cid}", headers=auth)).status_code == 404
        assert (await client.post(f"/internal/builds/{b.id}/questions/{cid}/assume",
                                  headers=auth)).status_code == 404


async def test_bad_token_is_rejected_without_waiting_on_the_row_lock(client, running_build):
    """The token is checked before FOR UPDATE: a wrong-token caller never queues on the lock."""
    import asyncio

    b, _ = running_build()
    with session_scope() as s:
        queue.lock_build(s, b.id)   # hold the row lock for the duration of the request
        r = await asyncio.wait_for(
            client.get(f"/internal/builds/{b.id}/questions/00000000-0000-0000-0000-000000000000",
                       headers={"Authorization": "Bearer wrong"}), timeout=5)
        assert r.status_code == 401 and r.json()["error"]["code"] == "unauthenticated"
