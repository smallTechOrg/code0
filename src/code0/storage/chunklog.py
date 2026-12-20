"""The raw stream log on immutable objects, shared by ``GcsBucket`` and the worker's ``ServiceBucket``
(spec/architecture.md → "Storage on GCS"; "Worker isolation (B3)": ServiceBucket "keeps the GcsBucket
chunked-log design").

Lines buffer in memory per build and flush as numbered, create-only chunk objects
``builds/<id>/stream/<n>.jsonl`` when the buffer reaches ``chunk_bytes``, when its oldest line is
``flush_s`` old, and on ``flush_log()``. ``append_log`` never uploads: it only buffers, and when a chunk
is due it wakes the background flusher thread (which also polls for age-due buffers), so an appender
— e.g. the worker's stdout reader — never waits on the network (spec/agent.md §4.9 "Non-blocking I/O").
With ``background_flush=False`` there is no flusher thread and lines stay buffered until ``flush_log()``
/ ``close()``. ``flush_log()`` is synchronous. A new process discovers the next free chunk number once
and continues after it; a create-only write that finds the number taken (another writer, or a retried
create that already landed) moves on instead of overwriting. Uploads never run under the buffer lock.
After a failed flush the buffer backs off (1 s, 2 s, … ≤ 60 s) — appends keep buffering, the flusher
retries once the backoff is over; ``flush_log()`` still tries at once. The buffer is bounded
(``max_buffer_bytes``): beyond it the oldest lines are dropped, counted and logged.

Subclasses provide three hooks: ``_discover_next_chunk(build_id)``, ``_create_chunk(build_id, n,
payload)`` (raises ``ChunkExists`` when ``n`` is taken) and ``_chunk_bytes(build_id, n)`` (the stored
chunk, or None), plus ``_chunk_numbers(build_id)`` for ``read_log``.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, field

from code0.storage.base import ChunkExists, StorageError, stream_prefix

log = logging.getLogger("code0.storage")

CHUNK_BYTES = 256 * 1024
MAX_BUFFER_BYTES = 8 * 1024 * 1024
BACKOFF_BASE_S = 1.0
BACKOFF_MAX_S = 60.0
FLUSH_S = 5.0
CHUNK_ALLOC_TRIES = 5


@dataclass
class _LogBuf:
    next_n: int | None = None          # None → not yet discovered (done under the upload lock)
    lines: list[bytes] = field(default_factory=list)
    size: int = 0
    first_at: float = 0.0
    failures: int = 0                  # consecutive failed flushes
    next_try: float = 0.0              # monotonic time before which appends don't retry the upload
    dropped: int = 0                   # lines dropped because the buffer exceeded max_buffer_bytes
    upload: threading.Lock = field(default_factory=threading.Lock)   # one upload per build at a time


class ChunkedLog:
    """Mixin: ``append_log`` / ``flush_log`` / ``read_log`` / ``close`` over create-only chunks."""

    def _init_chunked_log(self, *, chunk_bytes: int = CHUNK_BYTES, flush_s: float = FLUSH_S,
                          background_flush: bool = True, max_buffer_bytes: int = MAX_BUFFER_BYTES,
                          backoff_base_s: float = BACKOFF_BASE_S,
                          backoff_max_s: float = BACKOFF_MAX_S) -> None:
        self.chunk_bytes = chunk_bytes
        self.flush_s = flush_s
        self.max_buffer_bytes = max_buffer_bytes
        self.backoff_base_s = backoff_base_s
        self.backoff_max_s = backoff_max_s
        self._bufs: dict[str, _LogBuf] = {}
        self._lock = threading.RLock()        # guards _bufs' contents only — never held during an upload
        self._background = background_flush
        self._flusher: threading.Thread | None = None
        self._stop = threading.Event()
        self._wake = threading.Event()        # set by an appender when a chunk is due

    # ---- hooks ------------------------------------------------------------------------------------
    def _discover_next_chunk(self, build_id: str) -> int:  # pragma: no cover - abstract
        raise NotImplementedError

    def _create_chunk(self, build_id: str, n: int, payload: bytes) -> None:  # pragma: no cover
        raise NotImplementedError

    def _chunk_bytes(self, build_id: str, n: int) -> bytes | None:  # pragma: no cover
        raise NotImplementedError

    def _chunk_numbers(self, build_id: str) -> list[int]:  # pragma: no cover
        raise NotImplementedError

    def _validate_log_build(self, build_id: str) -> None:
        stream_prefix(build_id)

    # ---- protocol -----------------------------------------------------------------------------------
    def append_log(self, build_id: str, line: str) -> None:
        self._validate_log_build(build_id)  # validate before buffering
        data = (line if line.endswith("\n") else line + "\n").encode("utf-8")
        with self._lock:
            buf = self._bufs.setdefault(build_id, _LogBuf())
            now = time.monotonic()
            if not buf.lines:
                buf.first_at = now
            buf.lines.append(data)
            buf.size += len(data)
            self._trim(build_id, buf)
            if self._background:
                if self._due(buf, now):
                    self._wake.set()           # the flusher uploads; this thread never does
                self._ensure_flusher()

    def flush_log(self, build_id: str | None = None) -> None:
        """Upload buffered lines now (one build, or all). Raises ``StorageError``; lines stay buffered."""
        with self._lock:
            ids = [build_id] if build_id is not None else list(self._bufs)
            bufs = [(bid, self._bufs.get(bid)) for bid in ids]
        for bid, buf in bufs:
            if buf is not None:
                self._flush_one(bid, buf, wait=True)

    def read_log(self, build_id: str) -> bytes:
        self.flush_log(build_id)
        return b"".join(self._chunk_bytes(build_id, n) or b"" for n in self._chunk_numbers(build_id))

    def close(self) -> None:
        """Flush every buffer and stop the background flusher."""
        self._stop.set()
        self._wake.set()
        t = self._flusher
        if t is not None and t is not threading.current_thread():
            t.join(timeout=5)
        self._flusher = None
        self.flush_log()

    # ---- internals ----------------------------------------------------------------------------------
    def _trim(self, build_id: str, buf: _LogBuf) -> None:
        """Drop the oldest lines beyond ``max_buffer_bytes`` (caller holds ``_lock``)."""
        dropped = 0
        while buf.size > self.max_buffer_bytes and len(buf.lines) > 1:
            buf.size -= len(buf.lines.pop(0))
            dropped += 1
        if dropped:
            before = buf.dropped
            buf.dropped += dropped
            if before == 0 or buf.dropped // 1000 > before // 1000:
                log.warning("stream_log_lines_dropped", extra={"build_id": build_id,
                                                               "dropped": buf.dropped})

    def _flush_one(self, build_id: str, buf: _LogBuf, *, wait: bool = True) -> None:
        """Upload the buffered lines as the next chunk — outside ``_lock``. ``wait=False`` (appenders,
        the background flusher) skips when another thread is uploading this build's log right now."""
        if not buf.upload.acquire(blocking=wait):
            return
        try:
            with self._lock:
                if not buf.lines:
                    return
                lines, size, first_at = buf.lines, buf.size, buf.first_at
                buf.lines, buf.size = [], 0
            try:
                self._upload_chunk(build_id, buf, b"".join(lines))
            except StorageError:
                with self._lock:  # put the batch back in front of anything appended meanwhile
                    buf.lines = lines + buf.lines
                    buf.size += size
                    buf.first_at = first_at
                    buf.failures += 1
                    delay = min(self.backoff_max_s, self.backoff_base_s * 2 ** (buf.failures - 1))
                    buf.next_try = time.monotonic() + delay
                    self._trim(build_id, buf)
                raise
            with self._lock:
                buf.failures = 0
                buf.next_try = 0.0
                if buf.lines:
                    buf.first_at = time.monotonic()
        finally:
            buf.upload.release()

    def _upload_chunk(self, build_id: str, buf: _LogBuf, payload: bytes) -> None:
        """Create-only upload of ``payload`` as the next free chunk number (caller holds buf.upload)."""
        if buf.next_n is None:
            buf.next_n = self._discover_next_chunk(build_id)
        for _ in range(CHUNK_ALLOC_TRIES):
            n = buf.next_n
            try:
                self._create_chunk(build_id, n, payload)
            except ChunkExists:
                # Another writer owns this number (or a retried create already landed — in that case
                # re-reading proves it). Never overwrite: move on to the next free number.
                existing = self._chunk_bytes(build_id, n)
                buf.next_n += 1
                if existing == payload:
                    return
                continue
            buf.next_n += 1
            return
        raise StorageError(f"could not allocate a stream chunk for {build_id!r}")

    def _due(self, buf: _LogBuf, now: float) -> bool:
        """Is ``buf`` ready for an upload (size or age reached, not backing off)? Caller holds ``_lock``."""
        return bool(buf.lines) and (buf.size >= self.chunk_bytes or now - buf.first_at >= self.flush_s) \
            and now >= buf.next_try

    def _ensure_flusher(self) -> None:
        """Start the flusher thread unless it runs (caller holds ``_lock``)."""
        if self._flusher is not None and self._flusher.is_alive():
            return
        self._stop.clear()
        self._flusher = threading.Thread(target=self._flush_loop, name="stream-log-flusher",
                                         daemon=True)
        self._flusher.start()

    def _flush_loop(self) -> None:
        interval = max(self.flush_s / 2, 0.05)
        while True:
            self._wake.wait(interval)          # an appender's wake-up, or the age poll
            self._wake.clear()
            if self._stop.is_set():
                return
            with self._lock:
                now = time.monotonic()
                due = [(bid, buf) for bid, buf in self._bufs.items() if self._due(buf, now)]
            for bid, buf in due:
                try:
                    self._flush_one(bid, buf, wait=False)
                except StorageError:
                    log.warning("stream_log_flush_failed", extra={"build_id": bid}, exc_info=True)
            with self._lock:
                if not any(b.lines for b in self._bufs.values()):
                    if self._flusher is threading.current_thread():   # a newer flusher may own the slot
                        self._flusher = None
                    return
