"""builds/queue.py — lifecycle, queue, dispatcher, watchdog, recovery (real Postgres, fake runner)."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from code0 import events, questions
from code0.builds import queue
from code0.claude import limits
from code0.config import reset_settings
from code0.db.engine import session_scope
from code0.db.models import Build, ClaudePoolStatus, Event, QuestionCard, utcnow
from code0.errors import AppError


class FakeRunner:
    def __init__(self):
        self.started: list[tuple[str, dict]] = []
        self.stopped: list[str] = []
        self.alive: set[str] = set()
        self.fail = False

    def start(self, build_id, env):
        if self.fail:
            raise queue.RunnerError("boom")
        ref = f"local:{1000 + len(self.started)}"
        self.started.append((build_id, dict(env)))
        self.alive.add(ref)
        return ref

    def is_alive(self, ref):
        return ref in self.alive

    def stop(self, ref):
        self.stopped.append(ref)
        self.alive.discard(ref)


@pytest.fixture
def runner():
    return FakeRunner()


@pytest.fixture
def dispatcher(runner):
    return queue.Dispatcher(runner)


def load(build_id) -> Build:
    with session_scope() as s:
        b = s.get(Build, build_id)
        s.expunge(b)
        return b


def kinds(build_id) -> list[tuple[str, str]]:
    with session_scope() as s:
        return [(e.kind, e.title) for e in events.since(s, build_id, 0)]


def user_of(u):
    return SimpleNamespace(tenant=u.tenant, user_id=u.id)


@pytest.fixture
def queued(make_build):
    def _make(tenant="smalltech", **fields):
        b = make_build(tenant=tenant, **fields)
        with session_scope() as s:
            queue.enqueue(s, b.id)
        return b
    return _make


# ---- create / enqueue -----------------------------------------------------------------------------


def test_create_build_trims_validates_and_writes_status_event(make_user):
    u = make_user()
    with session_scope() as s:
        b = queue.create_build(s, user_of(u), "   a booking page for rooms   ", "full", True)
        bid = b.id
    b = load(bid)
    assert b.idea == "a booking page for rooms" and b.scope == "full" and b.skip_intake
    assert b.status == "intake" and b.stage == "intake" and b.id.startswith("b_")
    assert kinds(bid) == [("status", "Asking a few questions about the idea")]


@pytest.mark.parametrize("idea", ["too short", " " * 30, "x" * 4001])
def test_create_build_rejects_bad_idea_length(make_user, idea):
    u = make_user()
    with pytest.raises(AppError) as e, session_scope() as s:
        queue.create_build(s, user_of(u), idea)
    assert e.value.code == "validation"


def test_enqueue_assigns_fifo_positions_and_refuses_non_intake(make_build):
    a, b = make_build(), make_build()
    with session_scope() as s:
        assert queue.enqueue(s, a.id) == 1
        assert queue.enqueue(s, b.id) == 2
    assert load(b.id).queued_at > load(a.id).queued_at
    assert kinds(b.id)[-1] == ("status", "Queued (#2)")
    with pytest.raises(AppError) as e, session_scope() as s:
        queue.enqueue(s, a.id)
    assert e.value.code == "conflict"
    with pytest.raises(AppError) as e, session_scope() as s:
        queue.enqueue(s, "b_nosuchbuil")
    assert e.value.code == "not_found"


# ---- dispatch ------------------------------------------------------------------------------------


def test_one_build_at_a_time_per_tenant_fifo(queued, dispatcher, runner):
    first, second = queued(), queued()
    assert dispatcher.tick() == [first.id]
    b1 = load(first.id)
    assert b1.status == "running" and b1.runner_ref == "local:1000" and b1.started_at
    from code0.builds import worker_ops

    claim = runner.started[0][1]["CODE0_BUILD_CLAIM"]       # 4B: a one-time claim, no token
    assert len(claim) >= 40 and b1.claim_hash == worker_ops.hash_claim(claim)
    assert claim not in (b1.claim_hash or "") and b1.bridge_token_hash is None
    assert runner.started[0][1]["CODE0_STORAGE"] == "service"
    # second stays queued at position 1 while the slot is held (running, waiting or paused)
    for status in ("running", "waiting", "paused"):
        with session_scope() as s:
            s.get(Build, first.id).status = status
        assert dispatcher.tick() == []
        with session_scope() as s:
            assert queue.queue_position(s, s.get(Build, second.id)) == 1
    with session_scope() as s:
        b = queue.lock_build(s, first.id)
        b.status = "running"
        queue.set_status(s, b, "succeeded")
    assert dispatcher.tick() == [second.id]
    assert load(second.id).status == "running"


def test_two_dispatchers_racing_on_one_tenant_start_only_one_build(queued):
    """Two server processes' dispatchers (threads here) ticking the same tenant at once."""
    import threading

    builds = [queued() for _ in range(3)]
    runners = [FakeRunner(), FakeRunner()]
    dispatchers = [queue.Dispatcher(r) for r in runners]
    barrier = threading.Barrier(2)
    results: list[list[str]] = [[], []]
    errors: list[BaseException] = []

    def run(i):
        try:
            for _ in range(5):
                barrier.wait(timeout=10)
                results[i] += dispatchers[i].dispatch()
        except BaseException as e:  # noqa: BLE001 — surfaced below
            errors.append(e)

    threads = [threading.Thread(target=run, args=(i,)) for i in range(2)]
    for th in threads:
        th.start()
    for th in threads:
        th.join(timeout=30)
    assert not errors
    started = results[0] + results[1]
    assert started == [builds[0].id]
    assert sum(len(r.started) for r in runners) == 1
    statuses = [load(b.id).status for b in builds]
    assert statuses == ["running", "queued", "queued"]


