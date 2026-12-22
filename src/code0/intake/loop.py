"""Intake loop (spec/architecture.md → Data flow step 4): a 1 s tick that

1. turns overdue intake cards into defaults (``assumed`` + ``Assumed:`` highlight), and
2. runs the next round for every build in ``intake`` that needs one (``service.next_action``): a card
   answered/assumed but not yet consumed, a usage-limit error whose resume time passed, or a build
   with no card at all (round 1 lost to a restart — this is the restart recovery: everything the
   loop needs is in the DB, so a fresh server simply picks up where the old one stopped).

Rounds run on one bounded thread pool per process, reached through the module-level ``submit(build_id)``
(Phase 5: the loop and ``POST /internal/tick`` / the per-request nudge share it — ``builds.tick``;
created lazily when the loop isn't started). Duplicates are dropped while a build's round is queued or
running; ``service.round_guard`` (the ``intake_lease_until`` lease) still keeps one call per build in flight across processes.
"""

from __future__ import annotations

import asyncio
import contextvars
import threading
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import wait as wait_futures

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


# ---- the process's intake executor (Phase 5) --------------------------------------------------------

_executor: ThreadPoolExecutor | None = None
_pending: dict[str, Future] = {}
_lock = threading.Lock()


def _ensure_executor() -> ThreadPoolExecutor:
    global _executor
    if _executor is None:
        _executor = ThreadPoolExecutor(MAX_PARALLEL_ROUNDS, thread_name_prefix="code0-intake")
    return _executor


def _forget(build_id: str, fut: Future) -> None:
    with _lock:
        if _pending.get(build_id) is fut:
            del _pending[build_id]
            _retry_wanted.discard(build_id)


_retry_wanted: set[str] = set()


def _run(build_id: str, retry: bool):
    with _lock:
        if build_id in _retry_wanted:
            _retry_wanted.discard(build_id)
            retry = True
    return service.run_round(build_id, retry=retry)


def submit(build_id: str, retry: bool = False) -> Future | None:
    """Schedule ``service.run_round(build_id)`` on this process's intake executor without blocking the
    caller. Returns its future, or None when that build's round is already queued/running here."""
    with _lock:
        pending = _pending.get(build_id)
        if pending is not None:
            if retry:
                _retry_wanted.add(build_id)   # the queued round upgrades to retry=True
            return None
        fut = _ensure_executor().submit(contextvars.copy_context().run, _run, build_id, retry)
        _pending[build_id] = fut
    fut.add_done_callback(lambda f, b=build_id: _forget(b, f))
    return fut


def in_flight_count() -> int:
    with _lock:
        return sum(1 for f in _pending.values() if not f.done())


def wait_in_flight(timeout_s: float) -> bool:
    """Wait (≤ ``timeout_s``) for the rounds this process has queued or running; True when none is
    left. Used by the tick, so a request holds CPU while a Claude call runs (scale to zero)."""
    with _lock:
        futures = [f for f in _pending.values() if not f.done()]
    if not futures:
        return True
    _done, not_done = wait_futures(futures, timeout=max(0.0, timeout_s))
    return not not_done


def shutdown() -> None:
    """Drop queued rounds (the next start picks them up from the DB); a running CLI call finishes
    (≤ 180 s) — ``run_json`` reaps its process group either way."""
    global _executor
    with _lock:
        executor, _executor = _executor, None
        _pending.clear()
        _retry_wanted.clear()
    if executor is not None:
        executor.shutdown(wait=False, cancel_futures=True)


class IntakeLoop:
    def __init__(self, interval_s: float = TICK_INTERVAL_S):
        self.interval_s = interval_s
        self._task: asyncio.Task | None = None
        self._stopping: asyncio.Event | None = None

    def _submit(self, build_id: str) -> None:
        submit(build_id)

    def submit(self, build_id: str) -> None:
        """Schedule a round now (e.g. the POST /api/builds hook) without blocking the caller."""
        submit(build_id)

    async def start(self) -> None:
        self._stopping = asyncio.Event()
        _ensure_executor()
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
        shutdown()

    async def _loop(self) -> None:
        assert self._stopping is not None
        while not self._stopping.is_set():
            try:
                await asyncio.to_thread(tick, submit)
            except Exception:  # noqa: BLE001 — the loop must survive a bad tick
                log.error("intake_tick_failed", exc_info=True)
            try:
                await asyncio.wait_for(self._stopping.wait(), timeout=self.interval_s)
            except asyncio.TimeoutError:
                pass
