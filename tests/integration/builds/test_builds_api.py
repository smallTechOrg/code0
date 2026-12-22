"""Public builds API over HTTP (ASGI client, real Postgres)."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest

from code0 import events, questions
from code0.builds import queue
from code0.claude import limits
from code0.db.engine import session_scope
from code0.db.models import Build, QuestionCard, utcnow

THINKING = "SECRET-THINKING-should-never-leak"
ASSISTANT_TEXT = "RAW-ASSISTANT-TEXT-should-never-leak"

Q = [{"id": "q1", "text": "Where should files live?", "multi": False,
      "options": [{"label": "Local disk", "description": "simple", "default": True},
                  {"label": "SQLite blobs", "description": "one file", "default": False}]},
     {"id": "q2", "text": "Which pages?", "multi": True,
      "options": [{"label": "List", "description": "", "default": True},
                  {"label": "Detail", "description": "", "default": False}]}]


def add_card(build_id, source="build", **kw):
    with session_scope() as s:
        card = questions.create_card(s, build_id, source, Q, **kw)
        return str(card.id)


def load(build_id) -> Build:
    with session_scope() as s:
        b = s.get(Build, build_id)
        s.expunge(b)
        return b


# ---- create --------------------------------------------------------------------------------------


async def test_create_build_201_detail_and_hook(client, sign_in, monkeypatch):
    called = []
    monkeypatch.setattr(queue, "ON_BUILD_CREATED", [called.append])
    e = sign_in("editor")
    r = await client.post("/api/builds", json={"idea": "a booking page for our meeting rooms"},
                          headers=e.cookie_header | e.headers)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["status"] == "intake" and body["scope"] == "phase1" and body["stage"] == "intake"
    assert body["idea"] == "a booking page for our meeting rooms"
    assert body["created_by"]["name"] == "Editor" and body["cards"] == [] and body["last_seq"] == 1
    assert body["queue_position"] is None and body["needs_you"] is False
    assert called == [body["id"]]
    b = load(body["id"])
    assert b.tenant == "smalltech" and b.created_by == e.user_id
    r2 = await client.post("/api/builds", json={"idea": "a todo list for the team", "scope": "full",
                                               "skip_intake": True}, headers=e.cookie_header | e.headers)
    assert r2.json()["scope"] == "full" and load(r2.json()["id"]).skip_intake is True


@pytest.mark.parametrize("payload", [{"idea": "short"}, {"idea": "x" * 4001}, {},
                                     {"idea": "a valid idea text", "scope": "everything"}])
async def test_create_build_validation(client, sign_in, payload):
    e = sign_in("editor")
    r = await client.post("/api/builds", json=payload, headers=e.cookie_header | e.headers)
    assert r.status_code == 422 and r.json()["error"]["code"] == "validation"


async def test_create_build_auth(client, sign_in):
    body = {"idea": "a booking page for rooms"}
    assert (await client.post("/api/builds", json=body)).status_code == 401
    v = sign_in("viewer")
    r = await client.post("/api/builds", json=body, headers=v.cookie_header | v.headers)
    assert r.status_code == 403 and r.json()["error"]["code"] == "forbidden"
    e = sign_in("editor")
    r = await client.post("/api/builds", json=body, headers=e.cookie_header)
    assert r.status_code == 403 and r.json()["error"]["code"] == "csrf"


# ---- list / detail -------------------------------------------------------------------------------


async def test_list_newest_first_tenant_scoped_with_positions_and_needs_you(client, sign_in,
                                                                            make_build, make_user):
    v = sign_in("viewer")
    older = make_build(idea="first idea " + "y" * 200)
    with session_scope() as s:
        queue.enqueue(s, older.id)
    newer = make_build(idea="second idea here")
    with session_scope() as s:
        queue.enqueue(s, newer.id)
    asking = make_build(idea="third idea asking")
    add_card(asking.id, source="intake", round=1)
    make_build(idea="other tenant idea", tenant="othertenant",
               user=make_user(email="x@o.in", tenant="othertenant"))
    r = await client.get("/api/builds", headers=v.cookie_header)
    rows = r.json()["builds"]
    assert [b["id"] for b in rows] == [asking.id, newer.id, older.id]
    by_id = {b["id"]: b for b in rows}
    assert by_id[older.id]["queue_position"] == 1 and by_id[newer.id]["queue_position"] == 2
    assert by_id[asking.id]["needs_you"] is True and by_id[asking.id]["queue_position"] is None
    assert len(by_id[older.id]["idea_excerpt"]) <= 120 and by_id[older.id]["idea_excerpt"].endswith("…")
    assert set(by_id[older.id]) == {
        "id", "title", "idea_excerpt", "status", "stage", "scope", "created_by", "created_at",
        "queued_at", "started_at", "finished_at", "paused_seconds", "paused_until",
        "queue_position", "needs_you", "demo_url",
        "notify", "retry_count", "partial_demo_url",  # Phase 3 (3A)
        "revision", "root_build_id", "parent_build_id", "origin",  # Phase 4 (4A)
        "kind", "repo"}  # Round 2 R3
    r = await client.get("/api/builds?status=queued&limit=1", headers=v.cookie_header)
    assert [b["id"] for b in r.json()["builds"]] == [newer.id]
    r = await client.get("/api/builds?status=nope", headers=v.cookie_header)
    assert r.status_code == 422
    assert (await client.get("/api/builds")).status_code == 401


async def test_detail_404_for_other_tenant_and_unknown(client, sign_in, make_build, make_user):
    v = sign_in("viewer")
    other = make_build(tenant="othertenant", user=make_user(email="o@o.in", tenant="othertenant"))
    assert (await client.get(f"/api/builds/{other.id}", headers=v.cookie_header)).status_code == 404
    r = await client.get("/api/builds/b_zzzzzzzzzz", headers=v.cookie_header)
    assert r.status_code == 404 and r.json()["error"]["code"] == "not_found"


async def test_detail_never_exposes_raw_transcript(client, sign_in, make_build):
    v = sign_in("viewer")
    ok = make_build(status="succeeded", started_at=utcnow() - timedelta(minutes=10),
                    finished_at=utcnow(), demo_status="ready", output_tail=f"{THINKING}\n{ASSISTANT_TEXT}")
    failed = make_build(status="failed", failure_kind="max_turns",
                        failure_reason="The build ran out of steps before finishing.",
                        output_tail="line 1\nline 2")
    with session_scope() as s:
        events.append(s, ok.id, "stage", "Writing the spec", {"stage": "spec"})
        events.append(s, ok.id, "demo_ready", "Demo ready", {"url": f"/apps/{ok.id}/"})
    r = await client.get(f"/api/builds/{ok.id}", headers=v.cookie_header)
    body = r.json()
    assert body["output_tail"] is None and THINKING not in r.text and ASSISTANT_TEXT not in r.text
    assert body["demo_url"] == f"http://127.0.0.1:8002/apps/{ok.id}/" and body["last_seq"] == 2   # Phase 5: demos origin
    assert body["timers"]["total_s"] >= 599 and body["timers"]["stages"][0]["stage"] == "spec"
    r = await client.get(f"/api/builds/{failed.id}", headers=v.cookie_header)
    assert r.json()["output_tail"] == "line 1\nline 2" and r.json()["failure_kind"] == "max_turns"


# ---- cancel --------------------------------------------------------------------------------------


async def test_cancel_queued_now_running_later_terminal_conflict(client, sign_in, make_build):
    e, v = sign_in("editor"), sign_in("viewer")
    q = make_build()
    with session_scope() as s:
        queue.enqueue(s, q.id)
    running = make_build(status="running")
    r = await client.post(f"/api/builds/{q.id}/cancel", headers=v.cookie_header | v.headers)
    assert r.status_code == 403
    r = await client.post(f"/api/builds/{q.id}/cancel", headers=e.cookie_header | e.headers)
    assert r.status_code == 200 and r.json()["status"] == "cancelled"
    r = await client.post(f"/api/builds/{q.id}/cancel", headers=e.cookie_header | e.headers)
    assert r.status_code == 409 and r.json()["error"]["code"] == "conflict"
    r = await client.post(f"/api/builds/{running.id}/cancel", headers=e.cookie_header | e.headers)
    assert r.status_code == 202 and r.json()["status"] == "running"
    assert load(running.id).cancel_requested is True


# ---- Claude status -------------------------------------------------------------------------------


async def test_claude_status(client, sign_in):
    v = sign_in("viewer")
    r = await client.get("/api/claude/status", headers=v.cookie_header)
    assert r.json() == {"state": "ok", "resets_at": None, "message": "", "login": "owner",
                      "shared": False}
    resets = utcnow() + timedelta(hours=2)
    with session_scope() as s:
        limits.apply_pool_signal(s, "owner", limits.LimitSignal("limit", 1, resets), tz="UTC")
    body = (await client.get("/api/claude/status", headers=v.cookie_header)).json()
    assert body["state"] == "limited" and body["resets_at"] == resets.isoformat()
    assert (body["login"], body["shared"]) == ("owner", False)
    assert body["message"].startswith("Usage limit hit, resumes ~")
    with session_scope() as s:
        limits.apply_pool_signal(s, "owner", limits.LimitSignal("limit", 1, utcnow() - timedelta(seconds=1)))
    assert (await client.get("/api/claude/status", headers=v.cookie_header)).json()["state"] == "ok"
    assert (await client.get("/api/claude/status")).status_code == 401


# ---- answers -------------------------------------------------------------------------------------


async def test_answer_build_card_resumes_build(client, sign_in, make_build):
    e = sign_in("editor")
    b = make_build(status="waiting")
    card_id = add_card(b.id)
    url = f"/api/builds/{b.id}/questions/{card_id}/answer"
    body = {"answers": [{"question_id": "q1", "selected": ["SQLite blobs"]},
                        {"question_id": "q2", "selected": ["List", "Detail"], "other": "Admin page"}]}
    r = await client.post(url, json=body, headers=e.cookie_header | e.headers)
    assert r.status_code == 200, r.text
    card = r.json()
    assert card["status"] == "answered" and card["answered_by"] == {"name": "Editor"}
    assert card["answers"][0]["selected"] == ["SQLite blobs"] and card["answers"][1]["other"] == "Admin page"
    got = load(b.id)
    assert got.status == "running"
    with session_scope() as s:
        evs = [(x.kind, x.title, x.detail) for x in events.since(s, b.id, 0)]
    assert evs[0][0] == "answered" and evs[0][1].startswith("Answered by Editor: Where should files live? → SQLite blobs")
    assert evs[1][0] == "status" and evs[1][2]["status"] == "running"
    # idempotent: a second answer (or let code0 decide) is a conflict, nothing changes
    r = await client.post(url, json=body, headers=e.cookie_header | e.headers)
    assert r.status_code == 409 and r.json()["error"]["code"] == "conflict"
    r = await client.post(url, json={"let_code0_decide": True}, headers=e.cookie_header | e.headers)
    assert r.status_code == 409
    assert load(b.id).last_seq == 2


async def test_let_code0_decide_applies_defaults_and_records_assumption(client, sign_in, make_build):
    e = sign_in("editor")
    b = make_build(status="waiting", assumptions=["Single team"])
    card_id = add_card(b.id)
    r = await client.post(f"/api/builds/{b.id}/questions/{card_id}/answer",
                          json={"let_code0_decide": True}, headers=e.cookie_header | e.headers)
    assert r.status_code == 200
    card = r.json()
    assert card["status"] == "assumed"
    assert [a["selected"] for a in card["answers"]] == [["Local disk"], ["List"]]
    assert all(a["assumed"] for a in card["answers"])
    got = load(b.id)
    assert got.status == "running"
    assert got.assumptions == ["Single team", "Where should files live? → Local disk; Which pages? → List"]
    with session_scope() as s:
        first = events.since(s, b.id, 0)[0]
    assert first.kind == "assumed" and first.title.startswith("Assumed: Where should files live?")


async def test_answer_waits_for_all_pending_build_cards(client, sign_in, make_build):
    e = sign_in("editor")
    b = make_build(status="waiting")
    c1, _c2 = add_card(b.id), add_card(b.id)
    r = await client.post(f"/api/builds/{b.id}/questions/{c1}/answer", json={"let_code0_decide": True},
                          headers=e.cookie_header | e.headers)
    assert r.status_code == 200 and load(b.id).status == "waiting"


@pytest.mark.parametrize("body", [
    {"answers": [{"question_id": "q1", "selected": ["Nope"]}, {"question_id": "q2", "selected": ["List"]}]},
    {"answers": [{"question_id": "q1", "selected": ["Local disk"]}]},
    {"answers": [{"question_id": "q1", "selected": []}, {"question_id": "q2", "selected": ["List"]}]},
    {"answers": [{"question_id": "q1", "selected": ["Local disk", "SQLite blobs"]},
                 {"question_id": "q2", "selected": ["List"]}]},
    {},
    {"answers": [], "let_code0_decide": True},
])
async def test_answer_validation_422_keeps_card_pending(client, sign_in, make_build, body):
    e = sign_in("editor")
    b = make_build(status="waiting")
    card_id = add_card(b.id)
    r = await client.post(f"/api/builds/{b.id}/questions/{card_id}/answer", json=body,
                          headers=e.cookie_header | e.headers)
    assert r.status_code == 422 and r.json()["error"]["code"] == "validation"
    with session_scope() as s:
        assert s.get(QuestionCard, __import__("uuid").UUID(card_id)).status == "pending"
    assert load(b.id).status == "waiting"


async def test_answer_auth_and_not_found(client, sign_in, make_build):
    v, e = sign_in("viewer"), sign_in("editor")
    b = make_build(status="waiting")
    card_id = add_card(b.id)
    url = f"/api/builds/{b.id}/questions/{card_id}/answer"
    r = await client.post(url, json={"let_code0_decide": True}, headers=v.cookie_header | v.headers)
    assert r.status_code == 403
    r = await client.post(url, json={"let_code0_decide": True}, headers=e.cookie_header)
    assert r.status_code == 403 and r.json()["error"]["code"] == "csrf"
    for bad in (f"/api/builds/{b.id}/questions/not-a-uuid/answer",
                f"/api/builds/{b.id}/questions/{__import__('uuid').uuid4()}/answer",
                f"/api/builds/b_zzzzzzzzzz/questions/{card_id}/answer"):
        r = await client.post(bad, json={"let_code0_decide": True}, headers=e.cookie_header | e.headers)
        assert r.status_code == 404


async def test_answer_intake_card_keeps_intake_status(client, sign_in, make_build):
    e = sign_in("editor")
    b = make_build(status="intake")
    card_id = add_card(b.id, source="intake", round=1, ack="Nice idea.")
    r = await client.post(f"/api/builds/{b.id}/questions/{card_id}/answer",
                          json={"answers": [{"question_id": "q1", "selected": ["Local disk"]},
                                            {"question_id": "q2", "selected": ["List"]}]},
                          headers=e.cookie_header | e.headers)
    assert r.status_code == 200 and r.json()["round"] == 1 and r.json()["ack"] == "Nice idea."
    assert load(b.id).status == "intake"


# ---- SSE -----------------------------------------------------------------------------------------


def parse_sse(text: str) -> list[dict]:
    out = []
    for block in text.split("\n\n"):
        lines = [ln for ln in block.splitlines() if ln and not ln.startswith(":")]
        if not lines:
            continue
        fields = dict(ln.split(": ", 1) for ln in lines)
        out.append({"id": int(fields["id"]), "event": fields["event"], "data": json.loads(fields["data"])})
    return out


@pytest.fixture
def quick_sse(monkeypatch):
    from code0.builds import routes

    monkeypatch.setattr(routes, "SSE_POLL_S", 0.05)
    monkeypatch.setattr(routes, "SSE_CLOSE_AFTER_TERMINAL_S", 0.1)


async def test_sse_backfill_since_and_last_event_id_then_closes(client, sign_in, make_build, quick_sse):
    v = sign_in("viewer")
    b = make_build(status="running")
    with session_scope() as s:
        for i in range(1, 5):
            events.append(s, b.id, "progress", f"{i} of 5 steps done", {"k": i})
        queue.set_status(s, queue.lock_build(s, b.id), "cancelled")
    r = await client.get(f"/api/builds/{b.id}/events?since=2", headers=v.cookie_header)
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
    got = parse_sse(r.text)
    assert [e["id"] for e in got] == [3, 4, 5]
    assert got[0]["event"] == "highlight"
    assert set(got[0]["data"]) == {"seq", "kind", "title", "detail", "created_at"}
    assert got[-1]["data"]["detail"]["status"] == "cancelled"
    # Last-Event-ID wins when larger than ?since
    r = await client.get(f"/api/builds/{b.id}/events?since=1",
                         headers=v.cookie_header | {"Last-Event-ID": "4"})
    assert [e["id"] for e in parse_sse(r.text)] == [5]
    # garbage cursor → from the start
    r = await client.get(f"/api/builds/{b.id}/events?since=abc", headers=v.cookie_header)
    assert [e["id"] for e in parse_sse(r.text)] == [1, 2, 3, 4, 5]


async def test_sse_reconnect_at_or_past_terminal_event_gets_204(client, sign_in, make_build, quick_sse):
    """EventSource auto-reconnects after the server's close: a finished build with nothing newer
    than the cursor must answer 204 (stops reconnecting), never an endless poll."""
    import asyncio

    v = sign_in("viewer")
    b = make_build(status="running")
    with session_scope() as s:
        events.append(s, b.id, "progress", "1 of 2 steps done", {})
        queue.set_status(s, queue.lock_build(s, b.id), "succeeded")   # seq 2 = terminal
    for headers in ({"Last-Event-ID": "2"}, {"Last-Event-ID": "9"}):
        r = await asyncio.wait_for(client.get(f"/api/builds/{b.id}/events",
                                              headers=v.cookie_header | headers), timeout=5)
        assert r.status_code == 204 and r.text == ""
    r = await asyncio.wait_for(client.get(f"/api/builds/{b.id}/events?since=2",
                                          headers=v.cookie_header), timeout=5)
    assert r.status_code == 204
    # a still-running build with nothing new keeps streaming (not 204)
    live = make_build(status="running")
    from code0.builds import routes
    gen = routes.event_stream(live.id, 0)
    assert await gen.__anext__() == ": connected\n\n"
    await gen.aclose()


async def test_sse_replay_past_terminal_event_then_closes(client, sign_in, make_build, quick_sse):
    """Events after the terminal status (e.g. a late note) replay from a cursor past the terminal
    event, then the stream closes — it must not wait forever for a terminal event it never sees."""
    import asyncio

    v = sign_in("viewer")
    b = make_build(status="running")
    with session_scope() as s:
        events.append(s, b.id, "progress", "1 of 2 steps done", {})
        queue.set_status(s, queue.lock_build(s, b.id), "failed")       # seq 2 = terminal
        events.append(s, b.id, "note", "Logs archived", {})              # seq 3, after terminal
    r = await asyncio.wait_for(client.get(f"/api/builds/{b.id}/events",
                                          headers=v.cookie_header | {"Last-Event-ID": "2"}),
                               timeout=5)
    assert r.status_code == 200
    assert [e["id"] for e in parse_sse(r.text)] == [3]
    # full replay through the terminal event closes too
    r = await asyncio.wait_for(client.get(f"/api/builds/{b.id}/events", headers=v.cookie_header),
                               timeout=5)
    assert [e["id"] for e in parse_sse(r.text)] == [1, 2, 3]


async def test_sse_auth_and_tenant(client, sign_in, make_build, make_user):
    v = sign_in("viewer")
    other = make_build(tenant="othertenant", user=make_user(email="o@o.in", tenant="othertenant"))
    assert (await client.get(f"/api/builds/{other.id}/events", headers=v.cookie_header)).status_code == 404
    assert (await client.get(f"/api/builds/{other.id}/events")).status_code == 401


async def test_event_stream_pings_and_streams_live(make_build, monkeypatch):
    from code0.builds import routes

    monkeypatch.setattr(routes, "SSE_POLL_S", 0.02)
    monkeypatch.setattr(routes, "SSE_PING_S", 0.05)
    monkeypatch.setattr(routes, "SSE_CLOSE_AFTER_TERMINAL_S", 0.05)
    b = make_build(status="running")
    gen = routes.event_stream(b.id, 0)
    assert await gen.__anext__() == ": connected\n\n"
    assert await gen.__anext__() == ": ping\n\n"   # nothing yet → keep-alive
    with session_scope() as s:
        events.append(s, b.id, "commit", "Committed: phase-1: skeleton", {})
    chunk = await gen.__anext__()
    while chunk.startswith(":"):
        chunk = await gen.__anext__()
    assert chunk.startswith("id: 1\nevent: highlight\ndata: ")
    with session_scope() as s:
        queue.set_status(s, queue.lock_build(s, b.id), "failed")
    rest = [c async for c in gen]  # ends after the terminal event + grace
    assert any(c.startswith("id: 2\n") for c in rest)
