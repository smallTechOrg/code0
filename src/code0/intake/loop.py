"""Intake loop (spec/architecture.md → Data flow step 4): a 1 s tick that

1. turns overdue intake cards into defaults (``assumed`` + ``Assumed:`` highlight), and
2. runs the next round for every build in ``intake`` that needs one (``service.next_action``): a card
   answered/assumed but not yet consumed, a usage-limit error whose resume time passed, or a build
   with no card at all (round 1 lost to a restart — this is the restart recovery: everything the
   loop needs is in the DB, so a fresh server simply picks up where the old one stopped).

Rounds run on a small thread pool; ``service.round_guard`` keeps one call per build in flight.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

from code0.logging import get_logger

from . import service

log = get_logger("code0.intake.loop")

TICK_INTERVAL_S = 1.0
MAX_PARALLEL_ROUNDS = 4


def tick(submit: Callable[[str], object] | None = None) -> list[str]:
    """One pass. ``submit(build_id)`` schedules a round (default: run it inline). Returns the ids
    of the builds whose round was scheduled."""
    service.expire_overdue()
    run = submit or service.run_round
    scheduled = []
    for build_id in service.builds_needing_round():
        if service.in_flight(build_id):
            continue
        run(build_id)
        scheduled.append(build_id)
    return scheduled


class IntakeLoop:
    def __init__(self, interval_s: float = TICK_INTERVAL_S):
        self.interval_s = interval_s
        self._executor: ThreadPoolExecutor | None = None
        self._task: asyncio.Task | None = None
        self._stopping: asyncio.Event | None = None
        self._pending: set[str] = set()

    def _submit(self, build_id: str) -> None:
        if build_id in self._pending or self._executor is None:
            return
        self._pending.add(build_id)
        fut = self._executor.submit(service.run_round, build_id)
        fut.add_done_callback(lambda _f, b=build_id: self._pending.discard(b))

    def submit(self, build_id: str) -> None:
        """Schedule a round now (e.g. the POST /api/builds hook) without blocking the caller."""
        self._submit(build_id)

    async def start(self) -> None:
        self._stopping = asyncio.Event()
        self._executor = ThreadPoolExecutor(MAX_PARALLEL_ROUNDS, thread_name_prefix="code0-intake")
        self._task = asyncio.create_task(self._loop(), name="code0-intake-loop")

    async def stop(self) -> None:
        if self._stopping is not None:
            self._stopping.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=5)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._task.cancel()
            self._task = None
        if self._executor is not None:
            # Queued rounds are dropped (the next start picks them up from the DB); a running
            # CLI call finishes (≤ 180 s) — run_json reaps its process group either way.
            self._executor.shutdown(wait=False, cancel_futures=True)
            self._executor = None

    async def _loop(self) -> None:
        assert self._stopping is not None
        while not self._stopping.is_set():
            try:
                await asyncio.to_thread(tick, self._submit)
            except Exception:  # noqa: BLE001 — the loop must survive a bad tick
                log.error("intake_tick_failed", exc_info=True)
            try:
                await asyncio.wait_for(self._stopping.wait(), timeout=self.interval_s)
            except asyncio.TimeoutError:
                pass
