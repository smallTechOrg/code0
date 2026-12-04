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
  once and continues after the highest existing chunk. ``read_log`` concatenates chunks in numeric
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
FLUSH_S = 5.0
TIMEOUT_S = 60.0
BUNDLE_TIMEOUT_S = 600.0
_CHUNK_RE = re.compile(r"^(\d+)\.jsonl$")


@dataclass
class _LogBuf:
    next_n: int | None = None          # None → not yet discovered from the bucket
    lines: list[bytes] = field(default_factory=list)
    size: int = 0
    first_at: float = 0.0


class GcsBucket:
    def __init__(self, bucket: str, *, client: gcs.Client | None = None, retry: Retry = DEFAULT_RETRY,
                 timeout: float = TIMEOUT_S, chunk_bytes: int = CHUNK_BYTES, flush_s: float = FLUSH_S,
                 background_flush: bool = True):
        if not bucket:
            raise StorageError("CODE0_GCS_BUCKET is required when CODE0_STORAGE=gcs")
        self.bucket_name = bucket
        self._client = client
        self._bucket: gcs.Bucket | None = None
        self.retry = retry
        self.timeout = timeout
        self.chunk_bytes = chunk_bytes
        self.flush_s = flush_s
        self._bufs: dict[str, _LogBuf] = {}
        self._lock = threading.RLock()        # guards _bufs and serialises chunk uploads per process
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
            if not buf.lines:
                buf.first_at = time.monotonic()
            buf.lines.append(data)
            buf.size += len(data)
            due = buf.size >= self.chunk_bytes or time.monotonic() - buf.first_at >= self.flush_s
            if due:
                self._flush_one(build_id, buf)
            elif self._background:
                self._ensure_flusher()

    def flush_log(self, build_id: str | None = None) -> None:
        """Upload buffered lines now (one build, or all). Raises ``StorageError``; lines stay buffered."""
        with self._lock:
            ids = [build_id] if build_id is not None else list(self._bufs)
            for bid in ids:
                buf = self._bufs.get(bid)
                if buf is not None:
                    self._flush_one(bid, buf)

    def _flush_one(self, build_id: str, buf: _LogBuf) -> None:
        if not buf.lines:
            return
        if buf.next_n is None:
            chunks = self._chunks(build_id)
            buf.next_n = chunks[-1][0] + 1 if chunks else 0
        payload = b"".join(buf.lines)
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
                        break
                    continue
                raise
            buf.next_n += 1
            break
        else:
            raise StorageError(f"gcs could not allocate a stream chunk for {build_id!r}")
        buf.lines.clear()
        buf.size = 0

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
                for bid, buf in list(self._bufs.items()):
                    if buf.lines and now - buf.first_at >= self.flush_s:
                        try:
                            self._flush_one(bid, buf)
                        except StorageError:
                            log.warning("stream_log_flush_failed", extra={"build_id": bid}, exc_info=True)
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
