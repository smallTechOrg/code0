"""Slice 5E (M2): ``intake.service.builds_needing_round`` is ONE SQL statement that agrees with the pure
``next_action`` (the reference) for every card combination — real Postgres (spec/architecture.md →
"Background work while scaled to zero" → M2)."""

from __future__ import annotations

import itertools
import uuid
from datetime import timedelta

import pytest
from sqlalchemy import event, select, update

from code0.db.engine import get_engine, session_scope
from code0.db.models import Build, QuestionCard, utcnow
from code0.intake import service

NOW = utcnow()
PAST = NOW - timedelta(minutes=5)
FUTURE = NOW + timedelta(days=365)     # never overdue, however late in the run the test executes

# name → card fields. ``deadline`` is required by the schema; only limit cards' deadlines matter.
KINDS = {
    "pending": dict(status="pending"),
    "pending_overdue": dict(status="pending", deadline=PAST),
    "answered": dict(status="answered"),
    "answered_consumed": dict(status="answered", consumed=PAST),
    "assumed": dict(status="assumed"),
    "assumed_consumed": dict(status="assumed", consumed=PAST),
    "error": dict(status="error", error="code0 couldn't prepare the next questions: x"),
    "limit_due": dict(status="error", error=service.LIMIT_PREFIX + ", intake continues ~09:30",
                      deadline=PAST, context="usage_limit:1"),
    "limit_future": dict(status="error", error=service.LIMIT_PREFIX + ", intake continues ~10:30",
                         deadline=FUTURE, context="usage_limit:0"),
    "limit_wording_only": dict(status="error", error=service.LIMIT_PREFIX + ", intake continues ~09:30",
                               deadline=PAST),
    # LIKE wildcards in the marker must not match (``_`` is a wildcard): not a limit card
    "wildcard_marker": dict(status="error", error="x", deadline=PAST, context="usageXlimit:1"),
    "cancelled": dict(status="cancelled"),
    "build_pending": dict(status="pending", source="build"),
    "build_answered": dict(status="answered", source="build"),
}

# The existing ``next_action`` table (tests/unit/intake/test_service_rules.py::test_next_action).
EXISTING_TABLE = [
    [], ["pending"], ["answered_consumed", "pending"], ["answered"], ["assumed"],
    ["answered_consumed"], ["error"], ["limit_future"], ["limit_due"], ["limit_wording_only"],
    ["cancelled"], ["build_pending"],
]


def _combos() -> list[tuple[str, ...]]:
    names = list(KINDS)
    out = [tuple(c) for c in EXISTING_TABLE]
    for n in (0, 1, 2):
        out.extend(itertools.combinations(names, n))
    # a few three-card histories (round 1 consumed, then the latest state)
    for last in ("pending", "answered", "assumed", "error", "limit_due", "limit_future", "cancelled"):
        out.append(("answered_consumed", "assumed_consumed", last))
    return out


def _insert(make_build, combo: tuple[str, ...]) -> str:
    b = make_build(status="intake")
    with session_scope() as s:
        for i, name in enumerate(combo, start=1):
            f = KINDS[name]
            s.add(QuestionCard(id=uuid.uuid4(), build_id=b.id, source=f.get("source", "intake"),
                               round=i, questions=[], status=f["status"], error=f.get("error"),
                               context=f.get("context"), deadline_at=f.get("deadline", FUTURE),
                               created_at=NOW - timedelta(minutes=10 - i),
                               consumed_at=f.get("consumed")))
    return b.id


def _expected(build_id: str) -> bool:
    with session_scope() as s:
        cards = list(s.execute(select(QuestionCard).where(QuestionCard.build_id == build_id)
                               .order_by(QuestionCard.created_at)).scalars())
        return service.next_action(cards, NOW) == "round"


def test_sql_agrees_with_next_action_for_every_card_combination(make_build):
    combos = _combos()
    ids = {_insert(make_build, combo): combo for combo in combos}
    expected = {bid for bid in ids if _expected(bid)}
    got = set(service.builds_needing_round(NOW, limit=len(ids) + 10))
    wrong = {ids[b]: (b in expected) for b in expected ^ got}
    assert not wrong, f"SQL disagrees with next_action (combo → next_action says round): {wrong}"
    # sanity: both outcomes are exercised
    assert expected and len(expected) < len(ids)


def test_existing_table_cases_one_by_one(make_build):
    for combo in EXISTING_TABLE:
        bid = _insert(make_build, tuple(combo))
        assert (bid in service.builds_needing_round(NOW, limit=1000)) == _expected(bid), combo


def test_only_intake_builds_count_and_order_and_limit(make_build):
    other = make_build(status="queued")
    first = _insert(make_build, ())
    second = _insert(make_build, ("assumed",))
    _insert(make_build, ("pending",))
    assert service.builds_needing_round(NOW) == [first, second]      # oldest first
    assert service.builds_needing_round(NOW, limit=1) == [first]
    assert other.id not in service.builds_needing_round(NOW)


def test_a_live_intake_lease_hides_the_build_and_an_expired_one_does_not(make_build):
    bid = _insert(make_build, ())
    with session_scope() as s:
        s.execute(update(Build).where(Build.id == bid).values(intake_lease_until=NOW + timedelta(seconds=60)))
    assert bid not in service.builds_needing_round(NOW)
    with session_scope() as s:
        s.execute(update(Build).where(Build.id == bid).values(intake_lease_until=NOW - timedelta(seconds=1)))
    assert bid in service.builds_needing_round(NOW)


def test_empty_database_gives_an_empty_list():
    assert service.builds_needing_round(NOW) == []


def _tick_statements() -> list[str]:
    from code0.intake import loop

    statements: list[str] = []

    def count(conn, cursor, statement, params, context, executemany):
        statements.append(statement)

    engine = get_engine()
    event.listen(engine, "before_cursor_execute", count)
    try:
        assert loop.tick(lambda _bid: pytest.fail("nobody needs a round")) == []
    finally:
        event.remove(engine, "before_cursor_execute", count)
    return statements


def test_statement_count_is_constant_however_many_builds_wait_on_people(make_build):
    """50 intake builds with a pending card (waiting on a person) cost the same as 1: one intake tick
    issues a constant number of statements (counted with a SQLAlchemy event hook)."""
    _insert(make_build, ("pending",))
    one = _tick_statements()
    for _ in range(49):
        _insert(make_build, ("pending",))
    _insert(make_build, ("error",))            # an error card waits for Retry: free as well
    fifty = _tick_statements()
    assert len(fifty) == len(one), (one, fifty)
    selects = [s for s in fifty if s.lstrip().upper().startswith("SELECT")]
    # expire_overdue's candidate read + the one actionable query
    assert len(selects) == 2, fifty
