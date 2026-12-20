"""Phase 5 slice 5F (H3): a usage-limit pause = checkpoint and exit — the service side (spec/architecture.md
→ "Usage-limit pause = checkpoint and exit", spec/api.md → transition / claim, spec/data.md → parked).

The headline test drives the stub worker (``STUB_WORKER_MODE=park``) through ``LocalRunner`` against a
live service: pause → parked → the process exits 0 → the watchdog leaves the parked build alone → the
scheduler tick re-dispatches it after ``paused_until`` → the new worker's claim says ``after_limit``.
The rest exercise the parked rules directly (fake runner, real Postgres)."""

from __future__ import annotations

import threading
from datetime import timedelta

import pytest
from sqlalchemy import update

from code0 import events
from code0.builds import dispatcher as dispatcher_mod
from code0.builds import lifecycle, queue, worker_ops
from code0.db.engine import session_scope
from code0.db.models import Build, ClaudeStatus, Event, utcnow


class FakeRunner:
    def __init__(self):
        self.started: list[tuple[str, dict]] = []
        self.stopped: list[str] = []
        self.alive: set[str] = set()

    def start(self, build_id, env):
        ref = f"local:{2000 + len(self.started)}"
        self.started.append((build_id, dict(env)))
        self.alive.add(ref)
        return ref

    def is_alive(self, ref):
        return ref in self.alive

    def stop(self, ref):
        self.stopped.append(ref)
        self.alive.discard(ref)


def load(build_id) -> Build:
    with session_scope() as s:
        b = s.get(Build, build_id)
        s.expunge(b)
        return b


def kinds(build_id) -> list[tuple[str, str]]:
    with session_scope() as s:
        return [(e.kind, e.title) for e in events.since(s, build_id, 0)]


def statuses(build_id) -> list[str]:
    with session_scope() as s:
        return [e.detail["status"] for e in events.since(s, build_id, 0) if e.kind == "status"]


def parked_build(make_build, *, tenant="smalltech", resets_in=timedelta(minutes=30), paused_seconds=0,
                 paused_ago=timedelta(0), **fields):
    """A running build that paused on a usage limit and parked (through worker_ops, as the worker does)."""
    now = utcnow()
    b = make_build(status="running", tenant=tenant, started_at=now - timedelta(hours=1), queued_at=now,
                   heartbeat_at=now, runner_ref="local:99", bridge_token_hash="tok-hash",
                   paused_seconds=paused_seconds, **fields)
    resets = now + resets_in
    with session_scope() as s:
        build = lifecycle.lock_build(s, b.id)
        r = worker_ops.transition(s, build, {"to": "paused", "resets_at": resets.isoformat(),
                                             "paused_until": resets.isoformat(), "shape": 1})
        assert r["applied"] and r["exit"] is True
        assert worker_ops.transition(s, build, {"to": "parked"}) == {"applied": True, "status": "paused"}
    if paused_ago:
        with session_scope() as s:
            s.execute(update(Event).where(Event.build_id == b.id, Event.kind.in_(["paused", "status"]))
                      .values(created_at=utcnow() - paused_ago))
    return b


def end_limit(tenant="smalltech", build_id=None):
    """The reset has passed (test-shortened): the tenant's limit and the build's paused_until."""
    past = utcnow() - timedelta(seconds=1)
    with session_scope() as s:
        s.execute(update(ClaudeStatus).where(ClaudeStatus.tenant == tenant).values(resets_at=past))
        if build_id:
            s.execute(update(Build).where(Build.id == build_id).values(paused_until=past))


# ---- the parked transition ----------------------------------------------------------------------------


def test_parked_transition_clears_worker_state_and_writes_no_event(make_build):
    b = parked_build(make_build)
    row = load(b.id)
    assert row.status == "paused" and row.parked_at is not None and row.paused_until is not None
    assert (row.runner_ref, row.heartbeat_at, row.bridge_token_hash) == (None, None, None)
    assert (row.claim_hash, row.claim_expires_at, row.resume_attempts) == (None, None, 0)
    assert [k for k, _ in kinds(b.id)] == ["status", "paused"]     # parking adds no event


