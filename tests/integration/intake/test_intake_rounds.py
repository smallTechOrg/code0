"""Intake rounds end to end with the fake CLI + real Postgres (spec/capabilities/intake.md criteria)."""

from __future__ import annotations

import asyncio
import json
import shutil
import time
from datetime import timedelta
from pathlib import Path

from sqlalchemy import update

from code0.builds import queue
from code0.db.engine import session_scope
from code0.db.models import QuestionCard
from code0.intake import loop, routes, service
from code0.intake.schema import MUST_BRIEF_LAST, TRANSCRIPT_SKIPPED

FIX = Path(__file__).resolve().parents[2] / "fixtures" / "intake"


# ---- happy path: HTTP create → round 1 → answer → round 2 → answer → brief → queued ---------------


async def test_create_build_rounds_then_brief_queued(client, sign_in, scenario, rounds,
                                                     fake_claude, monkeypatch, h):
    rounds(2, 6)
    scenario(round_1="e2e/round_1.json", round_2="e2e/round_2.json", brief="e2e/brief.json")
    monkeypatch.setattr(queue, "ON_BUILD_CREATED", [])
    routes.register_hook()
    e = sign_in("editor")
    t0 = time.monotonic()
    r = await client.post("/api/builds", json={"idea": "a booking page for our meeting rooms"},
                          headers=e.cookie_header | e.headers)
    assert r.status_code == 201, r.text
    bid = r.json()["id"]
    await asyncio.to_thread(loop.wait_in_flight, 15)   # the round runs on the intake executor (M1)
    detail = (await client.get(f"/api/builds/{bid}", headers=e.cookie_header)).json()
    assert time.monotonic() - t0 < 2.0
    [c1] = detail["cards"]
    assert c1["source"] == "intake" and c1["round"] == 1 and c1["status"] == "pending"
    assert [q["text"] for q in c1["questions"]] == ["What can people book?", "How long is a booking?"]
    assert c1["ack"].startswith("A booking page for meeting rooms")
    assert detail["needs_you"] is True and detail["status"] == "intake"
    assert h.load(bid).intake_round == 1
    kinds = [ev["kind"] for ev in h.evs(bid)]
    assert kinds == ["status", "intake_round"]

    # Person answers round 1 (1D's public endpoint) → loop tick → round 2.
    r = await client.post(f"/api/builds/{bid}/questions/{c1['id']}/answer",
                          json={"answers": [{"question_id": "q1", "selected": ["Desks"],
                                             "other": "phone booths"},
                                            {"question_id": "q2", "selected": ["Whole day"]}]},
                          headers=e.cookie_header | e.headers)
    assert r.status_code == 200, r.text
    # R1-S: the answer itself submitted the next round (no tick needed)
    assert await asyncio.to_thread(loop.wait_in_flight, 15)
    cs = h.cards(bid)
    assert [(c.round, c.status) for c in cs] == [(1, "answered"), (2, "pending")]
    assert cs[0].consumed_at is not None and len(cs[1].questions) == 3
    prompt2 = fake_claude.calls()[1]["stdin"]
    assert "This is round 2" in prompt2 and "a booking page for our meeting rooms" in prompt2
    assert "Round 1 — Q: What can people book? → A: Desks; Other: <user_text>phone booths</user_text>" in prompt2
    assert "Round 1 — Q: How long is a booking? → A: Whole day" in prompt2

    # Nothing to do while the card is pending.
    assert loop.tick() == [] and len(fake_claude.calls()) == 2

    h.answer(bid, e.user_id)
    assert loop.tick() == [bid]
    b = h.load(bid)
    assert b.status == "queued" and b.title == "RoomBook" and b.brief.startswith("What: a booking page")
    assert b.phase1_path.startswith("Open the page") and b.stage == "queued"
    assert "No email notifications in Phase 1" in b.assumptions
    prompt3 = fake_claude.calls()[2]["stdin"]
    assert "Round 1 — Q: What can people book?" in prompt3 and "Round 2 — Q: Who can make a booking?" in prompt3
    tail = [(ev["kind"], ev["title"]) for ev in h.evs(bid)][-3:]
    assert tail[0][0] == "answered" or tail[0][0] == "intake_round"
    assert tail[1] == ("brief_ready", "Brief ready: RoomBook")
    assert tail[2][0] == "status" and tail[2][1] == "Queued (#1)"
    assert all(c.consumed_at is not None for c in h.cards(bid))
    # Every call was an intake call with the intake argv (no tools, json output).
    for call in fake_claude.calls():
        assert call["argv"][call["argv"].index("--output-format") + 1] == "json"
        assert "--tools" in call["argv"]
    detail = (await client.get(f"/api/builds/{bid}", headers=e.cookie_header)).json()
    assert detail["queue_position"] == 1 and detail["brief"].startswith("What: a booking page")
    assert loop.tick() == []


# ---- repair ------------------------------------------------------------------------------------------


