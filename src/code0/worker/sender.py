"""The worker's background event sender (spec/agent.md §4.9 "Non-blocking I/O", Phase 5 slice 5G — H5).

The CLI's stdout reader never waits on the network. ``EventSender`` owns, on one daemon thread:

- the **pending-events buffer** — the worker's highlights as ``{idem, kind, title, detail}`` dicts in
  order, plus the latest ``stage``; bounded at ``PENDING_EVENTS_MAX`` (1000): the oldest ``progress`` /
  ``note`` are dropped first, then the oldest of any kind;
- two **latest-wins slots** for ``POST …/session`` and ``POST …/claude-status`` (a newer value replaces
  one that has not been sent yet).

``enqueue`` / ``set_session`` / ``claude_status`` only take a lock, append and signal. The thread sends
the session id, then the Claude status, then the events (always from the front of the buffer, same
``idem`` keys, so a re-sent batch never appends twice and the order is kept). Each send uses a short
per-call budget (``SEND_BUDGET_S`` = 10 s; connection errors / 5xx / 429 retried inside it by
``WorkerApi``); on failure everything stays buffered and the thread backs off (1 s, 2 s, … ≤ 30 s). A
401/409 (``ApiGone``: the build ended server-side) calls ``on_gone`` — the worker's "ended" flag, as
before — and the sender stops sending. Any other refusal (a 4xx bug) drops the offending item, logged.

``flush(budget_s)`` sends everything now on the caller's thread (sends never overlap: one send lock) and
returns True when nothing is left. The worker calls ``flush(budget_s=300)`` before every transition
(terminal, ``paused``, ``parked``) — the old 5-min budget, off the reader.

DB-free (the worker imports it).
"""

from __future__ import annotations

import threading
import time
from typing import Any, Callable

from code0.logging import get_logger
from code0.worker.api import ApiError, ApiGone, ApiUnavailable

log = get_logger("code0.worker")

PENDING_EVENTS_MAX = 1000
DROPPABLE = ("progress", "note")
SEND_BUDGET_S = 10.0
FLUSH_BUDGET_S = 300.0
BACKOFF_FIRST_S = 1.0
BACKOFF_MAX_S = 30.0


def bound_pending(pending: list[dict[str, Any]], limit: int = PENDING_EVENTS_MAX) -> int:
    """Trim ``pending`` in place to ``limit`` items: the oldest ``progress`` / ``note`` first, then the
    oldest of any kind. Returns how many were dropped."""
    dropped = 0
    while len(pending) > limit:
        idx = next((i for i, e in enumerate(pending) if e.get("kind") in DROPPABLE), 0)
        del pending[idx]
        dropped += 1
    return dropped


