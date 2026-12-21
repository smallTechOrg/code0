"""R2-D — queue positions and dispatch per Claude login pool (real Postgres, fake runner)."""

from __future__ import annotations

import threading
from datetime import timedelta

import pytest

from code0.builds import queue
from code0.config import reset_settings
from code0.db.engine import session_scope
from code0.db.models import Build, TenantSettings, utcnow
from code0.tenancy import OWNER_POOL


class Runner:
    def __init__(self):
        self.started: list[str] = []
        self.lock = threading.Lock()

    def start(self, build_id, env):
        with self.lock:
            self.started.append(build_id)
            return f"local:{1000 + len(self.started)}"

    def is_alive(self, ref):
        return True

    def stop(self, ref):
        pass


@pytest.fixture
def runner():
    return Runner()


@pytest.fixture
def dispatcher(runner):
    return queue.Dispatcher(runner)


@pytest.fixture(autouse=True)
def _db_store(monkeypatch):
    monkeypatch.setenv("CODE0_CREDENTIALS_STORE", "db")
    reset_settings()


def own_login(tenant: str, value: bool = True) -> None:
    with session_scope() as s:
        s.merge(TenantSettings(tenant=tenant, claude_token_set=value))


def load(build_id) -> Build:
    with session_scope() as s:
        b = s.get(Build, build_id)
        s.expunge(b)
        return b


@pytest.fixture
def queued(make_build):
    def _make(tenant, **fields):
        b = make_build(tenant=tenant, **fields)
        with session_scope() as s:
            queue.enqueue(s, b.id)
        return b
    return _make


def test_positions_count_within_the_pool_across_tenants(queued):
    own_login("beta")
    s1, a1, b1, a2 = queued("smalltech"), queued("acme"), queued("beta"), queued("acme")
    with session_scope() as s:
        owner = queue.queue_positions(s, OWNER_POOL)
        beta = queue.queue_positions(s, "tenant:beta")
        assert owner == {s1.id: 1, a1.id: 2, a2.id: 3}      # smalltech's build is ahead of acme's
        assert beta == {b1.id: 1}
        assert queue.queue_position(s, s.get(Build, a2.id)) == 3
        assert queue.queue_position(s, s.get(Build, b1.id)) == 1
        assert queue.queue_positions(s, "tenant:nobody") == {}


def test_enqueue_title_uses_the_pool_position(make_build):
    own_login("beta")
    from code0 import events

    first, other, mine = make_build(tenant="smalltech"), make_build(tenant="beta"), make_build(tenant="acme")
    with session_scope() as s:
        assert queue.enqueue(s, first.id) == 1
        assert queue.enqueue(s, other.id) == 1       # beta's own pool: nobody ahead
        assert queue.enqueue(s, mine.id) == 2        # acme shares the owner pool with smalltech
    with session_scope() as s:
        titles = [e.title for e in events.since(s, mine.id, 0) if e.kind == "status"]
    assert titles[-1] == "Queued (#2)"


def test_one_dispatch_starts_one_build_per_pool_fifo(queued, dispatcher):
    own_login("beta")
    s1, a1, b1, a2 = queued("smalltech"), queued("acme"), queued("beta"), queued("acme")
    assert sorted(dispatcher.dispatch()) == sorted([s1.id, b1.id])
    assert load(s1.id).claude_pool == "owner" and load(b1.id).claude_pool == "tenant:beta"
    assert load(a1.id).status == "queued" and load(a1.id).claude_pool is None
    with session_scope() as s:
        assert queue.queue_positions(s, OWNER_POOL) == {a1.id: 1, a2.id: 2}
    # smalltech#1 finishes: the oldest waiting owner-pool build (acme#1) starts next
    with session_scope() as s:
        build = s.get(Build, s1.id)
        build.status, build.finished_at = "succeeded", utcnow()
    assert dispatcher.dispatch() == [a1.id]
    assert load(a1.id).claude_pool == "owner"
    assert load(a2.id).status == "queued"


def test_a_second_own_login_tenant_runs_beside_the_others(queued, dispatcher):
    own_login("beta")
    own_login("gamma")
    s1, b1, g1 = queued("smalltech"), queued("beta"), queued("gamma")
    assert sorted(dispatcher.dispatch()) == sorted([s1.id, b1.id, g1.id])
    assert {load(i).claude_pool for i in (s1.id, b1.id, g1.id)} == {"owner", "tenant:beta", "tenant:gamma"}


def test_dispatch_tenant_wraps_dispatch_pool(queued, dispatcher):
    own_login("beta")
    a1, b1 = queued("acme"), queued("beta")
    assert dispatcher.dispatch_tenant("beta") == b1.id
    assert dispatcher.dispatch_tenant("acme") == a1.id and load(a1.id).claude_pool == "owner"


def test_a_pre_r2_holder_with_a_null_pool_holds_its_tenants_current_pool(queued, dispatcher, make_build):
    holder = make_build(tenant="smalltech", status="running", started_at=utcnow(), heartbeat_at=utcnow())
    assert holder.claude_pool is None
    a1 = queued("acme")
    assert dispatcher.dispatch() == [] and load(a1.id).status == "queued"
    own_login("acme")                                  # acme now maps to its own pool: not blocked
    assert dispatcher.dispatch() == [a1.id] and load(a1.id).claude_pool == "tenant:acme"


def test_a_holders_recorded_pool_wins_over_its_tenants_current_one(queued, dispatcher, make_build):
    own_login("acme")                                  # acme builds now on its own pool …
    make_build(tenant="acme", status="running", started_at=utcnow(), heartbeat_at=utcnow(),
               claude_pool="owner")                    # … but this build started on the owner pool
    s1 = queued("smalltech")
    assert dispatcher.dispatch() == []                 # the owner slot is held by acme's older build
    assert load(s1.id).status == "queued"


def test_claude_pool_is_cleared_by_any_requeue_and_kept_by_terminal_builds(queued, dispatcher):
    s1 = queued("smalltech")
    dispatcher.dispatch()
    assert load(s1.id).claude_pool == "owner"
    with session_scope() as s:
        build = queue.lock_build(s, s1.id)
        assert queue.transition(s, build, "queued")     # an interruption requeue
        assert build.claude_pool is None
    assert dispatcher.dispatch() == [s1.id] and load(s1.id).claude_pool == "owner"
    with session_scope() as s:
        build = queue.lock_build(s, s1.id)
        assert queue.finish(s, build, "failed", failure_kind="agent_blocked", reason="x")
    assert load(s1.id).claude_pool == "owner"           # history survives the terminal status


def test_a_limited_pool_does_not_block_the_others(queued, dispatcher):
    from code0.claude import limits

    own_login("beta")
    s1, a1, b1 = queued("smalltech"), queued("acme"), queued("beta")
    with session_scope() as s:
        limits.apply_pool_signal(s, OWNER_POOL, limits.LimitSignal("limit", 1, utcnow() + timedelta(hours=2)))
    assert dispatcher.dispatch() == [b1.id]
    assert load(s1.id).status == load(a1.id).status == "queued"


def test_two_threads_dispatching_the_owner_pool_start_exactly_one(queued, runner):
    a, b = queued("smalltech"), queued("acme")
    results: list = []
    barrier = threading.Barrier(2)

    def go():
        barrier.wait()
        results.append(queue.Dispatcher(runner).dispatch_pool(OWNER_POOL))

    threads = [threading.Thread(target=go) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert sorted(r for r in results if r) == [a.id] and results.count(None) == 1
    assert load(a.id).status == "running" and load(b.id).status == "queued"
    assert runner.started == [a.id]