def test_overlong_ack_gets_exactly_one_repair(new_build, scenario, fake_claude, h):
    d = scenario(call_1="overlong_ack_round.json")
    # The repair reply is the real spike envelope, verbatim.
    (d / "call_2.json").write_text(json.dumps({"_envelope": json.loads(
        (FIX / "spike_round.json").read_text())}))
    bid = new_build("a shared grocery list for flatmates")
    assert service.run_round(bid) == "questions"
    calls = fake_claude.calls()
    assert len(calls) == 2
    repair = calls[1]["stdin"]
    assert "could not be used" in repair and "ack" in repair and "at most 200 characters" in repair
    assert "This is round 1" in repair  # the original instructions are re-sent (stateless)
    [c] = h.cards(bid)
    assert c.status == "pending" and len(c.questions) == 4 and len(c.ack) <= 200


def test_invalid_twice_sets_error_then_retry_reruns(new_build, scenario, fake_claude, h):
    d = scenario(call_1="not_json.json", call_2="not_json.json")
    bid = new_build()
    assert service.run_round(bid) == "error"
    assert len(fake_claude.calls()) == 2
    [c] = h.cards(bid)
    assert c.status == "error" and c.round == 1 and c.questions == []
    assert c.error.startswith(service.ERROR_PREFIX) and "didn't match" in c.error
    assert h.load(bid).status == "intake"
    # The loop never retries a plain error by itself.
    assert loop.tick() == [] and len(fake_claude.calls()) == 2
    shutil.copy(FIX / "e2e" / "round_1.json", d / "call_3.json")
    assert service.run_round(bid, retry=True) == "questions"
    [c] = h.cards(bid)
    assert c.status == "pending" and c.round == 1 and c.error is None


async def test_retry_endpoint(client, sign_in, new_build, scenario, fake_claude, h):
    d = scenario(call_1="auth_error.json")
    bid = new_build()
    assert service.run_round(bid) == "error"
    [c] = h.cards(bid)
    assert "isn't signed in" in c.error and len(fake_claude.calls()) == 1  # CLI error: no repair
    e = sign_in("editor")
    v = sign_in("viewer")
    r = await client.post(f"/api/builds/{bid}/intake/retry", headers=v.cookie_header | v.headers)
    assert r.status_code == 403
    r = await client.post(f"/api/builds/{bid}/intake/retry", headers=e.cookie_header)
    assert r.status_code == 403 and r.json()["error"]["code"] == "csrf"
    r = await client.post("/api/builds/b_nosuchbuild/intake/retry", headers=e.cookie_header | e.headers)
    assert r.status_code == 404
    shutil.copy(FIX / "e2e" / "round_1.json", d / "call_2.json")
    r = await client.post(f"/api/builds/{bid}/intake/retry", headers=e.cookie_header | e.headers)
    assert r.status_code == 202, r.text
    await asyncio.to_thread(loop.wait_in_flight, 15)   # the round runs on the intake executor (M1)
    [c] = h.cards(bid)
    assert c.status == "pending" and c.round == 1
    # Nothing in error any more → 409.
    r = await client.post(f"/api/builds/{bid}/intake/retry", headers=e.cookie_header | e.headers)
    assert r.status_code == 409 and r.json()["error"]["code"] == "conflict"


async def test_retry_other_tenant_404(client, sign_in, make_user, scenario, h):
    from code0.builds import queue as q

    scenario(call_1="not_json.json", call_2="not_json.json")
    other = make_user(email="x@other.org", name="X", tenant="other")

    class U:
        tenant = "other"
        user_id = other.id

    with session_scope() as s:
        bid = q.create_build(s, U, "an idea from another tenant").id
    assert service.run_round(bid) == "error"
    e = sign_in("editor")
    r = await client.post(f"/api/builds/{bid}/intake/retry", headers=e.cookie_header | e.headers)
    assert r.status_code == 404


# ---- answers: viewer, let code0 decide, timeout -------------------------------------------------


async def test_viewer_cannot_answer_intake_card(client, sign_in, new_build, scenario, h):
    scenario(round_1="e2e/round_1.json")
    bid = new_build()
    service.run_round(bid)
    [c] = h.cards(bid)
    v = sign_in("viewer")
    r = await client.post(f"/api/builds/{bid}/questions/{c.id}/answer",
                          json={"let_code0_decide": True}, headers=v.cookie_header | v.headers)
    assert r.status_code == 403
    assert h.cards(bid)[0].status == "pending"
    assert loop.tick() == []