@pytest.mark.parametrize("status", ["running", "waiting", "queued"])
def test_parked_only_from_paused(make_build, status):
    b = make_build(status=status, runner_ref="local:1", bridge_token_hash="h")
    with session_scope() as s:
        r = worker_ops.transition(s, lifecycle.lock_build(s, b.id), {"to": "parked"})
    assert r == {"applied": False, "status": status}
    row = load(b.id)
    assert (row.parked_at, row.runner_ref, row.bridge_token_hash) == (None, "local:1", "h")


async def test_parked_over_http_then_the_token_is_dead(client, make_build):
    token = "tok-" + "p" * 40
    b = make_build(status="running", bridge_token_hash=queue.hash_token(token), runner_ref="local:5",
                   heartbeat_at=utcnow(), started_at=utcnow())
    auth = {"Authorization": f"Bearer {token}"}
    resets = (utcnow() + timedelta(hours=1)).isoformat()
    r = await client.post(f"/internal/builds/{b.id}/transition", headers=auth,
                          json={"to": "paused", "resets_at": resets, "shape": 1})
    assert r.json()["exit"] is True and r.json()["applied"] is True
    # a second pause report while paused is not an edge
    r = await client.post(f"/internal/builds/{b.id}/transition", headers=auth,
                          json={"to": "paused", "resets_at": resets, "shape": 1})
    assert r.json() == {"applied": False, "status": "paused", "paused_budget_s": 0}
    r = await client.post(f"/internal/builds/{b.id}/transition", headers=auth, json={"to": "parked"})
    assert r.status_code == 200 and r.json() == {"applied": True, "status": "paused"}
    r = await client.post(f"/internal/builds/{b.id}/heartbeat", headers=auth)
    assert r.status_code == 401
    r = await client.post(f"/internal/builds/{b.id}/transition", headers=auth, json={"to": "parked"})
    assert r.status_code == 401


def test_running_with_paused_seconds_still_works_for_a_non_parked_pause(make_build):
    """A previous-image worker paused in-process posts {to: running, paused_seconds} (rolling deploy)."""
    b = make_build(status="running", runner_ref="local:1", bridge_token_hash="h", paused_seconds=5)
    resets = utcnow() + timedelta(minutes=10)
    with session_scope() as s:
        build = lifecycle.lock_build(s, b.id)
        assert worker_ops.transition(s, build, {"to": "paused", "resets_at": resets.isoformat()})["applied"]
        r = worker_ops.transition(s, build, {"to": "running", "paused_seconds": 40})
    assert r == {"applied": True, "status": "running"}
    row = load(b.id)
    assert (row.status, row.paused_seconds, row.paused_until, row.parked_at) == ("running", 45, None, None)


def test_running_with_paused_seconds_is_refused_for_a_parked_build(make_build):
    b = parked_build(make_build)
    with session_scope() as s:
        r = worker_ops.transition(s, lifecycle.lock_build(s, b.id), {"to": "running", "paused_seconds": 9})
    assert r == {"applied": False, "status": "paused"}
    assert load(b.id).parked_at is not None


# ---- cancel / watchdog / recover --------------------------------------------------------------------------


async def test_cancel_while_parked_is_cancelled_at_once(client, make_build, sign_in):
    b = parked_build(make_build, paused_ago=timedelta(minutes=10), paused_seconds=7)
    e = sign_in("editor")
    r = await client.post(f"/api/builds/{b.id}/cancel", headers=e.cookie_header | e.headers)
    assert r.status_code == 200 and r.json()["status"] == "cancelled"
    row = load(b.id)
    assert row.status == "cancelled" and row.finished_at is not None and row.parked_at is None
    assert 7 + 600 - 5 <= row.paused_seconds <= 7 + 600 + 30           # the open pause accounted
    assert kinds(b.id)[-1] == ("cancelled", "Cancelled by Editor")


def test_watchdog_cancels_a_parked_build_at_once_when_cancel_was_requested(make_build):
    b = parked_build(make_build)
    with session_scope() as s:
        s.execute(update(Build).where(Build.id == b.id).values(cancel_requested=True))
    runner = FakeRunner()
    dispatcher_mod.Dispatcher(runner).watchdog()    # CANCEL_GRACE_S (15 s) does not apply
    assert load(b.id).status == "cancelled" and runner.stopped == []


