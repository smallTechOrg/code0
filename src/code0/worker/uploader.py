"""The worker's background uploader (spec/agent.md §4.9 "Non-blocking I/O", Phase 5 slice 5G — H5).

The CLI's stdout reader (``BuildWorker._on_line``) never waits on the network. A checkpoint (``git
bundle create``, the bundle / session / ``state.json`` uploads, ``POST …/checkpoint``) is handed to
``LatestWinsUploader`` as a job and runs on its one daemon thread:

- ``submit(kind, job)`` returns at once. There is one slot per job ``kind`` (the worker uses
  ``"checkpoint"``): a job of that kind that has not started yet is **replaced** — a newer checkpoint
  makes an older pending one pointless. A job that is already running is never interrupted, so three
  submits while the first runs → two runs (the first and the last).
- A job that raises stores its exception (the first one) and the uploader drops any later jobs: the
  checkpoint's 3 tries already happened inside the job, so the failure is final.
  ``raise_if_failed()`` re-raises it on the caller's thread — the worker calls it on the next stream
  line and after each CLI turn, so a ``StorageError`` becomes the existing ``failed storage_error`` on
  the main loop, never inside the stdout callback's network wait.
- ``drain(timeout_s)`` waits until no job is pending or running (True) or the timeout passes (False);
  the worker drains (≤ 600 s) before its final, synchronous snapshot.

DB-free (the worker imports it).
"""

from __future__ import annotations

import threading
import time
from typing import Callable

from code0.logging import get_logger

log = get_logger("code0.worker")

DRAIN_S = 600.0     # the worker waits at most this long for in-flight uploads before its final snapshot

Job = Callable[[], object]


class LatestWinsUploader:
    def __init__(self, name: str = "uploader"):
        self.name = name
        self._cv = threading.Condition()
        self._pending: dict[str, Job] = {}       # kind → the newest job not started yet
        self._running: str | None = None         # kind of the job running right now
        self._error: BaseException | None = None
        self._closed = False
        self._thread: threading.Thread | None = None
        self.runs = 0                            # jobs started (tests, logs)
        self.replaced = 0                        # pending jobs superseded by a newer submit

    # ---- caller side (any thread; never blocks on a job) ---------------------------------------------
    def submit(self, kind: str, job: Job) -> None:
        """Queue ``job`` in ``kind``'s slot, replacing a pending one; returns at once."""
        with self._cv:
            if self._closed or self._error is not None:
                return
            if kind in self._pending:
                self.replaced += 1
            self._pending[kind] = job
            self._ensure_thread()
            self._cv.notify_all()

    def drain(self, timeout_s: float = DRAIN_S) -> bool:
        """Wait until idle (nothing pending or running); False if ``timeout_s`` passed first."""
        deadline = time.monotonic() + max(0.0, timeout_s)
        with self._cv:
            while self._pending or self._running is not None:
                left = deadline - time.monotonic()
                if left <= 0:
                    log.warning("uploader_drain_timeout", extra={"uploader": self.name,
                                                                 "pending": len(self._pending),
                                                                 "running": self._running})
                    return False
                self._cv.wait(left)
            return True

    @property
    def failed(self) -> bool:
        return self._error is not None

    @property
    def busy(self) -> bool:
        with self._cv:
            return bool(self._pending) or self._running is not None

    def raise_if_failed(self) -> None:
        """Re-raise the first job failure on the calling thread (once stored, it stays)."""
        if self._error is not None:
            raise self._error

    def close(self, timeout_s: float = 5.0) -> None:
        """Drop pending jobs and stop the thread (a running job finishes on its own; daemon thread)."""
        with self._cv:
            self._closed = True
            self._pending.clear()
            self._cv.notify_all()
            t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(timeout=timeout_s)

    # ---- the thread ----------------------------------------------------------------------------------
    def _ensure_thread(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._loop, name=f"code0-{self.name}", daemon=True)
            self._thread.start()

    def _loop(self) -> None:
        while True:
            with self._cv:
                while not self._pending and not self._closed:
                    self._cv.wait()
                if self._closed:
                    self._cv.notify_all()
                    return
                kind = next(iter(self._pending))
                job = self._pending.pop(kind)
                self._running = kind
                self.runs += 1
            error: BaseException | None = None
            try:
                job()
            except BaseException as e:  # noqa: BLE001 — surfaced on the main thread, never here
                error = e
                log.warning("upload_job_failed", extra={"uploader": self.name, "kind": kind,
                                                        "error": e.__class__.__name__})
            with self._cv:
                self._running = None
                if error is not None and self._error is None:
                    self._error = error
                    self._pending.clear()            # the failure is final: no later job runs
                self._cv.notify_all()


__all__ = ["DRAIN_S", "LatestWinsUploader"]
