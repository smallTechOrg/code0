"""Slice 5E (H4) — the per-request nudge (``builds.tick.NudgeMiddleware``): every ``/api/*`` request may
schedule the light tick off the request path, at most once per ``NUDGE_MIN_INTERVAL_S`` per process,
single-flight, never awaited (spec/architecture.md → "Background work while scaled to zero")."""

from __future__ import annotations

import asyncio
import logging
import statistics
import threading
import time

import pytest

from code0.db.engine import session_scope
from code0.db.models import Build


@pytest.fixture(autouse=True)
def _fresh_tick():
    from code0.builds import tick

    tick.reset_state()
    yield
    tick.disarm_nudge(wait_s=5)
    from code0.intake import loop

    assert loop.wait_in_flight(30)   # rounds a nudge started end inside this test, never the next
    loop.shutdown()
    tick.reset_state()


@pytest.fixture
def calls(monkeypatch):
    """Replace ``run_tick`` with a recorder; ``calls.block`` holds it until ``calls.release.set()``."""
    from code0.builds import tick

    class Calls(list):
        block = False
        entered = threading.Event()
        release = threading.Event()

    rec = Calls()

    def fake_run_tick(**kw):
        rec.append(kw)
        rec.entered.set()
        if rec.block:
            rec.release.wait(10)
        return None

    monkeypatch.setattr(tick, "run_tick", fake_run_tick)
    yield rec
    rec.release.set()


def _wait(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "condition not met"
        time.sleep(0.01)


async def test_20_api_requests_within_a_second_run_the_tick_once(client, calls):
    from code0.builds import tick

    tick.arm_nudge()
    t0 = time.monotonic()
    for _ in range(20):
        r = await client.get("/api/builds")
        assert r.status_code == 401                 # unauthenticated, but it went through the nudge
    assert time.monotonic() - t0 < 1.0
    _wait(lambda: len(calls) >= 1)
    await asyncio.sleep(0.2)
    assert calls == [{"budget_s": 5.0, "wait_intake": False, "hourly": False}]


async def test_only_api_paths_nudge(client, calls):
    from code0.builds import tick

    tick.arm_nudge()
    for path in ("/health", "/", "/internal/demos/b_aaaaaaaaaa", "/apps/b_aaaaaaaaaa/", "/apix"):
        await client.get(path)
    await client.post("/internal/tick")
    await asyncio.sleep(0.2)
    assert calls == []
    await client.get("/api/me")
    _wait(lambda: len(calls) == 1)


async def test_an_app_without_lifespan_never_nudges(client, calls):
    for _ in range(3):
        await client.get("/api/builds")
    await asyncio.sleep(0.2)
    assert calls == []


async def test_a_blocked_nudge_adds_under_50ms_and_stays_single_flight(client, calls, monkeypatch):
    from code0.builds import tick

    base = []
    for _ in range(5):                                       # not armed: the request alone
        t0 = time.perf_counter()
        await client.get("/api/builds")
        base.append(time.perf_counter() - t0)
    calls.block = True
    monkeypatch.setattr(tick, "NUDGE_MIN_INTERVAL_S", 0.01)
    tick.arm_nudge()
    t0 = time.perf_counter()
    r = await client.get("/api/builds")
    took = time.perf_counter() - t0
    assert r.status_code == 401
    assert await asyncio.to_thread(calls.entered.wait, 5)   # the nudge is running, blocked
    assert took - statistics.median(base) < 0.05, (took, base)
    for _ in range(5):                                       # interval passed, but one is still running
        await asyncio.sleep(0.02)
        t0 = time.perf_counter()
        await client.get("/api/builds")
        assert time.perf_counter() - t0 < 0.5
    assert len(calls) == 1
    calls.release.set()
    calls.block = False
    await asyncio.sleep(0.05)
    _wait(lambda: tick._nudge_future is None or tick._nudge_future.done())
    await client.get("/api/builds")
    _wait(lambda: len(calls) == 2)


async def test_a_failing_nudge_never_fails_a_request(client, monkeypatch, caplog):
    from code0.builds import tick

    def boom(**kw):
        raise RuntimeError("tick exploded")

    monkeypatch.setattr(tick, "run_tick", boom)
    tick.arm_nudge()
    with caplog.at_level(logging.ERROR, logger="code0.tick"):
        r = await client.get("/api/builds")
        assert r.status_code == 401
        _wait(lambda: any(rec.getMessage() == "tick_nudge_failed" for rec in caplog.records))


async def test_the_nudge_does_the_light_tick_for_real(client, make_build, monkeypatch):
    """Armed by the module's lifespan hook (with the app's dispatcher): one /api request → the queued
    build is dispatched in the background (no loop runs)."""
    from code0.builds import queue, tick

    started: list[str] = []

    class Runner:
        def start(self, build_id, env):
            started.append(build_id)
            return "local:4242"

        def is_alive(self, ref):
            return True

        def stop(self, ref):
            pass

    class App:
        class state:
            dispatcher = queue.Dispatcher(Runner())

    b = make_build(status="intake")
    with session_scope() as s:
        queue.enqueue(s, b.id)
    tick.start(App)
    try:
        await client.get("/api/builds")
        _wait(lambda: started == [b.id])
        with session_scope() as s:
            assert s.get(Build, b.id).status == "running"
    finally:
        await tick.stop(App)
    assert tick._nudge_armed is False


async def test_the_full_lifespan_arms_and_disarms_the_nudge(app):
    from code0.builds import tick

    async with app.router.lifespan_context(app):
        assert tick._nudge_armed is True
        assert tick.get_dispatcher() is app.state.dispatcher
    assert tick._nudge_armed is False
    tick.nudge()                                           # disarmed: a no-op
    assert tick._nudge_future is None