def test_watchdog_leaves_a_parked_build_alone_past_the_heartbeat_window(make_build, monkeypatch):
    b = parked_build(make_build, paused_ago=timedelta(minutes=20))
    monkeypatch.setattr(queue, "HEARTBEAT_STALE_S", 0.0)
    monkeypatch.setenv("CODE0_BUILD_MAX_HOURS", "0.01")   # the active-time cap is not checked either
    from code0.config import reset_settings

    reset_settings()
    runner = FakeRunner()
    d = dispatcher_mod.Dispatcher(runner)
    d.watchdog()
    row = load(b.id)
    assert (row.status, row.resume_attempts, row.failure_kind) == ("paused", 0, None)
    assert row.parked_at is not None and runner.stopped == []


def test_parked_past_24h_of_total_pause_fails_usage_limit_stuck(make_build):
    b = parked_build(make_build, paused_seconds=24 * 3600 - 60, paused_ago=timedelta(minutes=2))
    dispatcher_mod.Dispatcher(FakeRunner()).watchdog()
    row = load(b.id)
    assert (row.status, row.failure_kind) == ("failed", "usage_limit_stuck")
    assert row.failure_reason == "Claude's usage limit kept this build paused for more than a day."
    assert row.paused_seconds >= 24 * 3600 + 50 and row.parked_at is None


def test_parked_within_24h_is_not_failed(make_build):
    b = parked_build(make_build, paused_seconds=24 * 3600 - 600, paused_ago=timedelta(minutes=2))
    dispatcher_mod.Dispatcher(FakeRunner()).watchdog()
    assert load(b.id).status == "paused"


def test_recover_leaves_parked_builds_alone(make_build):
    parked = parked_build(make_build)
    plain = make_build(status="paused", runner_ref=None, heartbeat_at=utcnow(), tenant="t2")
    acted = dispatcher_mod.Dispatcher(FakeRunner()).recover()
    assert acted == [plain.id]                       # an in-process pause with no worker: interrupted
    row = load(parked.id)
    assert (row.status, row.resume_attempts, row.failure_kind) == ("paused", 0, None)


# ---- re-dispatch ---------------------------------------------------------------------------------------


def test_parked_holds_the_slot_and_waits_for_paused_until_and_the_limit(make_build, queued_build):
    b = parked_build(make_build, resets_in=timedelta(minutes=30))
    other = queued_build()                           # same tenant: stays queued behind the slot
    runner = FakeRunner()
    d = dispatcher_mod.Dispatcher(runner)
    assert d.tick() == [] and runner.started == []
    # paused_until passed but the tenant is still limited → still waiting
    with session_scope() as s:
        s.execute(update(Build).where(Build.id == b.id).values(paused_until=utcnow() - timedelta(seconds=1)))
    assert d.tick() == []
    end_limit()
    assert d.tick() == [b.id]
    assert load(other.id).status == "queued"
    assert [bid for bid, _ in runner.started] == [b.id]


def test_redispatch_accounts_the_pause_writes_resumed_and_the_claim_says_after_limit(make_build):
    b = parked_build(make_build, paused_seconds=30, paused_ago=timedelta(minutes=5))
    end_limit(build_id=b.id)
    runner = FakeRunner()
    assert dispatcher_mod.Dispatcher(runner).tick() == [b.id]
    row = load(b.id)
    assert row.status == "running" and row.paused_until is None and row.runner_ref == "local:2000"
    assert row.parked_at is not None and row.claim_hash is not None and row.heartbeat_at is not None
    assert 30 + 300 - 5 <= row.paused_seconds <= 30 + 300 + 30 and row.resume_attempts == 0
    assert kinds(b.id)[-2:] == [("resumed", "Resumed after the usage limit"),
                                ("status", "Resuming after the usage limit")]
    assert statuses(b.id) == ["paused", "running"]
    env = runner.started[0][1]
    assert env["CODE0_BUILD_CLAIM"] and env["CODE0_STORAGE"] == "service"
    # the claim: after_limit true, parked_at cleared
    with session_scope() as s:
        payload = worker_ops.claim(s, b.id, env["CODE0_BUILD_CLAIM"], "local:2000")
    assert payload["build"]["after_limit"] is True and payload["build"]["status"] == "running"
    row = load(b.id)
    assert row.parked_at is None and row.bridge_token_hash == queue.hash_token(payload["token"])


