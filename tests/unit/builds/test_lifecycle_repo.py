"""R3-B — the repo-change lifecycle (spec/data.md → "Round 2 R3 — repo changes"): the R3 edges of
``lifecycle.ALLOWED`` are for ``kind = 'repo_change'`` only, a repo change never ``running → succeeded``,
the two new statuses hold no slot and retire the token, cancel is immediate from both, and the dispatcher
re-queues an interrupted plan session without a checkpoint (real Postgres, fake runner)."""

from __future__ import annotations

import itertools
import secrets

import pytest
from sqlalchemy import select

from code0.builds import lifecycle, queue
from code0.db.engine import session_scope
from code0.db.models import (SLOT_STATUSES, TERMINAL_STATUSES, Build, BuildStatus, Event, QuestionCard, RepoChange,
                              utcnow)

S = BuildStatus
R3_PAIRS = sorted(lifecycle.R3_EDGES)


@pytest.fixture
def make_change(make_build):
    def _make(status="queued", next_session="plan", tenant="smalltech", **fields) -> Build:
        b = make_build(kind="repo_change", status=status, skip_intake=True, scope="phase1",
                       bundle_kind="base", queued_at=utcnow(), tenant=tenant, **fields)
        with session_scope() as s:
            s.add(RepoChange(build_id=b.id, tenant=tenant, repo_full_name="acme/web", repo_id=7,
                             repo_url="https://github.com/acme/web", base_branch="main", base_sha="a" * 40,
                             branch=f"code0/{b.id}", request="make the header blue",
                             next_session=next_session, shots_key=secrets.token_urlsafe(32)))
        return b
    return _make


def _snapshot(build_id: str) -> tuple:
    with session_scope() as s:
        b = s.get(Build, build_id)
        evs = s.execute(select(Event.seq, Event.kind).where(Event.build_id == build_id)).all()
        return (b.status, b.last_seq, b.bridge_token_hash, tuple(evs))


def _go(build_id: str, to, **kw) -> bool:
    with session_scope() as s:
        return lifecycle.transition(s, lifecycle.lock_build(s, build_id), to, **kw)


def test_the_new_statuses_hold_no_slot_and_are_not_terminal():
    for st in (S.awaiting_approval, S.publishing):
        assert st not in SLOT_STATUSES and st not in TERMINAL_STATUSES
    assert [(a.value, b.value) for a, b in R3_PAIRS] == sorted([
        ("running", "awaiting_approval"), ("running", "publishing"), ("waiting", "publishing"),
        ("awaiting_approval", "queued"), ("awaiting_approval", "cancelled"), ("awaiting_approval", "failed"),
        ("publishing", "succeeded"), ("publishing", "failed"), ("publishing", "cancelled")])


@pytest.mark.parametrize("frm, to", R3_PAIRS, ids=lambda v: v.value)
def test_every_r3_edge_is_allowed_for_a_repo_change_and_refused_for_mvp(make_change, make_build, frm, to):
    change = make_change(status=frm.value, bridge_token_hash="h")
    assert _go(change.id, to, title="edge") is True
    with session_scope() as s:
        assert s.get(Build, change.id).status == to.value

    mvp = make_build(status=frm.value, bridge_token_hash="h")
    before = _snapshot(mvp.id)
    assert _go(mvp.id, to) is False
    assert _snapshot(mvp.id) == before          # nothing written
    with session_scope() as s:
        build = s.get(Build, mvp.id)
        with pytest.raises(Exception, match="not allowed"):
            lifecycle.set_status(s, build, to)
        assert not lifecycle.edge_ok(build, to)


@pytest.mark.parametrize("frm", ["running", "waiting"])
def test_a_repo_change_never_succeeds_from_running_or_waiting(make_change, make_build, frm):
    change = make_change(status=frm)
    before = _snapshot(change.id)
    assert _go(change.id, "succeeded") is False
    assert _snapshot(change.id) == before
    assert _go(make_build(status=frm).id, "succeeded") is True      # an mvp build still does


def test_a_repo_change_succeeds_only_from_publishing(make_change):
    c = make_change(status="publishing")
    assert _go(c.id, "succeeded") is True


def test_the_other_edges_are_unchanged_for_a_repo_change(make_change):
    for frm, to in itertools.product(["queued", "running", "waiting", "paused"], ["queued", "cancelled", "failed"]):
        if to in lifecycle.ALLOWED[S(frm)]:
            c = make_change(status=frm)
            assert _go(c.id, to) is True, (frm, to)


@pytest.mark.parametrize("to", ["awaiting_approval", "publishing"])
def test_entering_either_status_retires_the_token_keeps_the_pool_and_titles_the_event(make_change, to):
    c = make_change(status="running", bridge_token_hash="abc123", claude_pool="tenant:acme")
    assert _go(c.id, to) is True
    with session_scope() as s:
        b = s.get(Build, c.id)
        assert b.bridge_token_hash == "retired:abc123"
        assert b.claude_pool == "tenant:acme"
        ev = s.execute(select(Event).where(Event.build_id == c.id).order_by(Event.seq.desc())).scalars().first()
        assert ev.title == {"awaiting_approval": "Waiting for plan approval", "publishing": "Opening the pull request"}[to]
        assert ev.detail["status"] == to and ev.detail["from"] == "running"


