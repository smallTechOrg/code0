"""``POST /api/builds`` Phase-3 options (slice 3A; spec/api.md): ``answer_timeout_min`` (validated,
stored, drives every card's deadline — intake round cards with the fake CLI) and ``notify`` (defaults
to and is stored back as ``users.notify_default``)."""

from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest

from code0.builds import queue
from code0.db.engine import session_scope
from code0.db.models import Build, User
from code0.intake import loop, routes

IDEA = "a booking page for our meeting rooms"


def _row(build_id: str) -> Build:
    with session_scope() as s:
        b = s.get(Build, build_id)
        s.expunge(b)
        return b


def _notify_default(user_id) -> bool:
    with session_scope() as s:
        return s.get(User, user_id).notify_default


async def _create(client, who, **body):
    return await client.post("/api/builds", json={"idea": IDEA, **body},
                             headers=who.cookie_header | who.headers)


@pytest.fixture
def no_hook(monkeypatch):
    monkeypatch.setattr(queue, "ON_BUILD_CREATED", [])


# ---- happy path: real intake round (fake CLI) → card deadline = created_at + 5 min ------------------


async def test_timeout_5_gives_intake_card_a_5_minute_deadline(client, sign_in, scenario, rounds,
                                                               monkeypatch, h):
    rounds(2, 6)
    scenario(round_1="e2e/round_1.json")
    monkeypatch.setattr(queue, "ON_BUILD_CREATED", [])
    routes.register_hook()  # round 1 runs in the request's background task, as in the live app
    e = sign_in("editor")
    r = await _create(client, e, answer_timeout_min=5)
    assert r.status_code == 201, r.text
    body = r.json()
    assert (body["answer_timeout_min"], body["answer_timeout_custom"]) == (5.0, True)
    assert _row(body["id"]).answer_timeout_min == 5.0
    await asyncio.to_thread(loop.wait_in_flight, 15)
    detail = (await client.get(f"/api/builds/{body['id']}", headers=e.cookie_header)).json()
    [card] = detail["cards"]
    assert card["source"] == "intake" and card["status"] == "pending"
    [row] = h.cards(body["id"])
    assert row.deadline_at - row.created_at == timedelta(minutes=5)


async def test_null_timeout_uses_the_setting_for_intake_cards(client, sign_in, scenario, rounds,
                                                              monkeypatch, h):
    from code0.config import reset_settings

    monkeypatch.setenv("CODE0_ANSWER_TIMEOUT_MIN", "30")
    reset_settings()
    rounds(2, 6)
    scenario(round_1="e2e/round_1.json")
    monkeypatch.setattr(queue, "ON_BUILD_CREATED", [])
    routes.register_hook()
    e = sign_in("editor")
    r = await _create(client, e, answer_timeout_min=None)
    assert r.status_code == 201, r.text
    assert (r.json()["answer_timeout_min"], r.json()["answer_timeout_custom"]) == (30.0, False)
    assert _row(r.json()["id"]).answer_timeout_min is None
    await asyncio.to_thread(loop.wait_in_flight, 15)
    [row] = h.cards(r.json()["id"])
    assert row.deadline_at - row.created_at == timedelta(minutes=30)


@pytest.mark.parametrize("minutes", [5, 15, 30, 60, 120, 240, 480])
async def test_every_allowed_value_is_accepted(client, sign_in, no_hook, minutes):
    e = sign_in("editor")
    r = await _create(client, e, answer_timeout_min=minutes)
    assert r.status_code == 201, r.text
    assert _row(r.json()["id"]).answer_timeout_min == float(minutes)


# ---- edge / error: values outside the list → 422, nothing created ---------------------------------


@pytest.mark.parametrize("bad", [7, 0, -5, 1000, 4.5, "5", "", True, [5], {"m": 5}])
async def test_timeout_outside_the_list_is_422_and_creates_nothing(client, sign_in, no_hook, bad):
    e = sign_in("editor")
    r = await _create(client, e, answer_timeout_min=bad)
    assert r.status_code == 422, r.text
    err = r.json()["error"]
    assert err["code"] == "validation"
    assert any(loc[-1] == "answer_timeout_min" for loc in
               (x["loc"] for x in err["detail"]["errors"]))
    with session_scope() as s:
        assert s.query(Build).count() == 0


@pytest.mark.parametrize("bad", ["yes", 1, "true"])
async def test_notify_must_be_a_boolean(client, sign_in, no_hook, bad):
    e = sign_in("editor")
    r = await _create(client, e, notify=bad)
    assert r.status_code == 422 and r.json()["error"]["code"] == "validation"


async def test_bad_idea_still_422_with_valid_options_and_default_untouched(client, sign_in,
                                                                           no_hook):
    e = sign_in("editor")
    r = await _create(client, e, idea="short", notify=True, answer_timeout_min=5)
    assert r.status_code == 422
    assert _notify_default(e.user_id) is False  # the failed request changed nothing


# ---- notify + users.notify_default (multi-interaction, state survives across requests) ------------


async def test_notify_defaults_to_and_updates_the_persons_last_choice(client, sign_in, no_hook):
    e = sign_in("editor")
    r1 = await _create(client, e)                     # omitted → notify_default (false)
    assert r1.json()["notify"] is False and _notify_default(e.user_id) is False
    r2 = await _create(client, e, notify=True)        # ticked → stored as the new default
    assert r2.json()["notify"] is True and _notify_default(e.user_id) is True
    b2 = _row(r2.json()["id"])
    assert b2.notify is True and b2.notify_cursor == b2.last_seq  # nothing before creation notifies
    r3 = await _create(client, e)                     # omitted again → remembered choice
    assert r3.json()["notify"] is True and _row(r3.json()["id"]).notify is True
    r4 = await _create(client, e, notify=False)       # unticked → remembered too
    assert r4.json()["notify"] is False and _notify_default(e.user_id) is False
    r5 = await _create(client, e, notify=None)        # explicit null = omitted
    assert r5.json()["notify"] is False


async def test_notify_default_is_per_person(client, sign_in, no_hook):
    a, b = sign_in("editor"), sign_in("editor")
    await _create(client, a, notify=True)
    assert _notify_default(a.user_id) is True and _notify_default(b.user_id) is False
    assert (await _create(client, b)).json()["notify"] is False
