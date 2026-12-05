"""Notification sweep loop: ``outbox.sweep()`` every ``SWEEP_INTERVAL_S`` (5 s) while the service is up.

Started/stopped by ``notify.routes.start``/``stop`` (a lifespan module in ``code0.main``). Each sweep
runs in a worker thread; an exception is logged and the loop keeps going. ``sweep`` is re-exported
for callers that used the 3A stub.
"""

from __future__ import annotations

import asyncio
import contextlib

from fastapi import FastAPI

from code0.logging import get_logger

from . import outbox

log = get_logger("code0.notify")

SWEEP_INTERVAL_S = 5.0
STOP_WAIT_S = 25.0
_STATE_KEY = "notify_loop_task"


def sweep(limit: int = 50, budget_s: float = 10.0) -> int:
    """Enqueue new outbox rows and send due ones; returns the sent count (``outbox.sweep``)."""
    return outbox.sweep(limit=limit, budget_s=budget_s)


async def _run(stopping: asyncio.Event) -> None:
    while not stopping.is_set():
        try:
            await asyncio.to_thread(outbox.sweep)
        except Exception as exc:  # noqa: BLE001 — never let the loop die
            log.error("notify_sweep_failed", extra={"error_type": type(exc).__name__})
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stopping.wait(), SWEEP_INTERVAL_S)


async def start(app: FastAPI) -> None:
    current = getattr(app.state, _STATE_KEY, None)
    if current is None or current[0].done():
        stopping = asyncio.Event()
        task = asyncio.create_task(_run(stopping), name="code0-notify-sweep")
        setattr(app.state, _STATE_KEY, (task, stopping))


async def stop(app: FastAPI) -> None:
    """Let an in-flight sweep finish (it is bounded: ~10 s budget + one send), then stop."""
    current = getattr(app.state, _STATE_KEY, None)
    if current is None:
        return
    task, stopping = current
    stopping.set()
    try:
        await asyncio.wait_for(asyncio.shield(task), STOP_WAIT_S)
    except (TimeoutError, asyncio.CancelledError, Exception):  # noqa: BLE001
        task.cancel()
    setattr(app.state, _STATE_KEY, None)
