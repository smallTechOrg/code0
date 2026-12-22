"""Slice 5E (H4) — ``POST /internal/tick`` does the background work with the in-process loops NOT
running (an app without lifespan, or a live server with ``lifespan="off"``): dispatch after a usage
limit, intake deadlines → defaults + the next round before the answer, the outbox, hourly pruning; auth;
single-flight; safe alongside the dispatcher loop and itself (spec/architecture.md → "Background work
while scaled to zero", spec/api.md → ``POST /internal/tick``)."""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import shutil
import sys
import threading
import time
import uuid
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select, update

from code0.db.engine import session_scope
from code0.db.models import (
    Build,
    ClaudePoolStatus,
    TenantSettings,
    NotificationRow,
    QuestionCard,
    WebSession,
    utcnow,
)

ROOT = Path(__file__).resolve().parents[3]
FIX = ROOT / "tests" / "fixtures"
AUD = "http://testserver"
RESULT_KEYS = {"dispatched", "expired_cards", "intake_started", "sent", "cancelled_idle", "pruned", "ms",
               "skipped"}


def _load(name: str, filename: str):
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, FIX / filename)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


G = _load("code0_tests_fake_google_oidc", "fake_google_oidc.py")


@pytest.fixture(autouse=True)
def _fresh_tick():
    from code0.builds import tick

    tick.reset_state()
    yield
    from code0.intake import loop

    assert loop.wait_in_flight(30)   # rounds a tick started end inside this test, never the next
    loop.shutdown()
    tick.reset_state()


def _trust(monkeypatch, fake, aud: str) -> None:
    from code0.auth import google_idtoken
    from code0.config import reset_settings

    google_idtoken.reset_key_cache()
    monkeypatch.setenv("CODE0_GOOGLE_CERTS_URL", fake.certs_url)
    monkeypatch.setenv("CODE0_INTERNAL_URL", aud)
    monkeypatch.setenv("CODE0_DEMOS_SA_EMAIL", G.DEMOS_SA)
    monkeypatch.setenv("CODE0_SCHEDULER_SA_EMAIL", G.SCHEDULER_SA)
    reset_settings()


@pytest.fixture
def google(monkeypatch):
    from code0.auth import google_idtoken

    fake = G.FakeGoogleOidc().start()
    _trust(monkeypatch, fake, AUD)
    try:
        yield fake
    finally:
        fake.stop()
        google_idtoken.reset_key_cache()


def scheduler(google, aud: str = AUD) -> dict[str, str]:
    return {"Authorization": f"Bearer {google.mint(G.SCHEDULER_SA, aud)}"}


def _row(build_id: str) -> Build:
    with session_scope() as s:
        b = s.get(Build, build_id)
        s.expunge(b)
        return b


def _intake_cards(build_id: str) -> list[QuestionCard]:
    with session_scope() as s:
        out = list(s.execute(select(QuestionCard).where(QuestionCard.build_id == build_id,
                                                        QuestionCard.source == "intake")
                             .order_by(QuestionCard.created_at)).scalars())
        for c in out:
            s.expunge(c)
        return out


def _queued(make_build, tenant: str = "smalltech", **fields) -> Build:
    from code0.builds import queue

    b = make_build(tenant=tenant, **fields)
    with session_scope() as s:
        queue.enqueue(s, b.id)
    return b


# ---- (a) a usage limit ends while nobody has code0 open → the tick dispatches -----------------------


@pytest.fixture
def live_off(monkeypatch, google):
    """The real app on a free port with ``lifespan="off"`` — no dispatcher/intake/outbox loop runs."""
    import uvicorn

    from code0.config import reset_settings

    with __import__("socket").socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    _trust(monkeypatch, google, url)
    monkeypatch.setenv("CODE0_PORT", str(port))
    reset_settings()
    from code0.main import create_app

    server = uvicorn.Server(uvicorn.Config(create_app(), host="127.0.0.1", port=port, log_config=None,
                                           lifespan="off", access_log=False))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started:
        assert time.monotonic() < deadline, "server did not start"
        time.sleep(0.05)
    try:
        yield url
    finally:
        server.should_exit = True
        thread.join(timeout=20)