def test_a_normal_claim_says_after_limit_false(make_build):
    now = utcnow()
    b = make_build(status="running", started_at=now, heartbeat_at=now)
    with session_scope() as s:
        code = worker_ops.issue_claim(lifecycle.lock_build(s, b.id))
    with session_scope() as s:
        payload = worker_ops.claim(s, b.id, code, "local:1")
    assert payload["build"]["after_limit"] is False


def test_a_redispatched_worker_that_dies_counts_as_an_interruption(make_build):
    """H3: the re-dispatched worker dies before its claim → an interruption (resume_attempts + 1), but
    ``parked_at`` stays set until the claim, so the next dispatch's claim still says ``after_limit`` and
    the checkpoint (bundle incl. the wip ref) is still there for the new worker."""
    from code0.storage import bundle_key, get_storage, state_key

    b = parked_build(make_build)
    storage = get_storage()
    storage.put_bytes(state_key(b.id), b"{}")
    storage.put_bytes(bundle_key(b.id), b"bundle")
    end_limit(build_id=b.id)
    runner = FakeRunner()
    d = dispatcher_mod.Dispatcher(runner, storage=storage)
    assert d.tick() == [b.id]
    runner.alive.clear()                             # dies before its claim
    d.watchdog()
    row = load(b.id)
    assert (row.status, row.resume_attempts) == ("queued", 1)
    assert row.parked_at is not None                 # stays set until the claim (spec H3)
    assert kinds(b.id)[-1] == ("status", dispatcher_mod.RESUME_TITLE)
    # re-dispatched again: a normal queued dispatch, and the claim still says after_limit
    assert d.tick() == [b.id]
    assert [bid for bid, _ in runner.started] == [b.id, b.id]
    row = load(b.id)
    assert (row.status, row.resume_attempts, row.runner_ref) == ("running", 1, "local:2001")
    assert storage.get_bytes(bundle_key(b.id)) == b"bundle"            # the wip travels in it
    env = runner.started[1][1]
    with session_scope() as s:
        payload = worker_ops.claim(s, b.id, env["CODE0_BUILD_CLAIM"], "local:2001")
    assert payload["build"]["after_limit"] is True
    row = load(b.id)
    assert row.parked_at is None and row.resume_attempts == 1


# ---- the liveness race: the worker parks between the watchdog's snapshot and its check ------------------


def paused_build(make_build, *, heartbeat_ago=timedelta(0)):
    """A running build that paused on a usage limit (exit: true) and has not parked yet."""
    now = utcnow()
    b = make_build(status="running", started_at=now - timedelta(hours=1), queued_at=now,
                   heartbeat_at=now, runner_ref="local:99", bridge_token_hash="tok-hash")
    resets = now + timedelta(minutes=30)
    with session_scope() as s:
        build = lifecycle.lock_build(s, b.id)
        assert worker_ops.transition(s, build, {"to": "paused", "resets_at": resets.isoformat(),
                                                "paused_until": resets.isoformat(), "shape": 1})["exit"]
        build.heartbeat_at = now - heartbeat_ago
    return b


def park(build_id) -> None:
    """The worker's own park, through the real transition (as POST …/transition {to: parked})."""
    with session_scope() as s:
        r = worker_ops.transition(s, lifecycle.lock_build(s, build_id), {"to": "parked"})
    assert r == {"applied": True, "status": "paused"}


class ParksWhenProbed(FakeRunner):
    """``is_alive`` / ``stop``: by the time the dispatcher looks, the worker has parked and exited."""

    def __init__(self, build_id):
        super().__init__()
        self.build_id = build_id

    def is_alive(self, ref):
        park(self.build_id)
        return False

    def stop(self, ref):
        super().stop(ref)
        if load(self.build_id).parked_at is None:
            park(self.build_id)


