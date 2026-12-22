"""Background work while scaled to zero (Phase 5, H4/M2; spec/architecture.md → "Background work while
scaled to zero", spec/api.md → ``POST /internal/tick``).

On Cloud Run the in-process loops (dispatcher 2 s, intake 1 s, outbox 5 s) only get CPU while a request
is in flight, so correctness no longer depends on them:

- ``POST /internal/tick`` (Cloud Scheduler, every minute; role ``scheduler``, verified off the event
  loop) runs ``run_tick(budget_s=240, wait_intake=True)``: 1. single-flight per process;
  2. ``Dispatcher.reset_expired_limits()``; 3. ``Dispatcher.watchdog()``; 4. ``Dispatcher.dispatch()``;
  5. ``intake.service.expire_overdue()``; 6. every actionable intake build (one SQL, M2) →
  ``intake.loop.submit``; 7. ``notify.outbox.sweep(50, ≤ 10 s)``, then (R3-G) ``repo.publish.sweep(≤ 30 s)`` and ``repo.watch.sweep(≤ 20 s)``
  (their counts are logged by the steps, not part of ``TickResult``); and at most once per hour per process
  ``intake.service.cancel_idle()`` + pruning (sessions, notifications); 8. wait for this process's
  in-flight intake rounds up to what is left of the budget (a request holding CPU is what lets a Claude
  call run on request-based CPU). Each step is wrapped (``tick_step_failed`` with the step name; the
  rest still run). A tick that finds another one in steps 1–7 skips them and only waits (8) →
  ``skipped: true``. Logged ``event=tick`` with the counts (never ids).
- ``NudgeMiddleware`` (``/api/*``): at most once per ``NUDGE_MIN_INTERVAL_S`` per process and only when
  no nudge is running, submits ``run_tick(budget_s=5, wait_intake=False, hourly=False)`` to a one-thread
  executor and returns at once — never awaited, never on the request path. The nudge is armed by this
  module's lifespan hook (``start``) and disarmed by ``stop``: an app without lifespan never nudges.

**R1-S:** with ``CODE0_ENV=production`` no loop runs (``Settings.in_process_loops``); everything above
runs only while a request reaches this revision, which Cloud Run does only for serving revisions.
``dispatch_soon()`` is the nudge without its spacing, called when an intake round queues a build.

Safe to run concurrently with itself and with the in-process loops: dispatch serialises per Claude login pool with
a Postgres advisory lock and re-checks the slot under it; card expiry and idle cancel re-check under the
build's row lock; intake rounds are single-flight (``intake.loop.submit`` + ``service.round_guard``); the
outbox claims rows with a lease (``FOR UPDATE SKIP LOCKED``); pruning is an idempotent ``DELETE``. The
watchdog acts on a snapshot of the slot builds, so within this process it is serialised
(``_WATCHDOG_LOCK``, wrapped around the dispatcher loop's own watchdog too) — two overlapping snapshots
could otherwise re-queue a build that the other pass had just re-queued and re-dispatched.
"""

from __future__ import annotations

import asyncio
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import asdict, dataclass
from typing import Any

from fastapi import APIRouter, FastAPI, Request
from starlette.concurrency import run_in_threadpool

from code0.auth.google_idtoken import verify_internal_caller
from code0.config import get_settings
from code0.logging import get_logger

log = get_logger("code0.tick")

# The per-request nudge runs at most once per this many seconds per process (5E).
NUDGE_MIN_INTERVAL_S = 5.0
NUDGE_BUDGET_S = 5.0
TICK_BUDGET_S = 240.0             # POST /internal/tick (Cloud Scheduler's attempt deadline is 300 s)
HOURLY_S = 3600.0                 # idle-intake cancel + pruning: at most once per hour per process
OUTBOX_LIMIT = 50
OUTBOX_BUDGET_S = 10.0
PUBLISH_BUDGET_S = 30.0
WATCH_BUDGET_S = 20.0
PUBLISH_LOOP_S = 10.0             # the local in-process loops (R3-G)
WATCH_LOOP_S = 30.0
ASKS_LOOP_S = 30.0                # R4-D: the local loop that fails overdue code questions
NUDGE_STOP_WAIT_S = 15.0

router = APIRouter(tags=["internal"])


@dataclass(frozen=True)
class TickResult:
    dispatched: int
    expired_cards: int
    intake_started: int
    sent: int
    cancelled_idle: int
    pruned: int
    ms: int


# ---- process state ----------------------------------------------------------------------------------

