"""The 5 s sweep loop: runs ``outbox.sweep`` repeatedly, survives errors, stops cleanly."""

from __future__ import annotations

import asyncio
import threading
import time
from types import SimpleNamespace

from code0.notify import loop, outbox, routes


def fake_app():
    return SimpleNamespace(state=SimpleNamespace())


async def test_loop_sweeps_repeatedly_and_survives_errors(monkeypatch):
    calls = []

    def sweep(*a, **kw):
        calls.append(time.monotonic())
        if len(calls) == 1:
            raise RuntimeError("db hiccup")
        return 0

    monkeypatch.setattr(outbox, "sweep", sweep)
    monkeypatch.setattr(loop, "SWEEP_INTERVAL_S", 0.02)
    app = fake_app()
    await routes.start(app)
    for _ in range(100):
        if len(calls) >= 3:
            break
        await asyncio.sleep(0.02)
    await routes.stop(app)
    assert len(calls) >= 3
    n = len(calls)
    await asyncio.sleep(0.1)
    assert len(calls) == n          # stopped


async def test_stop_waits_for_an_in_flight_sweep(monkeypatch):
    started, finished = threading.Event(), threading.Event()

    def slow_sweep(*a, **kw):
        started.set()
        time.sleep(0.3)
        finished.set()
        return 0

    monkeypatch.setattr(outbox, "sweep", slow_sweep)
    app = fake_app()
    await loop.start(app)
    await asyncio.to_thread(started.wait, 5)
    await loop.stop(app)
    assert finished.is_set()
    await loop.stop(app)            # idempotent


def test_loop_sweep_delegates_to_outbox(monkeypatch):
    seen = {}
    monkeypatch.setattr(outbox, "sweep", lambda limit, budget_s: seen.update(limit=limit, budget=budget_s) or 7)
    assert loop.sweep(limit=3, budget_s=1.5) == 7 and seen == {"limit": 3, "budget": 1.5}