class EventSender:
    def __init__(self, api: Any, build_id: str, *, on_gone: Callable[[], None] | None = None,
                 send_budget_s: float = SEND_BUDGET_S, backoff_first_s: float = BACKOFF_FIRST_S,
                 backoff_max_s: float = BACKOFF_MAX_S, max_pending: int = PENDING_EVENTS_MAX):
        self.api = api
        self.build_id = build_id
        self.on_gone = on_gone
        self.send_budget_s = send_budget_s
        self.backoff_first_s = backoff_first_s
        self.backoff_max_s = backoff_max_s
        self.max_pending = max_pending
        self._cv = threading.Condition()          # guards the buffer, the slots and the flags
        self._send_lock = threading.Lock()        # one send at a time (thread or flush)
        self._pending: list[dict[str, Any]] = []
        self._stage: str | None = None
        self._session: str | None = None
        self._status: dict[str, Any] | None = None
        self._gone = False
        self._closed = False
        self._next_try = 0.0                      # monotonic: the thread's backoff
        self._delay = 0.0
        self._thread: threading.Thread | None = None
        self.last_seq: int | None = None          # the service's last_seq from the latest delivered batch
        self.dropped = 0

    # ---- producer side: lock, append, signal — never the network ---------------------------------------
    def enqueue(self, events: list[dict[str, Any]], stage: str | None = None) -> None:
        with self._cv:
            self._pending.extend(events)
            if stage:
                self._stage = stage
            dropped = bound_pending(self._pending, self.max_pending)
            self._wake()
        if dropped:
            self.dropped += dropped
            log.warning("worker_events_dropped", extra={"build_id": self.build_id, "dropped": dropped})

    def set_session(self, session_id: str) -> None:
        with self._cv:
            self._session = session_id
            self._wake()

    def claude_status(self, payload: dict[str, Any]) -> None:
        with self._cv:
            self._status = dict(payload)
            self._wake()

    # ---- state -------------------------------------------------------------------------------------
    @property
    def gone(self) -> bool:
        return self._gone

    @property
    def pending(self) -> list[dict[str, Any]]:
        with self._cv:
            return list(self._pending)

    def has_work(self) -> bool:
        with self._cv:
            return self._has_work()

    def _has_work(self) -> bool:
        return bool(self._pending) or self._stage is not None or self._session is not None \
            or self._status is not None

    # ---- sending -----------------------------------------------------------------------------------
    def flush(self, budget_s: float = FLUSH_BUDGET_S) -> bool:
        """Send everything now on this thread within ``budget_s``; True when nothing is left. An outage
        past the budget keeps the items buffered (False); a 401/409 calls ``on_gone`` (False)."""
        deadline = time.monotonic() + max(0.0, budget_s)
        delay = self.backoff_first_s
        first = True
        while True:
            with self._cv:
                if not self._has_work():
                    return True
                if self._gone:
                    return False
            left = deadline - time.monotonic()
            if left <= 0 and not first:
                log.warning("worker_events_buffered", extra={"build_id": self.build_id,
                                                             "pending": len(self._pending)})
                return False
            first = False
            if not self._send_round(max(0.0, left)) and not self._gone:
                left = deadline - time.monotonic()
                if left > 0:
                    time.sleep(min(delay, left))      # the API gave up before the budget: back off
                    delay = min(self.backoff_max_s, delay * 2)

    def close(self, timeout_s: float = 5.0) -> None:
        """Stop the thread (buffered items stay; call ``flush`` first to deliver them)."""
        with self._cv:
            self._closed = True
            self._cv.notify_all()
            t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(timeout=timeout_s)

    def _wake(self) -> None:
        """Caller holds ``_cv``: make sure the thread runs and look at the buffer."""
        if self._closed:
            return
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._loop, name=f"code0-sender-{self.build_id}",
                                            daemon=True)
            self._thread.start()
        self._cv.notify_all()

    def _loop(self) -> None:
        while True:
            with self._cv:
                while True:
                    if self._closed:
                        return
                    if self._has_work() and not self._gone:
                        left = self._next_try - time.monotonic()
                        if left <= 0:
                            break
                        self._cv.wait(left)
                    else:
                        self._cv.wait()
            if self._send_round(self.send_budget_s):
                self._delay = 0.0
                self._next_try = 0.0
            else:
                self._delay = min(self.backoff_max_s, max(self.backoff_first_s, self._delay * 2))
                self._next_try = time.monotonic() + self._delay

    def _send_round(self, budget_s: float) -> bool:
        """One pass: session id, Claude status, then the events. True if all of it was delivered."""
        with self._send_lock:
            try:
                self._send_session(budget_s)
                self._send_status(budget_s)
                self._send_events(budget_s)
            except ApiGone:
                with self._cv:
                    self._gone = True
                log.warning("worker_build_ended", extra={"build_id": self.build_id})
                if self.on_gone is not None:
                    self.on_gone()
                return False
            except ApiUnavailable:
                return False
            except Exception:  # noqa: BLE001 — e.g. a malformed answer: keep the items, back off
                log.warning("worker_send_failed", extra={"build_id": self.build_id}, exc_info=True)
                return False
        return True

    def _send_session(self, budget_s: float) -> None:
        with self._cv:
            sid = self._session
        if sid is None:
            return
        try:
            self.api.set_session(sid, budget_s=budget_s)
        except (ApiGone, ApiUnavailable):
            raise
        except ApiError:
            log.error("worker_session_refused", extra={"build_id": self.build_id})
        with self._cv:
            if self._session == sid:       # a newer id set meanwhile is sent next round
                self._session = None

    def _send_status(self, budget_s: float) -> None:
        with self._cv:
            payload = self._status
        if payload is None:
            return
        try:
            self.api.claude_status(payload, budget_s=budget_s)
        except (ApiGone, ApiUnavailable):
            raise
        except ApiError:
            log.error("worker_claude_status_refused", extra={"build_id": self.build_id})
        with self._cv:
            if self._status is payload:
                self._status = None

    def _send_events(self, budget_s: float) -> None:
        with self._cv:
            if not self._pending and self._stage is None:
                return
            batch, stage = list(self._pending), self._stage
        try:
            last = self.api.post_events(batch, stage, budget_s=budget_s)
        except (ApiGone, ApiUnavailable):
            raise
        except ApiError:
            log.error("worker_events_refused", extra={"build_id": self.build_id,
                                                      "dropped": len(batch)})
            last = None
        sent = {e["idem"] for e in batch}
        with self._cv:
            # by idem: the bound may have dropped some of the batch from the buffer meanwhile
            self._pending = [e for e in self._pending if e["idem"] not in sent]
            if self._stage == stage:
                self._stage = None
            if last is not None:
                self.last_seq = last


__all__ = ["EventSender", "FLUSH_BUDGET_S", "PENDING_EVENTS_MAX", "SEND_BUDGET_S", "bound_pending"]