_tick_lock = threading.Lock()          # single-flight per process (step 1)
_hourly_lock = threading.Lock()
_last_hourly: float | None = None      # monotonic time of the last hourly part (None = never)
_WATCHDOG_LOCK = threading.Lock()      # one watchdog snapshot at a time in this process
_dispatcher_lock = threading.Lock()
_app_dispatcher: Any = None            # the app's Dispatcher (set by ``start``)
_own_dispatcher: tuple[Any, Any] | None = None   # (settings, Dispatcher) when no app dispatcher is set

_nudge_lock = threading.Lock()
_nudge_armed = False
_last_nudge: float | None = None
_nudge_executor: ThreadPoolExecutor | None = None
_nudge_future: Future | None = None


def _guard_watchdog(dispatcher: Any) -> Any:
    """Serialise ``dispatcher.watchdog`` with every other watchdog pass of this process (the dispatcher
    loop's ``tick()`` calls ``self.watchdog()``, so wrapping the instance covers it too)."""
    if getattr(dispatcher, "_tick_watchdog_guarded", False):
        return dispatcher
    inner = dispatcher.watchdog

    def watchdog() -> None:
        with _WATCHDOG_LOCK:
            return inner()

    dispatcher.watchdog = watchdog
    dispatcher._tick_watchdog_guarded = True
    return dispatcher


def get_dispatcher() -> Any:
    """The app's dispatcher when the lifespan ran (shares its cancel-grace state), else one of our own
    for the current settings (an app without lifespan, e.g. tests with the loops not running)."""
    global _own_dispatcher
    with _dispatcher_lock:
        if _app_dispatcher is not None:
            return _app_dispatcher
        settings = get_settings()
        if _own_dispatcher is None or _own_dispatcher[0] is not settings:
            from . import queue
            from .runner import get_runner

            _own_dispatcher = (settings, _guard_watchdog(queue.Dispatcher(get_runner())))
        return _own_dispatcher[1]


def reset_state() -> None:
    """Forget the per-process tick state (tests)."""
    global _own_dispatcher, _last_hourly, _last_nudge
    with _dispatcher_lock:
        _own_dispatcher = None
    with _hourly_lock:
        _last_hourly = None
    with _nudge_lock:
        _last_nudge = None


# ---- the tick ---------------------------------------------------------------------------------------


def _step(name: str, fn, default: Any = 0) -> Any:
    try:
        return fn()
    except Exception:  # noqa: BLE001 — one failing step never stops the others
        log.error("tick_step_failed", extra={"step": name}, exc_info=True)
        return default


def _hourly_due() -> bool:
    global _last_hourly
    with _hourly_lock:
        now = time.monotonic()
        if _last_hourly is not None and now - _last_hourly < HOURLY_S:
            return False
        _last_hourly = now
        return True


def _submit_actionable() -> int:
    from code0.intake import loop as intake_loop
    from code0.intake import service as intake_service

    started = 0
    for build_id in intake_service.builds_needing_round():
        if intake_service.in_flight(build_id):
            continue
        if intake_loop.submit(build_id) is not None:
            started += 1
    return started


def _prune() -> int:
    from code0.auth.sessions import prune_expired
    from code0.github.delegations import prune_all
    from code0.notify.outbox import prune

    from code0.asks import service as asks

    return (_step("prune_sessions", prune_expired) + _step("prune_notifications", prune)
            + _step("prune_delegations", prune_all) + _step("prune_asks", asks.prune))


def _repo_sweep(which: str, budget_s: float, deadline: float) -> int:
    """``repo.publish.sweep`` / ``repo.watch.sweep`` within the tick's own remaining budget (R4-D: ``asks`` —
    ``asks.sweep()``, which needs no budget)."""
    if which == "asks":
        from code0.asks import service as asks

        return asks.sweep()
    from code0.repo import publish, watch

    left = min(budget_s, deadline - time.monotonic())
    if left <= 0:
        return 0
    return (publish if which == "publish" else watch).sweep(budget_s=left)


def _wait_intake(deadline: float) -> None:
    from code0.intake import loop as intake_loop

    _step("wait_intake", lambda: intake_loop.wait_in_flight(deadline - time.monotonic()), True)


def run_tick(*, budget_s: float, wait_intake: bool, hourly: bool = True) -> TickResult:
    """One pass of the background work (sync; callers run it off the event loop). ``hourly=False`` (the
    nudge) leaves out the hourly idle-intake cancel and pruning. A pass that found another one running
    returns zeros (see ``run_tick_ex`` for the ``skipped`` flag)."""
    return run_tick_ex(budget_s=budget_s, wait_intake=wait_intake, hourly=hourly)[0]


