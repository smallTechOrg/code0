"""Phase 5 slice 5F (M8 + M10): ``builds.lifecycle.ALLOWED`` / ``transition`` — every (from, to) pair
against spec/data.md → "Build lifecycle → allowed edges"; ``worker_ops._succeed`` / ``_pause`` through
the state machine; the ``queue`` facade still exposes every name the existing tests use (real Postgres).
"""

from __future__ import annotations

import itertools
import re
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from code0 import questions
from code0.builds import cards, dispatcher, lifecycle, queue, worker_ops
from code0.db.engine import session_scope
from code0.db.models import Build, BuildStatus, Event, QuestionCard, utcnow

# Round 2 R3 adds two statuses and their edges for ``repo_change`` builds only (tests/unit/builds/
# test_lifecycle_repo.py); an ``mvp`` build keeps exactly the R2 table below.
R3_STATUSES = {"awaiting_approval", "publishing"}
ALL = [s.value for s in BuildStatus if s.value not in R3_STATUSES]

# spec/data.md → "Allowed edges (Phase 5, M8)", written out independently of ALLOWED
SPEC_EDGES = {
    "intake": {"queued", "cancelled", "failed"},
    "queued": {"running", "cancelled", "failed"},
    "running": {"waiting", "paused", "queued", "succeeded", "failed", "cancelled"},
    "waiting": {"running", "paused", "queued", "succeeded", "failed", "cancelled"},
    "paused": {"running", "queued", "failed", "cancelled"},
    "failed": {"queued"},
    "succeeded": set(),
    "cancelled": set(),
}


def _snapshot(build_id: str) -> tuple:
    with session_scope() as s:
        b = s.get(Build, build_id)
        evs = s.execute(select(Event.seq, Event.kind, Event.title).where(Event.build_id == build_id)
                        .order_by(Event.seq)).all()
        return (b.status, b.last_seq, b.updated_at, tuple(evs))


def test_allowed_table_is_the_spec_table():
    """The R2 rows of ``ALLOWED`` minus the R3-only edges are the R2 spec table; R3 adds its two statuses."""
    table = {k.value: {v.value for v in vs if (k, v) not in lifecycle.R3_EDGES}
             for k, vs in lifecycle.ALLOWED.items() if k.value not in R3_STATUSES}
    assert table == SPEC_EDGES
    assert set(lifecycle.ALLOWED) == set(BuildStatus)


@pytest.mark.parametrize("frm, to", list(itertools.product(ALL, ALL)))
def test_every_pair(make_build, frm, to):
    b = make_build(status=frm)
    before = _snapshot(b.id)
    with session_scope() as s:
        build = lifecycle.lock_build(s, b.id)
        applied = lifecycle.transition(s, build, to, title="edge test", why="x")
    after = _snapshot(b.id)
    if to in SPEC_EDGES[frm]:
        assert applied is True
        assert after[0] == to and after[1] == before[1] + 1
        with session_scope() as s:
            ev = s.execute(select(Event).where(Event.build_id == b.id, Event.seq == after[1])).scalar_one()
            assert (ev.kind, ev.title) == ("status", "edge test")
            assert ev.detail == {"status": to, "from": frm, "why": "x"}
    else:
        assert applied is False
        assert after == before          # no row change, no event


def test_paused_to_paused_is_refused(make_build):
    b = make_build(status="paused")
    with session_scope() as s:
        assert lifecycle.transition(s, lifecycle.lock_build(s, b.id), "paused") is False
    assert _snapshot(b.id)[1] == 0


def test_unknown_status_is_refused(make_build):
    b = make_build(status="running")
    with session_scope() as s:
        assert lifecycle.transition(s, lifecycle.lock_build(s, b.id), "exploded") is False
    assert not lifecycle.allowed("nonsense", "running")
    assert not lifecycle.allowed("running", None)


def test_finish_refuses_a_terminal_build_and_writes_nothing(make_build):
    b = make_build(status="succeeded")
    before = _snapshot(b.id)
    with session_scope() as s:
        assert lifecycle.finish(s, lifecycle.lock_build(s, b.id), "failed", failure_kind="internal",
                                reason="x") is False
    assert _snapshot(b.id) == before
    with session_scope() as s:
        assert s.get(Build, b.id).finished_at is None and s.get(Build, b.id).failure_kind is None


# ---- worker_ops through the state machine ---------------------------------------------------------------


def _card(build_id: str) -> QuestionCard:
    with session_scope() as s:
        card = questions.create_card(s, build_id, "build", [
            {"id": "q1", "text": "Which?", "multi": False,
             "options": [{"label": "A", "description": "", "default": True}]}])
        s.flush()
        s.expunge(card)
        return card


def test_succeed_from_waiting_cancels_the_pending_card_and_needs_you_goes(make_build):
    """The ask-bridge give-up case: the agent finished while its question was still open."""
    from code0.builds import routes

    b = make_build(status="waiting", bridge_token_hash="h")
    card = _card(b.id)
    with session_scope() as s:
        build = lifecycle.lock_build(s, b.id)
        assert routes.detail_dict(s, build)["needs_you"] is True
        r = worker_ops.transition(s, build, {"to": "succeeded", "result_summary": "CODE0_DONE phase=1"})
    assert r == {"applied": True, "status": "succeeded"}
    with session_scope() as s:
        build = s.get(Build, b.id)
        assert s.get(QuestionCard, card.id).status == "cancelled"
        assert routes.detail_dict(s, build)["needs_you"] is False
        assert (build.demo_status, build.bundle_kind) == ("ready", "repo")
        assert build.bridge_token_hash == "retired:h"


