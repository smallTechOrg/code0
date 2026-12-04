"""GcsBucket — Phase-2 storage on Google Cloud Storage (spec/architecture.md → Storage on GCS).

Same ``Storage`` protocol and key layout as ``LocalBucket`` (spec/data.md → Storage layout).

* **Credentials:** Application Default Credentials (``google.cloud.storage.Client()``) — the Cloud Run
  service account in production, ``gcloud auth application-default login`` locally. No key files.
* **Keys:** validated exactly like ``LocalBucket`` (``validate_key``) — no ``..``/absolute/empty parts.
* **Writes:** a GCS object upload is atomic (readers see the old or the new object, never a partial one),
  so ``put_file``/``put_bytes`` upload straight to the key. ``state.json`` and ``repo.bundle`` have a single
  writer (the build's worker) and are overwritten unconditionally; stream chunks are written with
  ``if_generation_match=0`` (create-only) so two processes can never clobber each other's chunk.
* **Raw stream log (append on immutable objects):** lines are buffered in memory per build and flushed
  as numbered chunk objects ``builds/<id>/stream/<n>.jsonl`` (n = 0, 1, 2, …). A flush happens when the
  buffer reaches ``chunk_bytes``, when the oldest buffered line is ``flush_s`` old (checked on every
  append and by a background flusher thread, so a quiet stream still lands), and on ``flush_log()``
  (the worker calls it when the session ends). A new process (e.g. a resumed job) lists the prefix
  once and continues after the highest existing chunk. Uploads never run under the buffer lock (an
  appender never waits on the network; an append that finds an upload in progress just buffers). After
  a failed flush the buffer backs off (``next_try`` 1 s, 2 s, … ≤ 60 s) — appends keep buffering and
  don't retry the upload on every line; an explicit ``flush_log`` still tries at once. The buffer is
  bounded (``max_buffer_bytes``, 8 MiB): beyond it the oldest lines are dropped, counted and logged.
  ``read_log`` concatenates chunks in numeric
  order. We chose chunks over ``compose`` because compose needs a re-write per append and caps at 32
  sources; chunks are one create-only upload per flush and never rewrite data.
* **Retries/timeouts:** every call carries ``retry`` (google-api-core exponential backoff on 429/5xx/
  connection errors, also for the unconditional overwrites — re-uploading identical content is
  idempotent) and a per-request ``timeout``. Anything that still fails surfaces as ``StorageError``
  (an ``OSError``) — the worker's existing handling (3 checkpoint tries → ``storage_error``; log append
  failure logged, build continues) applies unchanged.
"""

from __future__ import annotations

import logging
import os
import re
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, TypeVar

from google.api_core import exceptions as gexc
from google.api_core.retry import Retry
from google.cloud import storage as gcs
from google.cloud.storage.retry import DEFAULT_RETRY

from code0.storage.base import StorageError, stream_key, stream_prefix, validate_key

log = logging.getLogger(__name__)

T = TypeVar("T")

CHUNK_BYTES = 256 * 1024
MAX_BUFFER_BYTES = 8 * 1024 * 1024
BACKOFF_BASE_S = 1.0
BACKOFF_MAX_S = 60.0
FLUSH_S = 5.0
TIMEOUT_S = 60.0
BUNDLE_TIMEOUT_S = 600.0
_CHUNK_RE = re.compile(r"^(\d+)\.jsonl$")


@dataclass
class _LogBuf:
    next_n: int | None = None          # None → not yet discovered from the bucket (upload lock)
    lines: list[bytes] = field(default_factory=list)
    size: int = 0
    first_at: float = 0.0
    failures: int = 0                  # consecutive failed flushes
    next_try: float = 0.0              # monotonic time before which appends don't retry the upload
    dropped: int = 0                   # lines dropped because the buffer exceeded max_buffer_bytes
    upload: threading.Lock = field(default_factory=threading.Lock)   # one upload per build at a time