def run_tick_ex(*, budget_s: float, wait_intake: bool, hourly: bool = True) -> tuple[TickResult, bool]:
    """``run_tick`` plus whether steps 1–7 were skipped (another tick of this process was in them)."""
    started = time.monotonic()
    deadline = started + budget_s
    if not _tick_lock.acquire(blocking=False):
        if wait_intake:
            _wait_intake(deadline)
        result = TickResult(0, 0, 0, 0, 0, 0, int((time.monotonic() - started) * 1000))
        log.info("tick", extra={**asdict(result), "skipped": True, "nudge": not hourly})
        return result, True
    try:
        from code0.intake import service as intake_service
        from code0.notify import outbox

        dispatched = 0
        dispatcher = _step("dispatcher", get_dispatcher, None)
        if dispatcher is not None:
            _step("reset_expired_limits", dispatcher.reset_expired_limits, None)
            _step("watchdog", dispatcher.watchdog, None)
            dispatched = len(_step("dispatch", dispatcher.dispatch, []))
        expired = len(_step("expire_overdue", intake_service.expire_overdue, []))
        intake_started = _step("intake_rounds", _submit_actionable)
        left = deadline - time.monotonic()
        sent = _step("outbox", lambda: outbox.sweep(limit=OUTBOX_LIMIT,
                                                    budget_s=max(0.0, min(OUTBOX_BUDGET_S, left))))
        # R3-G: retry stuck publishes (≤ 30 s), then watch CI / previews of opened pull requests (≤ 20 s)
        _step("publish", lambda: _repo_sweep("publish", PUBLISH_BUDGET_S, deadline))
        _step("watch", lambda: _repo_sweep("watch", WATCH_BUDGET_S, deadline))
        _step("asks", lambda: _repo_sweep("asks", 0.0, deadline))      # R4-D: fail overdue code questions
        cancelled = pruned = 0
        if hourly and _hourly_due():
            cancelled = len(_step("cancel_idle", intake_service.cancel_idle, []))
            pruned = _prune()
    finally:
        _tick_lock.release()
    if wait_intake:
        _wait_intake(deadline)
    result = TickResult(dispatched=dispatched, expired_cards=expired, intake_started=intake_started,
                        sent=sent, cancelled_idle=cancelled, pruned=pruned,
                        ms=int((time.monotonic() - started) * 1000))
    log.info("tick", extra={**asdict(result), "skipped": False, "nudge": not hourly})
    return result, False


@router.post("/internal/tick", include_in_schema=False)
async def internal_tick(request: Request):
    # sync, may fetch Google's certs (5 s timeout): never on the event loop
    await run_in_threadpool(verify_internal_caller, request.headers.get("authorization"), "scheduler",
                            get_settings())
    result, skipped = await run_in_threadpool(
        lambda: run_tick_ex(budget_s=TICK_BUDGET_S, wait_intake=True))
    return {**asdict(result), "skipped": skipped}


# ---- the per-request nudge ----------------------------------------------------------------------------


def _nudge_run() -> None:
    try:
        run_tick(budget_s=NUDGE_BUDGET_S, wait_intake=False, hourly=False)
    except Exception:  # noqa: BLE001 — a background nudge never raises anywhere
        log.error("tick_nudge_failed", exc_info=True)


def nudge() -> None:
    """≤ 1 per ``NUDGE_MIN_INTERVAL_S`` per process, single-flight, never blocks the caller: submits the
    light tick to a one-thread executor and returns. A no-op until ``start`` armed it."""
    global _last_nudge, _nudge_executor, _nudge_future
    if not _nudge_armed:
        return
    now = time.monotonic()
    with _nudge_lock:
        if not _nudge_armed:
            return
        if _last_nudge is not None and now - _last_nudge < NUDGE_MIN_INTERVAL_S:
            return
        if _nudge_future is not None and not _nudge_future.done():
            return
        _last_nudge = now
        if _nudge_executor is None:
            _nudge_executor = ThreadPoolExecutor(1, thread_name_prefix="code0-nudge")
        _nudge_future = _nudge_executor.submit(_nudge_run)