def test_deadline_passed_assumes_defaults_and_asks_next(new_build, scenario, fake_claude, h, rounds):
    rounds(2, 6)
    scenario(round_1="e2e/round_1.json", round_2="e2e/round_2.json")
    bid = new_build()
    service.run_round(bid)
    with session_scope() as s:
        s.execute(update(QuestionCard).where(QuestionCard.build_id == bid)
                  .values(deadline_at=QuestionCard.created_at - timedelta(seconds=1)))
    assert loop.tick() == [bid]
    c1, c2 = h.cards(bid)
    assert c1.status == "assumed" and c1.answered_by is None
    assert [a["selected"] for a in c1.answers] == [["Meeting rooms"], ["30-minute slots"]]
    assert all(a["assumed"] for a in c1.answers)
    assumed = [ev for ev in h.evs(bid) if ev["kind"] == "assumed"]
    assert len(assumed) == 1
    assert assumed[0]["title"] == ("Assumed: What can people book? → Meeting rooms; "
                                   "How long is a booking? → 30-minute slots")
    assert c2.round == 2 and c2.status == "pending"
    prompt2 = fake_claude.calls()[1]["stdin"]
    assert "→ A: Meeting rooms [assumed default]" in prompt2
    assert h.load(bid).assumptions == [assumed[0]["title"].removeprefix("Assumed: ")]


async def test_let_code0_decide_then_next_round(client, sign_in, new_build, scenario, h, rounds):
    rounds(2, 6)
    scenario(round_1="e2e/round_1.json", round_2="e2e/round_2.json")
    bid = new_build()
    service.run_round(bid)
    [c] = h.cards(bid)
    e = sign_in("editor")
    r = await client.post(f"/api/builds/{bid}/questions/{c.id}/answer",
                          json={"let_code0_decide": True}, headers=e.cookie_header | e.headers)
    assert r.status_code == 200 and r.json()["status"] == "assumed"
    # R1-S: the answer itself submitted the next round (no tick needed)
    assert await asyncio.to_thread(loop.wait_in_flight, 15)
    assert [(c.round, c.status) for c in h.cards(bid)] == [(1, "assumed"), (2, "pending")]


# ---- bounds + skip ----------------------------------------------------------------------------------


def test_max_round_forces_brief_and_never_beyond(new_build, scenario, fake_claude, h, rounds):
    rounds(1, 2)
    scenario(round_1="e2e/round_1.json", round_2="e2e/round_2.json", brief="e2e/brief.json")
    bid = new_build()
    assert service.run_round(bid) == "questions"
    h.answer(bid, h.load(bid).created_by)
    assert loop.tick() == [bid]
    calls = fake_claude.calls()
    assert len(calls) == 2 and MUST_BRIEF_LAST in calls[1]["stdin"]
    assert "This is round 2" in calls[1]["stdin"]
    assert h.load(bid).status == "queued"
    assert loop.tick() == [] and len(fake_claude.calls()) == 2


def test_questions_on_last_round_repaired_then_error(new_build, scenario, fake_claude, h, rounds):
    rounds(1, 2)
    scenario(call_1="e2e/round_1.json", call_2="e2e/round_2.json", call_3="e2e/round_2.json")
    bid = new_build()
    service.run_round(bid)
    h.answer(bid, h.load(bid).created_by)
    loop.tick()
    calls = fake_claude.calls()
    assert len(calls) == 3 and "last allowed round" in calls[2]["stdin"]
    cs = h.cards(bid)
    assert [c.status for c in cs] == ["answered", "error"] and cs[1].round == 2
    assert h.load(bid).intake_round == 1  # a 3rd round was never created


async def test_just_build_it_one_call_brief_queued(client, sign_in, scenario, fake_claude,
                                                   monkeypatch, h):
    scenario(round_1="e2e/round_1.json", brief="e2e/brief.json")
    monkeypatch.setattr(queue, "ON_BUILD_CREATED", [])
    routes.register_hook()
    e = sign_in("editor")
    r = await client.post("/api/builds", json={"idea": "a booking page for our meeting rooms",
                                               "skip_intake": True},
                          headers=e.cookie_header | e.headers)
    bid = r.json()["id"]
    await asyncio.to_thread(loop.wait_in_flight, 15)   # the round runs on the intake executor (M1)
    [call] = fake_claude.calls()
    assert TRANSCRIPT_SKIPPED in call["stdin"] and MUST_BRIEF_LAST in call["stdin"]
    b = h.load(bid)
    assert b.status == "queued" and b.title == "RoomBook" and h.cards(bid) == []
    kinds = [(ev["kind"], ev["title"]) for ev in h.evs(bid)]
    assert ("assumed", "Assumed: Rooms are seeded with three sample rooms; "
                       "No email notifications in Phase 1") in kinds
    assert kinds[-2] == ("brief_ready", "Brief ready: RoomBook") and kinds[-1][0] == "status"


async def test_http_errors(client, sign_in, fake_claude, monkeypatch):
    monkeypatch.setattr(queue, "ON_BUILD_CREATED", [])
    routes.register_hook()
    e = sign_in("editor")
    r = await client.post("/api/builds", json={"idea": "short"}, headers=e.cookie_header | e.headers)
    assert r.status_code == 422 and fake_claude.calls() == []
    v = sign_in("viewer")
    r = await client.post("/api/builds", json={"idea": "a booking page for rooms"},
                          headers=v.cookie_header | v.headers)
    assert r.status_code == 403 and fake_claude.calls() == []
