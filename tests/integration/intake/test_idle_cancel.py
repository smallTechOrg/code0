"""Slice 5E (M2): an intake nobody continued for ``CODE0_INTAKE_IDLE_DAYS`` (7) is cancelled — by
``intake.service.cancel_idle`` and the tick's hourly part (spec/architecture.md → "Background work while
scaled to zero" → Idle intakes; spec/data.md lifecycle ``intake → cancelled``)."""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from sqlalchemy import select

from code0.db.engine import session_scope
from code0.db.models import Build, Event, QuestionCard, utcnow
from code0.intake import service

TITLE = "Cancelled — nobody continued the intake for 7 days"


@pytest.fixture(autouse=True)
def _fresh_tick_state():
    from code0.builds import tick

    tick.reset_state()
    yield
    _drain_intake()
    tick.reset_state()


def _drain_intake() -> None:
    """A tick with ``wait_intake=False`` may have started intake rounds (an idle build with no card is
    actionable): let them end inside this test, never in the next one's environment."""
    from code0.intake import loop

    assert loop.wait_in_flight(30)
    loop.shutdown()


def _card(build_id: str, status: str, *, created_ago: timedelta, answered_ago: timedelta | None = None,
          error: str | None = None) -> None:
    now = utcnow()
    with session_scope() as s:
        s.add(QuestionCard(id=uuid.uuid4(), build_id=build_id, source="intake", round=1, questions=[],
                           status=status, error=error, deadline_at=now - created_ago + timedelta(minutes=5),
                           created_at=now - created_ago,
                           answered_at=(now - answered_ago) if answered_ago is not None else None))


def _old_build(make_build, days: float = 8, status: str = "intake"):
    then = utcnow() - timedelta(days=days)
    return make_build(status=status, created_at=then, updated_at=then)


def _row(build_id: str) -> Build:
    with session_scope() as s:
        b = s.get(Build, build_id)
        s.expunge(b)
        return b


def _cards(build_id: str) -> list[str]:
    with session_scope() as s:
        return list(s.execute(select(QuestionCard.status).where(QuestionCard.build_id == build_id)
                              .order_by(QuestionCard.created_at)).scalars())


def _events(build_id: str) -> list[tuple[str, str]]:
    with session_scope() as s:
        return [(e.kind, e.title) for e in s.execute(
            select(Event).where(Event.build_id == build_id).order_by(Event.seq)).scalars()]


def test_an_intake_untouched_for_7_days_is_cancelled_with_the_title(make_build):
    b = _old_build(make_build)
    _card(b.id, "pending", created_ago=timedelta(days=8))
    assert service.cancel_idle() == [b.id]
    row = _row(b.id)
    assert row.status == "cancelled" and row.finished_at is not None
    assert _cards(b.id) == ["cancelled"]                       # its pending card is cancelled
    evs = _events(b.id)
    assert ("status", TITLE) in evs and ("cancelled", TITLE) in evs
    assert service.cancel_idle() == []                         # idempotent


def test_an_error_card_intake_leaves_this_way_too(make_build):
    b = _old_build(make_build, days=10)
    _card(b.id, "error", created_ago=timedelta(days=9), error=service.ERROR_PREFIX + ": x")
    assert service.cancel_idle() == [b.id]
    assert _row(b.id).status == "cancelled"
    assert _cards(b.id) == ["error"]


def test_recent_activity_keeps_the_intake(make_build):
    no_cards = _old_build(make_build)
    recent_card = _old_build(make_build)
    _card(recent_card.id, "pending", created_ago=timedelta(days=2))
    recent_answer = _old_build(make_build)
    _card(recent_answer.id, "answered", created_ago=timedelta(days=9), answered_ago=timedelta(days=1))
    recent_update = make_build(status="intake", created_at=utcnow() - timedelta(days=30),
                               updated_at=utcnow() - timedelta(days=6))
    old_but_queued = _old_build(make_build, days=30, status="queued")
    assert service.cancel_idle() == [no_cards.id]
    for b in (recent_card, recent_answer, recent_update):
        assert _row(b.id).status == "intake"
    assert _row(old_but_queued.id).status == "queued"


def test_the_boundary_is_the_setting(make_build, monkeypatch):
    from code0.config import reset_settings

    monkeypatch.setenv("CODE0_INTAKE_IDLE_DAYS", "1")
    reset_settings()
    b = _old_build(make_build, days=1.5)
    keep = _old_build(make_build, days=0.5)
    assert service.cancel_idle() == [b.id]
    assert ("status", "Cancelled — nobody continued the intake for 1 day") in _events(b.id)
    assert _row(keep.id).status == "intake"


def test_an_invalid_idle_setting_refuses_to_load(monkeypatch):
    from pydantic import ValidationError

    from code0.config import get_settings, reset_settings

    monkeypatch.setenv("CODE0_INTAKE_IDLE_DAYS", "0")
    reset_settings()
    with pytest.raises(ValidationError, match="intake_idle_days"):
        get_settings()


def test_the_tick_cancels_idle_intakes_at_most_once_per_hour(make_build):
    from code0.builds import tick

    first = _old_build(make_build)
    r = tick.run_tick(budget_s=5, wait_intake=False)
    assert r.cancelled_idle == 1 and _row(first.id).status == "cancelled"
    second = _old_build(make_build)
    r = tick.run_tick(budget_s=5, wait_intake=False)
    assert r.cancelled_idle == 0 and _row(second.id).status == "intake"     # within the hour
    tick.reset_state()                                                      # an hour later
    assert tick.run_tick(budget_s=5, wait_intake=False).cancelled_idle == 1
    assert _row(second.id).status == "cancelled"


def test_the_nudge_never_runs_the_hourly_part(make_build):
    from code0.builds import tick

    b = _old_build(make_build)
    r = tick.run_tick(budget_s=5, wait_intake=False, hourly=False)
    assert r.cancelled_idle == 0 and r.pruned == 0 and _row(b.id).status == "intake"
