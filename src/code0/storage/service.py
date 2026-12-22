"""ServiceBucket — the build worker's ``Storage`` (``CODE0_STORAGE=service``, slice 4B; spec/architecture.md
→ "Worker isolation (B3)").

The worker holds no bucket credentials. Every object operation asks the service for a short-lived
grant (``POST /internal/builds/<id>/storage/grants`` through ``WorkerApi.grants``) and then talks to
the URL it got — a GCS V4 signed URL, or the service's own HMAC-signed ``/internal/blob/…`` URL
locally — with plain ``httpx`` (600 s timeouts for bundles; bodies stream from/to disk, no size goes
through memory).

* **Scope:** bound to one build. Any key outside ``builds/<build_id>/`` raises ``StorageError`` before
  any network call (the service refuses those grants anyway: 403).
* **Raw stream log:** the ``GcsBucket`` design (``storage/chunklog.py``): buffered lines flushed as
  create-only chunk objects through ``create_only`` grants; a taken number (412) moves on. The next free
  number is found by probing grants in batches (``exists`` on each grant), once per process.
* **Errors:** grant/API failures and non-2xx data-plane answers surface as ``StorageError`` (an
  ``OSError``), so the worker's existing handling applies (3 checkpoint tries → ``storage_error``; a
  failed log flush is logged and the lines stay buffered).
* ``grant()`` is service-side only: here it raises.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Any, Protocol

import httpx

from code0.storage.base import (ChunkExists, Grant, StorageError, build_prefix, key_in_build,
                                stream_key)
from code0.storage.chunklog import (BACKOFF_BASE_S, BACKOFF_MAX_S, CHUNK_BYTES, FLUSH_S,
                                    MAX_BUFFER_BYTES, ChunkedLog)

TIMEOUT_S = 60.0
BUNDLE_TIMEOUT_S = 600.0
PROBE_BATCH = 10
STREAM_CHUNK = 1024 * 1024


class GrantSource(Protocol):
    def grants(self, ops: list[dict[str, Any]]) -> list[dict[str, Any]]: ...


class ServiceBucket(ChunkedLog):
    def __init__(self, build_id: str, api: GrantSource, *, transport: httpx.BaseTransport | None = None,
                 timeout: float = TIMEOUT_S, chunk_bytes: int = CHUNK_BYTES, flush_s: float = FLUSH_S,
                 background_flush: bool = True, max_buffer_bytes: int = MAX_BUFFER_BYTES,
                 backoff_base_s: float = BACKOFF_BASE_S, backoff_max_s: float = BACKOFF_MAX_S):
        self.build_id = build_id
        self.prefix = build_prefix(build_id)
        self.api = api
        self.timeout = timeout
        self._transport = transport
        self._init_chunked_log(chunk_bytes=chunk_bytes, flush_s=flush_s,
                               background_flush=background_flush, max_buffer_bytes=max_buffer_bytes,
                               backoff_base_s=backoff_base_s, backoff_max_s=backoff_max_s)

    # ---- plumbing -------------------------------------------------------------------------------------
    def _check(self, key: str) -> None:
        if not key_in_build(key, self.build_id):
            raise StorageError(f"key outside this build's storage: {key!r}")

    def _validate_log_build(self, build_id: str) -> None:
        if build_id != self.build_id:
            raise StorageError(f"this worker can only write build {self.build_id!r}'s log")

    def _grants(self, ops: list[dict[str, Any]]) -> list[dict[str, Any]]:
        for op in ops:
            self._check(op["key"])
        try:
            out = self.api.grants(ops)
        except StorageError:
            raise
        except Exception as e:  # noqa: BLE001 — any API failure is a storage failure here
            raise StorageError(f"storage grant failed: {e.__class__.__name__}") from e
        if len(out) != len(ops):
            raise StorageError("storage grant answer does not match the request")
        return out

    def _grant(self, method: str, key: str, create_only: bool = False) -> dict[str, Any]:
        op: dict[str, Any] = {"method": method, "key": key}
        if create_only:
            op["create_only"] = True
        return self._grants([op])[0]

    def _client(self, timeout: float) -> httpx.Client:
        return httpx.Client(timeout=timeout, transport=self._transport, follow_redirects=False)

    @staticmethod
    def _fail(what: str, key: str, r: httpx.Response) -> StorageError:
        return StorageError(f"{what} {key!r} failed: HTTP {r.status_code}")

    # ---- objects --------------------------------------------------------------------------------------
    def exists(self, key: str) -> bool:
        return bool(self._grant("GET", key).get("exists"))

    def get_bytes(self, key: str) -> bytes | None:
        g = self._grant("GET", key)
        if not g.get("exists"):
            return None
        try:
            with self._client(self.timeout) as c:
                r = c.get(g["url"], headers=g.get("headers") or {})
        except httpx.HTTPError as e:
            raise StorageError(f"download {key!r} failed: {e.__class__.__name__}") from e
        if r.status_code == 404:
            return None
        if not r.is_success:
            raise self._fail("download", key, r)
        return r.content

    def get_file(self, key: str, dest: Path) -> bool:
        g = self._grant("GET", key)
        if not g.get("exists"):
            return False
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=dest.parent, prefix=".tmp-")
        try:
            with os.fdopen(fd, "wb") as f, self._client(BUNDLE_TIMEOUT_S) as c, \
                    c.stream("GET", g["url"], headers=g.get("headers") or {}) as r:
                if r.status_code == 404:
                    return False
                if not r.is_success:
                    raise self._fail("download", key, r)
                for chunk in r.iter_bytes(STREAM_CHUNK):
                    f.write(chunk)
            os.replace(tmp, dest)
            return True
        except httpx.HTTPError as e:
            raise StorageError(f"download {key!r} failed: {e.__class__.__name__}") from e
        finally:
            Path(tmp).unlink(missing_ok=True)

    def _put(self, key: str, content, size: int, *, create_only: bool = False,
             timeout: float | None = None) -> None:
        g = self._grant("PUT", key, create_only=create_only)
        headers = dict(g.get("headers") or {})
        headers["Content-Length"] = str(size)
        try:
            with self._client(timeout or self.timeout) as c:
                r = c.put(g["url"], content=content, headers=headers)
        except httpx.HTTPError as e:
            raise StorageError(f"upload {key!r} failed: {e.__class__.__name__}") from e
        if r.status_code == 412:
            raise ChunkExists(f"{key!r} exists")
        if not r.is_success:
            raise self._fail("upload", key, r)

    def put_bytes(self, key: str, data: bytes) -> None:
        self._put(key, data, len(data))

    def put_file(self, key: str, src: Path) -> None:
        src = Path(src)
        size = src.stat().st_size

        def body():
            with open(src, "rb") as f:
                while chunk := f.read(STREAM_CHUNK):
                    yield chunk

        self._put(key, body(), size, timeout=BUNDLE_TIMEOUT_S)

    def grant(self, key: str, method: str, *, ttl_s: int, create_only: bool = False) -> Grant:
        raise StorageError("the worker cannot issue storage grants")

    # ---- raw stream log hooks ----------------------------------------------------------------------------
    def _probe(self, start: int) -> list[bool]:
        """``exists`` for chunks ``start … start+PROBE_BATCH-1`` (one grants call)."""
        ops = [{"method": "PUT", "key": stream_key(self.build_id, n), "create_only": True}
               for n in range(start, start + PROBE_BATCH)]
        return [bool(g.get("exists")) for g in self._grants(ops)]

    def _discover_next_chunk(self, build_id: str) -> int:
        start = 0
        while True:
            flags = self._probe(start)
            for i, taken in enumerate(flags):
                if not taken:
                    return start + i
            start += PROBE_BATCH

    def _chunk_numbers(self, build_id: str) -> list[int]:
        self._validate_log_build(build_id)
        out, start = [], 0
        while True:
            flags = self._probe(start)
            out += [start + i for i, taken in enumerate(flags) if taken]
            if not all(flags):
                return out
            start += PROBE_BATCH

    def _create_chunk(self, build_id: str, n: int, payload: bytes) -> None:
        self._put(stream_key(build_id, n), payload, len(payload), create_only=True)

    def _chunk_bytes(self, build_id: str, n: int) -> bytes | None:
        return self.get_bytes(stream_key(build_id, n))