def test_login_pools_have_independent_slots(queued, dispatcher, monkeypatch):
    """R2-D (was ``test_tenants_have_independent_slots``): the slot is per Claude login pool — a tenant with
    its own login runs next to the owner pool; a tenant without one shares the owner pool's slot."""
    from code0.db.models import TenantSettings

    monkeypatch.setenv("CODE0_CREDENTIALS_STORE", "db")
    reset_settings()
    with session_scope() as s:
        s.add(TenantSettings(tenant="othertenant", claude_token_set=True))
    a = queued(tenant="smalltech")
    b = queued(tenant="othertenant")
    c = queued(tenant="fallbackteam")
    assert sorted(dispatcher.tick()) == sorted([a.id, b.id])
    assert (load(a.id).claude_pool, load(b.id).claude_pool) == ("owner", "tenant:othertenant")
    assert load(c.id).status == "queued"            # the fallback team waits behind the owner slot


def test_limited_tenant_holds_dispatch_until_reset(queued, dispatcher):
    b = queued()
    with session_scope() as s:
        limits.apply_pool_signal(s, "owner", limits.LimitSignal("limit", 1, utcnow() + timedelta(hours=1)))
    assert dispatcher.tick() == []
    with session_scope() as s:
        s.get(ClaudePoolStatus, "owner").resets_at = utcnow() - timedelta(seconds=1)
    assert dispatcher.tick() == [b.id]
    with session_scope() as s:  # the expired limit was persisted back to ok
        row = s.get(ClaudePoolStatus, "owner")
        assert (row.state, row.resets_at, row.message) == ("ok", None, "")


def test_runner_start_failure_fails_build_internal(queued, dispatcher, runner):
    runner.fail = True
    b = queued()
    assert dispatcher.tick() == []
    b = load(b.id)
    assert (b.status, b.failure_kind, b.failure_reason) == ("failed", "internal",
                                                            "code0 hit an internal error.")
    assert b.finished_at is not None


# ---- watchdog ------------------------------------------------------------------------------------


def test_stale_heartbeat_fails_interrupted_and_stops_worker(queued, dispatcher, runner):
    b = queued()
    dispatcher.tick()
    with session_scope() as s:
        s.get(Build, b.id).heartbeat_at = utcnow() - timedelta(minutes=4)
    dispatcher.tick()
    got = load(b.id)
    assert (got.status, got.failure_kind) == ("failed", "interrupted")
    assert got.failure_reason == "The build machine stopped while working."
    assert runner.stopped == ["local:1000"]
    assert ("failed", "Failed: The build machine stopped while working.") in kinds(b.id)


def test_fresh_heartbeat_keeps_build(queued, dispatcher):
    b = queued()
    dispatcher.tick()
    with session_scope() as s:
        s.get(Build, b.id).heartbeat_at = utcnow() - timedelta(minutes=2)
    dispatcher.tick()
    assert load(b.id).status == "running"


def test_dead_worker_fails_interrupted(queued, dispatcher, runner):
    b = queued()
    dispatcher.tick()
    runner.alive.clear()
    dispatcher.tick()
    assert load(b.id).failure_kind == "interrupted"