def test_a_limited_tenant_s_queued_build_is_dispatched_by_the_tick_after_the_reset(
        live_off, google, stub_worker, make_build, h):
    reset_at = utcnow() + timedelta(seconds=2)
    with session_scope() as s:
        s.add(ClaudePoolStatus(pool="owner", state="limited", resets_at=reset_at, message="limit"))
    b = _queued(make_build)
    with httpx.Client(base_url=live_off, timeout=30) as c:
        r = c.post("/internal/tick", headers=scheduler(google, live_off))
        assert r.status_code == 200, r.text
        assert r.json()["dispatched"] == 0 and _row(b.id).status == "queued"   # still limited
        time.sleep(max(0.0, (reset_at - utcnow()).total_seconds()) + 0.2)
        r = c.post("/internal/tick", headers=scheduler(google, live_off))
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == RESULT_KEYS and body["dispatched"] == 1 and body["skipped"] is False
    assert _row(b.id).status == "running"
    rec = h.wait_for(lambda: stub_worker.record(b.id).get("claimed") and stub_worker.record(b.id),
                     timeout=20)
    assert rec["claimed"] is True                     # the stub worker claimed it from this server
    with session_scope() as s:
        status = s.get(ClaudePoolStatus, "owner")
        assert status.state == "ok" and status.resets_at is None          # reset_expired_limits ran


# ---- (b) an intake card past its deadline → defaults + the next round, before the tick answers -----


@pytest.fixture
def intake_scenario(tmp_path, fake_claude, monkeypatch):
    from code0.config import reset_settings

    monkeypatch.setenv("CODE0_INTAKE_MIN_ROUNDS", "2")
    monkeypatch.setenv("CODE0_INTAKE_MAX_ROUNDS", "6")
    reset_settings()
    d = tmp_path / "scenario"
    d.mkdir()
    for name in ("round_1", "round_2"):
        shutil.copy(FIX / "intake" / "e2e" / f"{name}.json", d / f"{name}.json")
    fake_claude.use(d)
    return fake_claude


def _intake_build(make_user) -> str:
    from code0.builds import queue

    user = make_user(email="ed@smalltech.in", name="Ed")

    class U:
        tenant = user.tenant
        user_id = user.id

    with session_scope() as s:
        return queue.create_build(s, U, "a booking page for our meeting rooms", "phase1", False).id


async def test_an_overdue_intake_card_is_assumed_and_the_next_round_runs_before_the_answer(
        client, google, intake_scenario, make_user):
    from code0.intake import service

    bid = _intake_build(make_user)
    assert service.run_round(bid) == "questions"
    with session_scope() as s:
        s.execute(update(QuestionCard).where(QuestionCard.build_id == bid)
                  .values(deadline_at=utcnow() - timedelta(seconds=1)))
    r = await client.post("/internal/tick", headers=scheduler(google))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["expired_cards"] == 1 and body["intake_started"] == 1
    cards = _intake_cards(bid)                       # the round finished BEFORE the tick answered
    assert [(c.round, c.status) for c in cards] == [(1, "assumed"), (2, "pending")]
    assert cards[0].consumed_at is not None
    assert len(intake_scenario.calls()) == 2
    assert "This is round 2" in intake_scenario.calls()[1]["stdin"]
    # nothing more to do: a second tick starts no round and calls Claude no more
    r = await client.post("/internal/tick", headers=scheduler(google))
    assert r.json()["intake_started"] == 0 and len(intake_scenario.calls()) == 2


async def test_a_build_waiting_on_a_person_gets_no_round(client, google, intake_scenario, make_user):
    from code0.intake import service

    bid = _intake_build(make_user)
    assert service.run_round(bid) == "questions"            # card pending, deadline in the future
    r = await client.post("/internal/tick", headers=scheduler(google))
    assert r.json()["intake_started"] == 0 and r.json()["expired_cards"] == 0
    assert len(intake_scenario.calls()) == 1


# ---- (c) a due outbox row is sent by the tick --------------------------------------------------------