def assert_still_parked(build_id) -> None:
    row = load(build_id)
    assert (row.status, row.resume_attempts, row.failure_kind) == ("paused", 0, None)
    assert row.parked_at is not None and row.paused_until is not None
    assert dispatcher_mod.RESUME_TITLE not in [t for _, t in kinds(build_id)]


@pytest.mark.parametrize("checkpoint", [True, False], ids=["resumable", "no_checkpoint"])
def test_watchdog_liveness_race_with_the_worker_parking_leaves_it_parked(make_build, checkpoint):
    from code0.storage import bundle_key, get_storage, state_key

    b = paused_build(make_build)
    storage = get_storage()
    if checkpoint:
        storage.put_bytes(state_key(b.id), b"{}")
        storage.put_bytes(bundle_key(b.id), b"bundle")
    dispatcher_mod.Dispatcher(ParksWhenProbed(b.id), storage=storage).watchdog()
    assert_still_parked(b.id)
    if checkpoint:
        assert storage.get_bytes(bundle_key(b.id)) == b"bundle"


def test_watchdog_stale_heartbeat_race_with_the_worker_parking_leaves_it_parked(make_build):
    from code0.storage import bundle_key, get_storage, state_key

    b = paused_build(make_build, heartbeat_ago=timedelta(minutes=10))   # > HEARTBEAT_STALE_S
    storage = get_storage()
    storage.put_bytes(state_key(b.id), b"{}")
    storage.put_bytes(bundle_key(b.id), b"bundle")
    runner = ParksWhenProbed(b.id)
    dispatcher_mod.Dispatcher(runner, storage=storage).watchdog()
    assert runner.stopped == ["local:99"]
    assert_still_parked(b.id)


def test_recover_race_with_the_worker_parking_leaves_it_parked(make_build):
    from code0.storage import bundle_key, get_storage, state_key

    b = paused_build(make_build)
    storage = get_storage()
    storage.put_bytes(state_key(b.id), b"{}")
    storage.put_bytes(bundle_key(b.id), b"bundle")
    assert dispatcher_mod.Dispatcher(ParksWhenProbed(b.id), storage=storage).recover() == []
    assert_still_parked(b.id)


def test_interruption_steps_recheck_parked_on_the_locked_row(make_build):
    """The locked-row guards themselves (the narrowest race: parked between ``_interrupted``'s read and
    the lock): neither the requeue nor the interruption failure touches a parked build; a timeout-style
    caller without ``unless_parked`` still can (a terminal ``finish`` is fine for any slot holder)."""
    from code0.db.models import FailureKind

    b = parked_build(make_build)
    d = dispatcher_mod.Dispatcher(FakeRunner())
    assert d._requeue_for_resume(b.id) is False
    assert d._fail_if_active(b.id, FailureKind.interrupted, "gone", unless_parked=True) is False
    assert_still_parked(b.id)
    assert d._fail_if_active(b.id, FailureKind.internal, "boom") is True
    row = load(b.id)
    assert (row.status, row.failure_kind, row.parked_at) == ("failed", "internal", None)


# ---- 5G follow-up (c): the liveness check races a re-dispatch by another process ------------------------


class RedispatchedWhenProbed(FakeRunner):
    """``is_alive(old ref)``: meanwhile another process found the worker dead, requeued the build and
    dispatched it again — the locked row now names a new execution."""

    def __init__(self, build_id):
        super().__init__()
        self.build_id = build_id

    def is_alive(self, ref):
        with session_scope() as s:
            build = lifecycle.lock_build(s, self.build_id)
            build.resume_attempts = 1
            build.runner_ref = "local:100"
            build.heartbeat_at = utcnow()
        return False