class GcsBucket:
    def __init__(self, bucket: str, *, client: gcs.Client | None = None, retry: Retry = DEFAULT_RETRY,
                 timeout: float = TIMEOUT_S, chunk_bytes: int = CHUNK_BYTES, flush_s: float = FLUSH_S,
                 background_flush: bool = True, max_buffer_bytes: int = MAX_BUFFER_BYTES,
                 backoff_base_s: float = BACKOFF_BASE_S, backoff_max_s: float = BACKOFF_MAX_S):
        if not bucket:
            raise StorageError("CODE0_GCS_BUCKET is required when CODE0_STORAGE=gcs")
        self.bucket_name = bucket
        self._client = client
        self._bucket: gcs.Bucket | None = None
        self.retry = retry
        self.timeout = timeout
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

    # ---- plumbing -----------------------------------------------------------------------------------
    @property
    def bucket(self) -> gcs.Bucket:
        if self._bucket is None:
            if self._client is None:
                self._client = gcs.Client()  # ADC
            self._bucket = self._client.bucket(self.bucket_name)
        return self._bucket

    def _blob(self, key: str) -> gcs.Blob:
        validate_key(key)
        return self.bucket.blob(key)

    def _call(self, what: str, key: str, fn: Callable[[], T]) -> T:
        try:
            return fn()
        except StorageError:
            raise
        except (gexc.GoogleAPIError, OSError, ValueError) as e:
            raise StorageError(f"gcs {what} {key!r} failed: {e}") from e
        except Exception as e:  # requests/google-auth transport errors after retries are exhausted
            raise StorageError(f"gcs {what} {key!r} failed: {type(e).__name__}: {e}") from e

    # ---- objects --------------------------------------------------------------------------------------
    def put_file(self, key: str, src: Path) -> None:
        blob = self._blob(key)
        timeout = max(self.timeout, BUNDLE_TIMEOUT_S)
        self._call("upload", key, lambda: blob.upload_from_filename(
            str(src), retry=self.retry, timeout=timeout))

    def put_bytes(self, key: str, data: bytes, *, if_generation_match: int | None = None) -> None:
        blob = self._blob(key)
        self._call("upload", key, lambda: blob.upload_from_string(
            data, retry=self.retry, timeout=self.timeout, if_generation_match=if_generation_match))

    def get_file(self, key: str, dest: Path) -> bool:
        blob = self._blob(key)
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=dest.parent, prefix=".tmp-")
        os.close(fd)
        try:
            with open(tmp, "wb") as f:
                self._call("download", key, lambda: blob.download_to_file(
                    f, retry=self.retry, timeout=max(self.timeout, BUNDLE_TIMEOUT_S)))
            os.replace(tmp, dest)
            return True
        except StorageError as e:
            if isinstance(e.__cause__, gexc.NotFound):
                return False
            raise
        finally:
            Path(tmp).unlink(missing_ok=True)

    def get_bytes(self, key: str) -> bytes | None:
        blob = self._blob(key)
        try:
            return self._call("download", key, lambda: blob.download_as_bytes(
                retry=self.retry, timeout=self.timeout))
        except StorageError as e:
            if isinstance(e.__cause__, gexc.NotFound):
                return None
            raise

    def exists(self, key: str) -> bool:
        blob = self._blob(key)
        return self._call("exists", key, lambda: blob.exists(retry=self.retry, timeout=self.timeout))

    def list_keys(self, prefix: str) -> list[str]:
        if prefix:
            validate_key(prefix.rstrip("/"))
        return self._call("list", prefix, lambda: sorted(
            b.name for b in self.bucket.list_blobs(prefix=prefix, retry=self.retry, timeout=self.timeout)))

    def delete(self, key: str) -> bool:
        blob = self._blob(key)
        try:
            self._call("delete", key, lambda: blob.delete(retry=self.retry, timeout=self.timeout))
            return True
        except StorageError as e:
            if isinstance(e.__cause__, gexc.NotFound):
                return False
            raise

    # ---- raw stream log -------------------------------------------------------------------------------
    def _chunks(self, build_id: str) -> list[tuple[int, str]]:
        prefix = stream_prefix(build_id)
        out = []
        for name in self.list_keys(prefix):
            m = _CHUNK_RE.match(name[len(prefix):])
            if m:
                out.append((int(m.group(1)), name))
        return sorted(out)

    def append_log(self, build_id: str, line: str) -> None:
        stream_prefix(build_id)  # validate before buffering
        data = (line if line.endswith("\n") else line + "\n").encode("utf-8")
        with self._lock:
            buf = self._bufs.setdefault(build_id, _LogBuf())
            now = time.monotonic()
            if not buf.lines:
                buf.first_at = now
            buf.lines.append(data)
            buf.size += len(data)
            self._trim(build_id, buf)
            due = (buf.size >= self.chunk_bytes or now - buf.first_at >= self.flush_s) \
                and now >= buf.next_try
        if due:
            self._flush_one(build_id, buf, wait=False)   # raises StorageError if the upload failed
        elif self._background:
            with self._lock:
                self._ensure_flusher()

    def flush_log(self, build_id: str | None = None) -> None:
        """Upload buffered lines now (one build, or all). Raises ``StorageError``; lines stay buffered."""
        with self._lock:
            ids = [build_id] if build_id is not None else list(self._bufs)
            bufs = [(bid, self._bufs.get(bid)) for bid in ids]
        for bid, buf in bufs:
            if buf is not None:
                self._flush_one(bid, buf, wait=True)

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
            chunks = self._chunks(build_id)
            buf.next_n = chunks[-1][0] + 1 if chunks else 0
        for _ in range(5):
            key = stream_key(build_id, buf.next_n)
            try:
                self.put_bytes(key, payload, if_generation_match=0)  # create-only
            except StorageError as e:
                if isinstance(e.__cause__, gexc.PreconditionFailed):
                    # Another writer owns this number (or a retried create already landed — in that
                    # case re-reading proves it). Never overwrite: move on to the next free number.
                    existing = self.get_bytes(key)
                    buf.next_n += 1
                    if existing == payload:
                        return
                    continue
                raise
            buf.next_n += 1
            return
        raise StorageError(f"gcs could not allocate a stream chunk for {build_id!r}")

    def read_log(self, build_id: str) -> bytes:
        self.flush_log(build_id)
        return b"".join(self.get_bytes(name) or b"" for _, name in self._chunks(build_id))

    def _ensure_flusher(self) -> None:
        if self._flusher is not None and self._flusher.is_alive():
            return
        self._stop.clear()
        self._flusher = threading.Thread(target=self._flush_loop, name="gcs-log-flusher", daemon=True)
        self._flusher.start()

    def _flush_loop(self) -> None:
        interval = max(self.flush_s / 2, 0.05)
        while not self._stop.wait(interval):
            with self._lock:
                now = time.monotonic()
                due = [(bid, buf) for bid, buf in self._bufs.items()
                       if buf.lines and now - buf.first_at >= self.flush_s and now >= buf.next_try]
            for bid, buf in due:
                try:
                    self._flush_one(bid, buf, wait=False)
                except StorageError:
                    log.warning("stream_log_flush_failed", extra={"build_id": bid}, exc_info=True)
            with self._lock:
                if not any(b.lines for b in self._bufs.values()):
                    self._flusher = None
                    return

    def close(self) -> None:
        """Flush every buffer and stop the background flusher."""
        self._stop.set()
        t = self._flusher
        if t is not None and t is not threading.current_thread():
            t.join(timeout=5)
        self._flusher = None
        self.flush_log()