@pytest.fixture
def zer0_notify(monkeypatch):
    from code0.config import reset_settings
    from code0.notify.base import reset_notifier

    fake = _load("code0_tests_fake_zer0_notify", "fake_zer0_notify.py").FakeZer0Notify().start()
    monkeypatch.setenv("CODE0_NOTIFIER", "zer0")
    monkeypatch.setenv("CODE0_ZER0_NOTIFY_URL", fake.url)
    monkeypatch.setenv("CODE0_ZER0_CLIENT_ID", fake.client_id)
    monkeypatch.setenv("CODE0_ZER0_CLIENT_SECRET", fake.client_secret)
    monkeypatch.setenv("CODE0_PUBLIC_URL", "https://code0.example.test")
    reset_settings()
    reset_notifier()
    try:
        yield fake
    finally:
        fake.stop()
        reset_notifier()


async def test_a_due_notification_is_sent_by_the_tick(client, google, zer0_notify, make_build):
    from code0 import questions
    from code0.builds import queue

    b = make_build(status="running", notify=True, title="Grocery list", started_at=utcnow(),
                   heartbeat_at=utcnow())   # no runner_ref: the watchdog leaves it alone
    with session_scope() as s:
        queue.open_build_question(s, queue.lock_build(s, b.id), questions.AskUserInput.model_validate({
            "context": "Need to pick the storage",
            "questions": [{"question": "Where should files live?",
                           "options": [{"label": "Disk", "description": ""},
                                       {"label": "SQLite", "description": ""}],
                           "multi_select": False, "default": ["Disk"]}]}))
    r = await client.post("/internal/tick", headers=scheduler(google))
    assert r.status_code == 200 and r.json()["sent"] == 1
    assert len(zer0_notify.requests) == 1 and zer0_notify.requests[0]["body"]["kind"] == "needs_you"
    with session_scope() as s:
        [row] = s.execute(select(NotificationRow)).scalars().all()
        assert row.status == "sent"
    r = await client.post("/internal/tick", headers=scheduler(google))
    assert r.json()["sent"] == 0 and len(zer0_notify.requests) == 1             # idempotent


# ---- (d) auth ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("headers", [
    {}, {"Authorization": "Bearer "}, {"Authorization": "Basic Zm9vOmJhcg=="},
    {"Authorization": "Bearer not-a-jwt"},
])
async def test_no_or_bad_token_is_401_and_nothing_runs(client, google, headers, make_build, monkeypatch):
    from code0.builds import tick

    called = []
    monkeypatch.setattr(tick, "run_tick_ex", lambda **kw: called.append(kw))
    r = await client.post("/internal/tick", headers=headers)
    assert r.status_code == 401
    assert r.json()["error"] == {"code": "unauthenticated", "message": "Not allowed.",
                                 "detail": r.json()["error"].get("detail")}
    assert called == []


async def test_demos_token_and_wrong_audience_are_401(client, google, monkeypatch):
    from code0.builds import tick

    called = []
    monkeypatch.setattr(tick, "run_tick_ex", lambda **kw: called.append(kw))
    for token in (google.mint(G.DEMOS_SA, AUD), google.mint(G.SCHEDULER_SA, "https://other.example")):
        r = await client.post("/internal/tick", headers={"Authorization": f"Bearer {token}"})
        assert r.status_code == 401 and r.json()["error"]["message"] == "Not allowed."
    assert called == []


async def test_the_local_token_is_accepted_locally(client):
    from code0.auth.google_idtoken import local_token

    r = await client.post("/internal/tick", headers={"Authorization": f"Bearer {local_token()}"})
    assert r.status_code == 200 and set(r.json()) == RESULT_KEYS


# ---- (e) single-flight: two concurrent ticks → one answers skipped -----------------------------------


async def test_two_concurrent_ticks_one_is_skipped(client, google, monkeypatch):
    from code0.intake import service

    entered, release = threading.Event(), threading.Event()
    real = service.expire_overdue

    def slow(*a, **kw):
        entered.set()
        release.wait(10)
        return real(*a, **kw)

    monkeypatch.setattr(service, "expire_overdue", slow)
    first = asyncio.create_task(client.post("/internal/tick", headers=scheduler(google)))
    assert await asyncio.to_thread(entered.wait, 10)
    t0 = time.monotonic()
    second = await client.post("/internal/tick", headers=scheduler(google))
    assert time.monotonic() - t0 < 2.0                    # it did not wait for the first one's steps
    release.set()
    first = await first
    assert first.status_code == 200 and second.status_code == 200
    assert first.json()["skipped"] is False and second.json()["skipped"] is True
    assert {k: v for k, v in second.json().items() if k not in ("ms", "skipped")} == dict.fromkeys(
        RESULT_KEYS - {"ms", "skipped"}, 0)