def test_active_time_cap_fails_timeout_but_paused_time_does_not_count(queued, dispatcher, runner,
                                                                      monkeypatch):
    monkeypatch.setenv("CODE0_BUILD_MAX_HOURS", "1")
    monkeypatch.setenv("CODE0_CREDENTIALS_STORE", "db")     # R2-D: t2 has its own login = its own slot
    reset_settings()
    from code0.db.models import TenantSettings

    with session_scope() as s:
        s.add(TenantSettings(tenant="t2", claude_token_set=True))
    paused_b, busy_b = queued(), queued(tenant="t2")
    dispatcher.tick()
    with session_scope() as s:
        for bid in (paused_b.id, busy_b.id):
            s.get(Build, bid).started_at = utcnow() - timedelta(hours=2)
        pb = queue.lock_build(s, paused_b.id)
        events.append(s, pb.id, "paused", "Paused: Claude usage limit, resumes ~14:30", {})
        queue.set_status(s, pb, "paused")
        s.execute(Event.__table__.update().where(Event.build_id == pb.id, Event.kind.in_(
            ["paused", "status"]), Event.seq > 2).values(created_at=utcnow() - timedelta(minutes=110)))
    dispatcher.tick()
    assert load(paused_b.id).status == "paused"
    timed_out = load(busy_b.id)
    assert (timed_out.status, timed_out.failure_kind) == ("failed", "timeout")
    assert timed_out.failure_reason == "The build took longer than the 1-hour limit."


def test_cancel_backstop_kills_worker_and_marks_cancelled(queued, dispatcher, runner, monkeypatch,
                                                          make_user):
    monkeypatch.setattr(queue, "CANCEL_GRACE_S", 0.0)
    b = queued()
    dispatcher.tick()
    with session_scope() as s:
        card = questions.create_card(s, b.id, "build", [{"id": "q1", "text": "?", "multi": True,
                                     "options": [{"label": "A", "description": "", "default": True}]}])
        assert queue.request_cancel(s, queue.lock_build(s, b.id), "Ana") is False
        assert queue.request_cancel(s, queue.lock_build(s, b.id), "Ana") is False  # idempotent
    assert load(b.id).cancel_requested and load(b.id).status == "running"
    dispatcher.tick()
    got = load(b.id)
    assert got.status == "cancelled" and runner.stopped == ["local:1000"]
    assert kinds(b.id)[-1] == ("cancelled", "Cancelled by Ana")
    assert [k for k in kinds(b.id) if k[0] == "note"] == [("note", "Cancel requested by Ana")]
    with session_scope() as s:
        assert s.get(QuestionCard, card.id).status == "cancelled"


def test_cancel_queued_is_immediate_and_terminal_is_conflict(queued):
    b = queued()
    with session_scope() as s:
        assert queue.request_cancel(s, queue.lock_build(s, b.id), "Ana") is True
    got = load(b.id)
    assert got.status == "cancelled" and got.finished_at is not None
    with pytest.raises(AppError) as e, session_scope() as s:
        queue.request_cancel(s, queue.lock_build(s, b.id), "Ana")
    assert e.value.code == "conflict"


def test_finishing_a_paused_build_accounts_the_open_pause(queued, dispatcher):
    b = queued()
    dispatcher.tick()
    with session_scope() as s:
        pb = queue.lock_build(s, b.id)
        pb.paused_seconds = 10
        queue.set_status(s, pb, "paused")
        s.execute(Event.__table__.update().where(Event.build_id == b.id, Event.seq == pb.last_seq)
                  .values(created_at=utcnow() - timedelta(minutes=5)))
    with session_scope() as s:
        queue.finish(s, queue.lock_build(s, b.id), "failed", failure_kind="interrupted",
                     reason="x")
    assert 300 + 10 <= load(b.id).paused_seconds <= 300 + 10 + 5


# ---- recovery ------------------------------------------------------------------------------------


def test_recover_after_restart(make_build, runner):
    dead = make_build(status="running", runner_ref="local:1", heartbeat_at=utcnow())
    never = make_build(status="waiting", runner_ref=None, heartbeat_at=utcnow())
    alive = make_build(status="paused", runner_ref="local:2", heartbeat_at=utcnow())
    done = make_build(status="succeeded", runner_ref="local:3")
    queued_b = make_build(status="queued")
    runner.alive.add("local:2")
    failed = queue.Dispatcher(runner).recover()
    assert sorted(failed) == sorted([dead.id, never.id])
    assert load(dead.id).failure_kind == "interrupted"
    assert load(never.id).failure_kind == "interrupted"
    assert load(alive.id).status == "paused"
    assert load(done.id).status == "succeeded" and load(queued_b.id).status == "queued"


async def test_dispatcher_loop_start_stop(queued, runner, monkeypatch):
    import asyncio

    monkeypatch.setattr(queue, "DISPATCH_INTERVAL_S", 0.05)
    b = queued()
    d = queue.Dispatcher(runner)
    await d.start()
    for _ in range(100):
        if runner.started:
            break
        await asyncio.sleep(0.05)
    await d.stop()
    assert runner.started[0][0] == b.id
    with session_scope() as s:
        assert s.execute(select(Build.status).where(Build.id == b.id)).scalar_one() == "running"