def test_publishing_cancels_pending_cards(make_change):
    from code0 import questions

    c = make_change(status="waiting", bridge_token_hash="h")
    with session_scope() as s:
        card = questions.create_card(s, c.id, "build", [
            {"id": "q1", "text": "Which?", "multi": False, "options": [{"label": "A", "description": "", "default": True}]}])
        s.flush()
        card_id = card.id
    assert _go(c.id, "publishing") is True
    with session_scope() as s:
        assert s.get(QuestionCard, card_id).status == "cancelled"


def test_going_back_to_queued_clears_the_pool_and_keeps_the_next_session(make_change):
    c = make_change(status="awaiting_approval", claude_pool="owner")
    with session_scope() as s:
        s.get(RepoChange, c.id).next_session = "change"
    assert _go(c.id, "queued") is True
    with session_scope() as s:
        assert s.get(Build, c.id).claude_pool is None
        assert s.get(RepoChange, c.id).next_session == "change"


@pytest.mark.parametrize("status", ["awaiting_approval", "publishing"])
def test_cancel_is_immediate_from_either_status(make_change, status):
    c = make_change(status=status, bridge_token_hash="h")
    with session_scope() as s:
        assert queue.request_cancel(s, lifecycle.lock_build(s, c.id), "Ana") is True
    with session_scope() as s:
        b = s.get(Build, c.id)
        assert (b.status, b.cancel_requested) == ("cancelled", False) and b.finished_at is not None
        assert s.execute(select(Event.title).where(Event.build_id == c.id, Event.kind == "cancelled")).scalar() == "Cancelled by Ana"


@pytest.mark.parametrize("status", ["awaiting_approval", "publishing"])
async def test_cancel_over_http_answers_200(client, sign_in, make_change, make_user, status):
    editor = sign_in("editor")
    c = make_change(status=status, user=make_user(email="creator@smalltech.in"))
    r = await client.post(f"/api/builds/{c.id}/cancel", cookies=editor.cookies, headers=editor.headers)
    assert r.status_code == 200 and r.json()["status"] == "cancelled"


# ---- slot accounting and the dispatcher -------------------------------------------------------------


class FakeRunner:
    def __init__(self):
        self.started: list[str] = []
        self.alive: set[str] = set()

    def start(self, build_id, env):
        ref = f"local:{3000 + len(self.started)}"
        self.started.append(build_id)
        self.alive.add(ref)
        return ref

    def is_alive(self, ref):
        return ref in self.alive

    def stop(self, ref):
        self.alive.discard(ref)


@pytest.fixture
def runner():
    return FakeRunner()


@pytest.fixture
def dispatcher(runner):
    from code0.storage import get_storage

    return queue.Dispatcher(runner, storage=get_storage())


def _row(build_id) -> Build:
    with session_scope() as s:
        b = s.get(Build, build_id)
        s.expunge(b)
        return b


@pytest.mark.parametrize("to", ["awaiting_approval", "publishing"])
def test_the_slot_is_freed_and_the_next_queued_build_of_the_pool_dispatches(make_change, make_build, dispatcher, to):
    first = make_change(status="queued")
    second = make_build(status="queued", queued_at=utcnow())
    assert dispatcher.tick() == [first.id]
    assert _row(first.id).status == "running" and _row(second.id).status == "queued"
    pool = _row(first.id).claude_pool
    assert pool
    assert _go(first.id, to) is True
    assert dispatcher.dispatch() == [second.id]
    assert _row(second.id).status == "running"
    assert _row(first.id).claude_pool == pool and _row(first.id).status == to      # untouched by the dispatcher


def test_an_interrupted_plan_session_is_requeued_without_a_checkpoint(make_change, dispatcher, runner):
    c = make_change(status="queued", next_session="plan")
    assert dispatcher.tick() == [c.id]
    runner.alive.clear()
    dispatcher.watchdog()
    row = _row(c.id)
    assert (row.status, row.failure_kind, row.resume_attempts) == ("queued", None, 1)


def test_a_plan_session_stops_being_requeued_after_two_attempts(make_change, dispatcher, runner):
    c = make_change(status="queued", next_session="plan")
    for n in (1, 2):
        dispatcher.tick()
        runner.alive.clear()
        dispatcher.tick()
        assert _row(c.id).resume_attempts == n
    runner.alive.clear()
    dispatcher.tick()
    row = _row(c.id)
    assert (row.status, row.failure_kind) == ("failed", "interrupted")


def test_an_interrupted_change_session_without_a_checkpoint_fails(make_change, dispatcher, runner):
    c = make_change(status="queued", next_session="change")
    assert dispatcher.tick() == [c.id]
    runner.alive.clear()
    dispatcher.watchdog()
    row = _row(c.id)
    assert (row.status, row.failure_kind, row.resume_attempts) == ("failed", "interrupted", 0)


def test_server_failure_sentences_for_the_new_kinds():
    assert lifecycle.SERVER_FAILURES["plan_invalid"] == "code0 couldn't write a usable plan for this change."
    assert lifecycle.SERVER_FAILURES["no_changes"] == "code0 finished without changing anything."
    assert "publish_refused" in lifecycle.SERVER_FAILURES