# ---- idempotent and safe alongside the in-process loops and itself -----------------------------------


class SlowRunner:
    """A recording runner whose calls take a moment (widens any race window)."""

    def __init__(self):
        self.started: list[str] = []
        self.alive: set[str] = set()
        self._lock = threading.Lock()

    def start(self, build_id, env):
        time.sleep(0.05)
        with self._lock:
            self.started.append(build_id)
            ref = f"local:{3000 + len(self.started)}"
            self.alive.add(ref)
        return ref

    def is_alive(self, ref):
        time.sleep(0.01)
        return ref in self.alive

    def stop(self, ref):
        time.sleep(0.02)
        self.alive.discard(ref)


def test_overlapping_ticks_and_the_dispatcher_loop_never_double_dispatch(make_build, monkeypatch):
    """Several ticks (the per-process single-flight lock taken out of the way, as for two instances)
    racing the dispatcher loop's own ``tick()``: each queued build starts exactly once, one per tenant."""
    from code0.builds import queue, tick

    runner = SlowRunner()
    dispatcher = queue.Dispatcher(runner)

    class App:
        class state:
            pass

    App.state.dispatcher = dispatcher
    tick.start(App)
    try:
        tenants = [f"t{i}" for i in range(4)]
        monkeypatch.setenv("CODE0_CREDENTIALS_STORE", "db")      # R2-D: one slot per login pool
        from code0.config import reset_settings

        reset_settings()
        with session_scope() as s:
            for t in tenants:
                s.add(TenantSettings(tenant=t, claude_token_set=True))
        builds = [_queued(make_build, tenant=t) for t in tenants for _ in range(2)]

        class NoLock:
            def acquire(self, blocking=True):
                return True

            def release(self):
                pass

        monkeypatch.setattr(tick, "_tick_lock", NoLock())
        barrier = threading.Barrier(6)
        errors: list[BaseException] = []

        def run(fn):
            try:
                barrier.wait(5)
                fn()
            except BaseException as e:  # noqa: BLE001
                errors.append(e)

        jobs = [lambda: tick.run_tick(budget_s=5, wait_intake=False, hourly=False)] * 4 + [dispatcher.tick] * 2
        threads = [threading.Thread(target=run, args=(j,)) for j in jobs]
        for t in threads:
            t.start()
        for t in threads:
            t.join(20)
        assert not errors, errors
        assert len(runner.started) == len(set(runner.started)) == len(tenants)    # once each, 1/tenant
        with session_scope() as s:
            rows = s.execute(select(Build.tenant, Build.status).where(
                Build.id.in_([b.id for b in builds]))).all()
        running = [t for t, st in rows if st == "running"]
        assert sorted(running) == tenants
        # and again: idempotent — nothing new to start while every tenant's slot is busy
        assert tick.run_tick(budget_s=5, wait_intake=False, hourly=False).dispatched == 0
        assert len(runner.started) == len(tenants)
    finally:
        asyncio.run(tick.stop(App))