@pytest.mark.parametrize("checkpoint", [True, False], ids=["resumable", "no_checkpoint"])
@pytest.mark.parametrize("path", ["watchdog", "recover"])
def test_liveness_check_leaves_a_build_another_process_redispatched(make_build, checkpoint, path):
    from code0.storage import bundle_key, get_storage, state_key

    now = utcnow()
    b = make_build(status="running", started_at=now - timedelta(minutes=5), queued_at=now,
                   heartbeat_at=now, runner_ref="local:99", bridge_token_hash="tok-hash")
    storage = get_storage()
    if checkpoint:
        storage.put_bytes(state_key(b.id), b"{}")
        storage.put_bytes(bundle_key(b.id), b"bundle")
    d = dispatcher_mod.Dispatcher(RedispatchedWhenProbed(b.id), storage=storage)
    if path == "watchdog":
        d.watchdog()
    else:
        assert d.recover() == []
    row = load(b.id)
    assert (row.status, row.runner_ref, row.resume_attempts, row.failure_kind) == \
        ("running", "local:100", 1, None)
    assert dispatcher_mod.RESUME_TITLE not in [t for _, t in kinds(b.id)]


class RedispatchedWhenStopped(FakeRunner):
    """``stop(old ref)`` on a stale heartbeat: meanwhile another process requeued the build and
    dispatched it again — the locked row now names a new execution with a fresh heartbeat."""

    def __init__(self, build_id):
        super().__init__()
        self.build_id = build_id

    def stop(self, ref):
        super().stop(ref)
        with session_scope() as s:
            build = lifecycle.lock_build(s, self.build_id)
            build.resume_attempts = 1
            build.runner_ref = "local:100"
            build.heartbeat_at = utcnow()


@pytest.mark.parametrize("checkpoint", [True, False], ids=["resumable", "no_checkpoint"])
def test_stale_heartbeat_leaves_a_build_another_process_redispatched(make_build, checkpoint):
    """L1: the watchdog's stale-heartbeat branch passes the snapshot's ``runner_ref`` as
    ``expected_ref`` — it neither requeues nor fails a row that names another execution by now."""
    from code0.storage import bundle_key, get_storage, state_key

    now = utcnow()
    stale = now - timedelta(seconds=dispatcher_mod.HEARTBEAT_STALE_S + 60)
    b = make_build(status="running", started_at=stale, queued_at=stale, heartbeat_at=stale,
                   runner_ref="local:99", bridge_token_hash="tok-hash")
    storage = get_storage()
    if checkpoint:
        storage.put_bytes(state_key(b.id), b"{}")
        storage.put_bytes(bundle_key(b.id), b"bundle")
    runner = RedispatchedWhenStopped(b.id)
    runner.alive.add("local:99")
    d = dispatcher_mod.Dispatcher(runner, storage=storage)
    d.watchdog()
    assert runner.stopped == ["local:99"]
    row = load(b.id)
    assert (row.status, row.runner_ref, row.resume_attempts, row.failure_kind) == \
        ("running", "local:100", 1, None)
    assert dispatcher_mod.RESUME_TITLE not in [t for _, t in kinds(b.id)]


def test_stale_heartbeat_with_the_same_execution_still_requeues(make_build):
    from code0.storage import bundle_key, get_storage, state_key

    now = utcnow()
    stale = now - timedelta(seconds=dispatcher_mod.HEARTBEAT_STALE_S + 60)
    b = make_build(status="running", started_at=stale, queued_at=stale, heartbeat_at=stale,
                   runner_ref="local:99", bridge_token_hash="tok-hash")
    storage = get_storage()
    storage.put_bytes(state_key(b.id), b"{}")
    storage.put_bytes(bundle_key(b.id), b"bundle")
    runner = FakeRunner()
    runner.alive.add("local:99")
    dispatcher_mod.Dispatcher(runner, storage=storage).watchdog()
    row = load(b.id)
    assert runner.stopped == ["local:99"]
    assert (row.status, row.resume_attempts) == ("queued", 1)


