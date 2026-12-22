"""Slice 2C — the dispatcher re-queues an interrupted build that has a checkpoint (real Postgres,
fake runner, real LocalBucket)."""

from __future__ import annotations

from datetime import timedelta

import pytest

from code0 import events, questions
from code0.builds import queue
from code0.db.engine import session_scope
from code0.db.models import Build, CardSource, utcnow
from code0.storage import LocalBucket, bundle_key, state_key


class FakeRunner:
    def __init__(self):
        self.started: list[str] = []
        self.stopped: list[str] = []
        self.alive: set[str] = set()

    def start(self, build_id, env):
        ref = f"local:{2000 + len(self.started)}"
        self.started.append(build_id)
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
def bucket(settings):
    return LocalBucket(settings.data_path / "bucket")


@pytest.fixture
def dispatcher(runner, bucket):
    return queue.Dispatcher(runner, storage=bucket)


def checkpoint(bucket, build_id):
    bucket.put_bytes(state_key(build_id), b'{"claude_session_id": "s"}')
    bucket.put_bytes(bundle_key(build_id), b"bundle")


def load(build_id) -> Build:
    with session_scope() as s:
        b = s.get(Build, build_id)
        s.expunge(b)
        return b


def evs(build_id):
    with session_scope() as s:
        return [(e.kind, e.title, e.detail) for e in events.since(s, build_id, 0)]


@pytest.fixture
def started(make_build, dispatcher):
    def _make(tenant="smalltech", **fields):
        b = make_build(tenant=tenant, **fields)
        with session_scope() as s:
            queue.enqueue(s, b.id)
        assert b.id in dispatcher.tick()
        return b
    return _make


def test_dead_worker_with_checkpoint_is_requeued_first_and_restarted(started, dispatcher, runner,
                                                                     bucket, make_build):
    b = started()
    later = make_build()
    with session_scope() as s:
        queue.enqueue(s, later.id)
    checkpoint(bucket, b.id)
    runner.alive.clear()
    dispatcher.watchdog()
    row = load(b.id)
    assert (row.status, row.failure_kind, row.resume_attempts, row.finished_at) == ("queued", None, 1, None)
    kind, title, detail = evs(b.id)[-1]
    assert (kind, title) == ("status", "Interrupted — resuming from the last checkpoint")
    assert detail["status"] == "queued" and detail["from"] == "running" and detail["resume_attempt"] == 1
    with session_scope() as s:
        assert queue.queue_position(s, s.get(Build, b.id)) == 1     # ahead of the newer build
    assert dispatcher.dispatch() == [b.id]
    row = load(b.id)
    assert row.status == "running" and row.runner_ref == "local:2001"
    assert evs(b.id)[-1][1] == "Resuming the build"
    assert load(later.id).status == "queued"


def test_no_checkpoint_fails_interrupted(started, dispatcher, runner):
    b = started()
    runner.alive.clear()
    dispatcher.watchdog()
    row = load(b.id)
    assert (row.status, row.failure_kind, row.resume_attempts) == ("failed", "interrupted", 0)


def test_state_without_bundle_is_not_a_checkpoint(started, dispatcher, runner, bucket):
    b = started()
    bucket.put_bytes(state_key(b.id), b"{}")
    runner.alive.clear()
    dispatcher.watchdog()
    assert load(b.id).failure_kind == "interrupted"


def test_resume_attempts_exhausted_fails(started, dispatcher, runner, bucket):
    b = started()
    checkpoint(bucket, b.id)
    for n in range(1, queue.MAX_RESUMES + 1):
        runner.alive.clear()
        dispatcher.tick()                      # re-queued and dispatched again in one tick
        row = load(b.id)
        assert (row.status, row.resume_attempts) == ("running", n)
    runner.alive.clear()
    dispatcher.tick()
    row = load(b.id)
    assert (row.status, row.failure_kind, row.resume_attempts) == ("failed", "interrupted",
                                                                   queue.MAX_RESUMES)
    assert row.failure_reason == "The build machine stopped while working."


def test_stale_heartbeat_with_checkpoint_stops_old_worker_and_requeues(started, dispatcher, runner,
                                                                       bucket):
    b = started()
    checkpoint(bucket, b.id)
    with session_scope() as s:
        s.get(Build, b.id).heartbeat_at = utcnow() - timedelta(minutes=4)
    dispatcher.watchdog()
    assert runner.stopped == ["local:2000"]
    row = load(b.id)
    assert row.status == "queued" and row.resume_attempts == 1 and row.heartbeat_at is None


def test_waiting_build_requeue_cancels_its_pending_card(started, dispatcher, runner, bucket):
    b = started()
    checkpoint(bucket, b.id)
    with session_scope() as s:
        build = queue.lock_build(s, b.id)
        data = questions.AskUserInput.model_validate(
            {"questions": [{"question": "Who?", "options": [{"label": "A"}, {"label": "B"}],
                            "default": ["A"]}]})
        card = queue.open_build_question(s, build, data)
        card_id = card.id
    runner.alive.clear()
    dispatcher.watchdog()
    assert load(b.id).status == "queued"
    with session_scope() as s:
        assert questions.get_card(s, b.id, str(card_id)).status == "cancelled"
        assert questions.get_card(s, b.id, str(card_id)).source == CardSource.build.value


def test_recover_after_restart_requeues_builds_with_a_checkpoint(make_build, runner, bucket):
    with_cp = make_build(status="running", runner_ref="local:1", heartbeat_at=utcnow(),
                         queued_at=utcnow())
    without = make_build(status="running", runner_ref="local:2", heartbeat_at=utcnow())
    checkpoint(bucket, with_cp.id)
    acted = queue.Dispatcher(runner, storage=bucket).recover()
    assert sorted(acted) == sorted([with_cp.id, without.id])
    assert load(with_cp.id).status == "queued" and load(without.id).failure_kind == "interrupted"


def test_storage_error_on_lookup_fails_instead_of_looping(started, runner, bucket):
    class Broken(LocalBucket):
        def exists(self, key):
            raise OSError("down")

    d = queue.Dispatcher(runner, storage=Broken(bucket.root))
    b = started()
    checkpoint(bucket, b.id)
    runner.alive.clear()
    d.watchdog()
    assert load(b.id).failure_kind == "interrupted"