def test_the_watchdog_never_runs_twice_at_once_in_a_process(make_build):
    """The tick's watchdog and the dispatcher loop's are serialised: a dead worker with a checkpoint is
    re-queued and re-dispatched once, never twice."""
    from code0.builds import queue, tick
    from code0.config import get_settings
    from code0.storage import LocalBucket, bundle_key, state_key

    runner = SlowRunner()
    bucket = LocalBucket(get_settings().data_path / "bucket")
    dispatcher = queue.Dispatcher(runner, storage=bucket)
    inside, peak, lock = [0], [0], threading.Lock()
    original = dispatcher.watchdog

    def watched():                       # the real watchdog, instrumented (the guard wraps this)
        with lock:
            inside[0] += 1
            peak[0] = max(peak[0], inside[0])
        try:
            time.sleep(0.05)
            return original()
        finally:
            with lock:
                inside[0] -= 1

    dispatcher.watchdog = watched

    class App:
        class state:
            pass

    App.state.dispatcher = dispatcher
    tick.start(App)
    try:
        b = _queued(make_build)
        assert dispatcher.tick() == [b.id]
        bucket.put_bytes(state_key(b.id), b'{"claude_session_id": "s"}')
        bucket.put_bytes(bundle_key(b.id), b"bundle")
        with session_scope() as s:                                 # the worker died a while ago
            s.execute(update(Build).where(Build.id == b.id)
                      .values(heartbeat_at=utcnow() - timedelta(minutes=10)))
        runner.alive.clear()
        barrier = threading.Barrier(4)

        def run(fn):
            barrier.wait(5)
            fn()

        jobs = [lambda: tick.run_tick(budget_s=5, wait_intake=False, hourly=False), dispatcher.tick,
                dispatcher.tick, dispatcher.tick]
        threads = [threading.Thread(target=run, args=(j,)) for j in jobs]
        for t in threads:
            t.start()
        for t in threads:
            t.join(20)
        assert peak[0] == 1                                   # never two watchdog passes at once
        row = _row(b.id)
        assert row.resume_attempts == 1                       # re-queued exactly once
        assert runner.started.count(b.id) == 2                # first start + one resume
        assert row.status == "running"
    finally:
        asyncio.run(tick.stop(App))


def test_a_failing_step_is_logged_and_the_others_still_run(make_build, monkeypatch, caplog):
    from code0.builds import queue, tick
    from code0.intake import service

    runner = SlowRunner()

    class App:
        class state:
            dispatcher = queue.Dispatcher(runner)

    tick.start(App)
    try:
        b = _queued(make_build)

        def boom(*a, **kw):
            raise RuntimeError("expire failed")

        monkeypatch.setattr(service, "expire_overdue", boom)
        with caplog.at_level(logging.INFO, logger="code0.tick"):
            r = tick.run_tick(budget_s=5, wait_intake=False)
        assert r.dispatched == 1 and runner.started == [b.id] and r.expired_cards == 0
        failed = [rec for rec in caplog.records if rec.getMessage() == "tick_step_failed"]
        assert [getattr(rec, "step", None) for rec in failed] == ["expire_overdue"]
        done = [rec for rec in caplog.records if rec.getMessage() == "tick"]
        assert done and getattr(done[-1], "dispatched", None) == 1
        assert b.id not in " ".join(str(vars(rec)) for rec in done)          # counts, never ids
    finally:
        asyncio.run(tick.stop(App))


# ---- hourly pruning ---------------------------------------------------------------------------------


def test_hourly_prune_sessions_and_notifications(make_user, make_build):
    from code0.builds import tick

    user = make_user()
    now = utcnow()
    with session_scope() as s:
        for name, expires in (("old", now - timedelta(hours=25)), ("young", now - timedelta(hours=23)),
                              ("live", now + timedelta(hours=1))):
            s.add(WebSession(id_hash=f"h-{name}", user_id=user.id, role="editor", csrf_token="c",
                             created_at=now - timedelta(days=8), expires_at=expires))
    b = make_build(status="succeeded")
    old = now - timedelta(days=91)
    with session_scope() as s:
        for seq, (status, created) in enumerate((("sent", old), ("skipped", old), ("failed", old),
                                                 ("pending", old), ("sent", now - timedelta(days=89))),
                                                start=1):
            s.add(NotificationRow(id=uuid.uuid4(), build_id=b.id, event_seq=seq, tenant="smalltech",
                                  recipient_sub="s", kind="succeeded", status=status,
                                  next_attempt_at=now + timedelta(days=1), created_at=created))
    r = tick.run_tick(budget_s=5, wait_intake=False)
    assert r.pruned == 1 + 3
    with session_scope() as s:
        assert sorted(s.execute(select(WebSession.id_hash)).scalars()) == ["h-live", "h-young"]
        left = sorted((n.status, n.event_seq) for n in s.execute(select(NotificationRow)).scalars())
        assert left == [("pending", 4), ("sent", 5)]
    assert tick.run_tick(budget_s=5, wait_intake=False).pruned == 0        # within the hour: no prune