def test_interruption_steps_skip_a_row_naming_another_execution(make_build):
    """The locked-row guards themselves: with the snapshot's ``expected_ref`` they refuse a row whose
    ``runner_ref`` changed; with the matching ref (or none given) they act as before."""
    from code0.db.models import FailureKind

    now = utcnow()
    b = make_build(status="running", started_at=now, queued_at=now, heartbeat_at=now,
                   runner_ref="local:100", bridge_token_hash="tok-hash")
    d = dispatcher_mod.Dispatcher(FakeRunner())
    assert d._requeue_for_resume(b.id, expected_ref="local:99") is False
    assert d._fail_if_active(b.id, FailureKind.interrupted, "gone", expected_ref="local:99") is False
    assert d._fail_if_active(b.id, FailureKind.interrupted, "gone", expected_ref=None) is False
    assert load(b.id).status == "running"
    assert d._requeue_for_resume(b.id, expected_ref="local:100") is True
    assert (load(b.id).status, load(b.id).resume_attempts) == ("queued", 1)


# ---- the whole cycle: stub worker, LocalRunner, live service, scheduler tick ---------------------------


@pytest.fixture
def live_service(monkeypatch):
    """The real app on a free port with lifespan off (no in-process loops): the test drives the tick."""
    import socket

    import uvicorn

    from code0.config import reset_settings
    from code0.main import create_app

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    monkeypatch.setenv("CODE0_PORT", str(port))
    monkeypatch.setenv("CODE0_INTERNAL_URL", f"http://127.0.0.1:{port}")
    reset_settings()
    server = uvicorn.Server(uvicorn.Config(create_app(), host="127.0.0.1", port=port, log_config=None,
                                           lifespan="off", access_log=False))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.should_exit = True
        thread.join(timeout=20)


def test_park_exit_and_tick_redispatch_with_a_real_process(stub_worker, live_service, queued_build, h,
                                                           monkeypatch):
    from code0.builds import tick
    from code0.builds.runner import get_runner

    h.wait_for(lambda: live_service.started, timeout=15)
    stub_worker.mode("park")
    monkeypatch.setenv("STUB_WORKER_PARK_RESET_S", "600")
    tick.reset_state()
    b = queued_build()
    try:
        assert tick.run_tick(budget_s=5, wait_intake=False).dispatched == 1
        rec = h.wait_for(lambda: (r := stub_worker.record(b.id)).get("parked") and r, timeout=20)
        assert rec["pause"]["exit"] is True and rec["parked"] == {"applied": True, "status": "paused"}
        assert rec["after_limit"] is False
        first_pid = rec["pid"]
        h.wait_for(lambda: not h.pid_alive(first_pid), timeout=10)       # the worker process exited
        row = load(b.id)
        assert row.status == "paused" and row.parked_at is not None
        assert (row.runner_ref, row.heartbeat_at, row.bridge_token_hash) == (None, None, None)

        # the watchdog run past HEARTBEAT_STALE_S leaves it paused, resume_attempts untouched
        monkeypatch.setattr(queue, "HEARTBEAT_STALE_S", 0.0)
        assert tick.run_tick(budget_s=5, wait_intake=False).dispatched == 0
        row = load(b.id)
        assert (row.status, row.resume_attempts) == ("paused", 0)

        # after paused_until (test-shortened) and the limit's reset, a tick re-dispatches it
        monkeypatch.setattr(queue, "HEARTBEAT_STALE_S", 180.0)
        end_limit(build_id=b.id)
        assert tick.run_tick(budget_s=5, wait_intake=False).dispatched == 1
        rec = h.wait_for(lambda: (r := stub_worker.record(b.id)).get("after_limit") and r, timeout=20)
        assert rec["pid"] != first_pid
        h.wait_for(lambda: load(b.id).parked_at is None, timeout=10)    # the claim cleared it
        row = load(b.id)
        assert row.status == "running" and row.runner_ref == f"local:{rec['pid']}"
        stub_worker.release(b.id)
        h.wait_for(lambda: load(b.id).status == "succeeded", timeout=20)
    finally:
        runner = get_runner()
        ref = load(b.id).runner_ref
        if ref:
            runner.stop(ref)
        tick.reset_state()
    row = load(b.id)
    assert row.resume_attempts == 0 and row.demo_status == "ready"
    assert statuses(b.id) == ["queued", "running", "paused", "running", "succeeded"]
    assert [t for k, t in kinds(b.id) if k == "resumed"] == ["Resumed after the usage limit"]