@pytest.mark.parametrize("status", ["queued", "paused", "intake", "failed"])
def test_succeed_from_a_status_without_that_edge_is_refused(make_build, status):
    b = make_build(status=status)
    before = _snapshot(b.id)
    with session_scope() as s:
        r = worker_ops.transition(s, lifecycle.lock_build(s, b.id), {"to": "succeeded"})
    assert r == {"applied": False, "status": status}
    assert _snapshot(b.id) == before
    with session_scope() as s:
        build = s.get(Build, b.id)
        assert (build.demo_status, build.finished_at, build.bundle_kind) == ("none", None, None)


def test_pause_from_paused_is_applied_false_and_writes_nothing(make_build):
    b = make_build(status="paused", paused_until=utcnow() + timedelta(minutes=5))
    before = _snapshot(b.id)
    resets = utcnow() + timedelta(hours=1)
    with session_scope() as s:
        r = worker_ops.transition(s, lifecycle.lock_build(s, b.id),
                                  {"to": "paused", "resets_at": resets.isoformat()})
    assert r == {"applied": False, "status": "paused", "paused_budget_s": 0}
    assert _snapshot(b.id) == before


@pytest.mark.parametrize("status", ["running", "waiting"])
def test_pause_answers_exit_true(make_build, status):
    b = make_build(status=status)
    resets = utcnow() + timedelta(hours=1)
    with session_scope() as s:
        r = worker_ops.transition(s, lifecycle.lock_build(s, b.id),
                                  {"to": "paused", "resets_at": resets.isoformat()})
    assert r == {"applied": True, "status": "paused", "paused_budget_s": 24 * 3600, "exit": True}


def test_card_answer_moves_waiting_back_to_running_through_the_state_machine(make_build, make_user):
    user = make_user()
    b = make_build(status="waiting")
    card = _card(b.id)
    with session_scope() as s:
        build = lifecycle.lock_build(s, b.id)
        cards.answer_card(s, build, s.get(QuestionCard, card.id), answers=None, let_code0_decide=True,
                          user_id=user.id, user_name="Ana")
    with session_scope() as s:
        assert s.get(Build, b.id).status == "running"


def test_open_build_question_only_while_running(make_build):
    from code0.errors import AppError

    b = make_build(status="paused")
    data = questions.AskUserInput.model_validate({
        "questions": [{"question": "Which?", "options": [{"label": "A", "description": ""},
                                                          {"label": "B", "description": ""}],
                       "default": ["A"]}]})
    with pytest.raises(AppError) as e, session_scope() as s:
        cards.open_build_question(s, lifecycle.lock_build(s, b.id), data)
    assert e.value.code == "conflict"


# ---- the M10 split: queue is a facade ------------------------------------------------------------------

TESTS = Path(__file__).resolve().parents[2]


def _names_used_by_tests() -> set[str]:
    names: set[str] = set()
    for path in TESTS.rglob("*.py"):
        text = path.read_text(encoding="utf-8", errors="replace")
        if not re.search(r"from code0\.builds import [^\n]*\bqueue\b|import code0\.builds\.queue", text):
            continue
        names |= set(re.findall(r"(?<![\w.])queue\.([A-Za-z_][A-Za-z0-9_]*)", text))
        if re.search(r"\bqueue as q\b", text):
            names |= set(re.findall(r"(?<![\w.])q\.([A-Za-z_][A-Za-z0-9_]*)", text))
    names |= set(re.findall(r'setattr\(queue, "([A-Za-z_]+)"',
                            "".join(p.read_text(errors="replace") for p in TESTS.rglob("*.py"))))
    return names - {"py"}


def test_queue_facade_exposes_every_name_the_tests_use():
    used = _names_used_by_tests()
    assert {"Dispatcher", "lock_build", "enqueue", "set_status", "finish", "CANCEL_GRACE_S"} <= used
    missing = sorted(n for n in used if not hasattr(queue, n))
    assert missing == []


def test_queue_facade_reexports_the_split_modules_objects():
    assert queue.Dispatcher is dispatcher.Dispatcher
    assert queue.transition is lifecycle.transition
    assert queue.answer_card is cards.answer_card
    assert queue.finish is lifecycle.finish and queue.lock_build is lifecycle.lock_build


def test_setting_a_name_on_the_facade_reaches_the_owning_module(monkeypatch):
    monkeypatch.setattr(queue, "CANCEL_GRACE_S", 0.25)
    monkeypatch.setattr(queue, "ON_BUILD_CREATED", ["x"])
    assert dispatcher.CANCEL_GRACE_S == 0.25
    assert lifecycle.ON_BUILD_CREATED == ["x"]
    monkeypatch.undo()
    assert dispatcher.CANCEL_GRACE_S == 15.0 and lifecycle.ON_BUILD_CREATED == []


def test_worker_ops_no_longer_imports_queue():
    src = (Path(worker_ops.__file__)).read_text()
    assert "from . import queue" not in src and "queue." not in src
    assert "from .worker_ops import" not in Path(dispatcher.__file__).read_text()


def test_the_old_set_status_name_is_checked_too(make_build):
    from code0.errors import AppError

    b = make_build(status="succeeded")
    before = _snapshot(b.id)
    with pytest.raises(AppError) as e, session_scope() as s:
        queue.set_status(s, lifecycle.lock_build(s, b.id), "running")
    assert e.value.code == "conflict"
    assert _snapshot(b.id) == before
    with session_scope() as s:
        ev = queue.set_status(s, lifecycle.lock_build(s, make_build(status="queued").id), "running")
        assert ev.kind == "status" and ev.detail["status"] == "running"