def dispatch_soon() -> None:
    """R1-S: the nudge without its ``NUDGE_MIN_INTERVAL_S`` spacing (a round just queued a build).
    Still single-flight, never blocks the caller, a no-op until armed (and so never runs in a process
    whose lifespan didn't arm it)."""
    global _last_nudge, _nudge_executor, _nudge_future
    if not _nudge_armed:
        return
    with _nudge_lock:
        if not _nudge_armed:
            return
        if _nudge_future is not None and not _nudge_future.done():
            return
        _last_nudge = time.monotonic()
        if _nudge_executor is None:
            _nudge_executor = ThreadPoolExecutor(1, thread_name_prefix="code0-nudge")
        _nudge_future = _nudge_executor.submit(_nudge_run)


class NudgeMiddleware:
    """Pure ASGI; on ``/api/*`` requests calls ``nudge()`` (which only submits work) and passes on."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and scope.get("path", "").startswith("/api/"):
            try:
                nudge()
            except Exception:  # noqa: BLE001 — the nudge never fails a request
                log.error("tick_nudge_failed", exc_info=True)
        await self.app(scope, receive, send)


# ---- lifespan -------------------------------------------------------------------------------------------


def arm_nudge() -> None:
    global _nudge_armed
    with _nudge_lock:
        _nudge_armed = True


def disarm_nudge(wait_s: float = NUDGE_STOP_WAIT_S) -> None:
    """Stop nudging; wait (≤ ``wait_s``) for a running nudge, then drop the executor."""
    global _nudge_armed, _nudge_executor, _nudge_future
    with _nudge_lock:
        _nudge_armed = False
        executor, future = _nudge_executor, _nudge_future
        _nudge_executor = _nudge_future = None
    if future is not None:
        try:
            future.result(timeout=wait_s)
        except Exception:  # noqa: BLE001 — timed out or failed: bounded by its budget, logged
            pass
    if executor is not None:
        executor.shutdown(wait=False, cancel_futures=True)


_LOOPS_KEY = "repo_local_loops"


async def _local_loop(which: str, interval_s: float, budget_s: float, stopping: asyncio.Event) -> None:
    """Locally (``CODE0_ENV=local``) the publish retries and the CI watcher run on their own: every 10 s / 30 s."""
    while not stopping.is_set():
        try:
            await asyncio.to_thread(_repo_sweep, which, budget_s, time.monotonic() + budget_s)
        except Exception:  # noqa: BLE001 — a loop never dies of one bad pass
            log.error("repo_loop_failed", extra={"loop": which}, exc_info=True)
        try:
            await asyncio.wait_for(stopping.wait(), interval_s)
        except TimeoutError:
            pass


def _start_local_loops(app: FastAPI) -> None:
    if not get_settings().in_process_loops or getattr(app.state, _LOOPS_KEY, None) is not None:
        return
    try:
        asyncio.get_running_loop()
    except RuntimeError:          # started outside an event loop (a test calling ``start`` directly): no loops
        return
    stopping = asyncio.Event()
    tasks = [asyncio.create_task(_local_loop("publish", PUBLISH_LOOP_S, PUBLISH_BUDGET_S, stopping),
                                 name="code0-publish-loop"),
             asyncio.create_task(_local_loop("watch", WATCH_LOOP_S, WATCH_BUDGET_S, stopping),
                                 name="code0-watch-loop"),
             asyncio.create_task(_local_loop("asks", ASKS_LOOP_S, 0.0, stopping), name="code0-asks-loop")]
    setattr(app.state, _LOOPS_KEY, (tasks, stopping))


async def _stop_local_loops(app: FastAPI) -> None:
    current = getattr(app.state, _LOOPS_KEY, None)
    if current is None:
        return
    tasks, stopping = current
    stopping.set()
    for task in tasks:
        try:
            await asyncio.wait_for(asyncio.shield(task), NUDGE_STOP_WAIT_S)
        except (TimeoutError, asyncio.CancelledError, Exception):  # noqa: BLE001
            task.cancel()
    setattr(app.state, _LOOPS_KEY, None)


def start(app: FastAPI) -> None:
    """Lifespan: the tick uses the app's dispatcher (its watchdog serialised with ours); arm the nudge; locally
    start the publish / watch loops."""
    global _app_dispatcher
    dispatcher = getattr(app.state, "dispatcher", None)
    if dispatcher is not None:
        with _dispatcher_lock:
            _app_dispatcher = _guard_watchdog(dispatcher)
    arm_nudge()
    _start_local_loops(app)


async def stop(app: FastAPI) -> None:
    global _app_dispatcher
    await _stop_local_loops(app)
    await asyncio.to_thread(disarm_nudge)
    with _dispatcher_lock:
        if _app_dispatcher is not None and _app_dispatcher is getattr(app.state, "dispatcher", None):
            _app_dispatcher = None
