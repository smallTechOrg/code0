"""LocalBucket — Phase-1 storage under ``{CODE0_DATA_DIR}/bucket/`` (spec/data.md → Storage layout).

Phase 4 (slice 4B):

* **Numbered log chunks**, like ``GcsBucket``: ``builds/<id>/stream/<n>.jsonl``. Each LocalBucket
  instance appends (write-through, no buffering) to its own chunk per build — the next free number when
  it first writes that build's log — and ``read_log`` concatenates every chunk in numeric order. The
  worker's ``ServiceBucket`` creates chunks through create-only grants, so both writers coexist.
* **Grants:** ``grant(key, method, ttl_s=, create_only=)`` returns an HMAC-signed
  ``/internal/blob/<key>`` URL on the service (``storage/grants.py`` signs and serves it);
  ``create_new`` / ``open_for_read`` are the blob route's write/read primitives.
"""

from __future__ import annotations

import os
import re
import shutil
import tempfile
import threading
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from code0.storage.base import ChunkExists, Grant, StorageError, stream_key, stream_prefix, validate_key

_CHUNK_RE = re.compile(r"^(\d+)\.jsonl$")


class LocalBucket:
    def __init__(self, root: Path, *, blob_base_url: str | None = None):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.blob_base_url = blob_base_url
        self._lock = threading.Lock()
        self._log_chunk: dict[str, int] = {}     # build id → the chunk this instance appends to

    def _path(self, key: str) -> Path:
        return self.root.joinpath(*validate_key(key))

    # ---- raw stream log ----------------------------------------------------------------------------
    def _chunk_numbers(self, build_id: str) -> list[int]:
        d = self._path(stream_prefix(build_id).rstrip("/"))
        if not d.is_dir():
            return []
        return sorted(int(m.group(1)) for p in d.iterdir() if (m := _CHUNK_RE.match(p.name)))

    def append_log(self, build_id: str, line: str) -> None:
        stream_prefix(build_id)  # validate
        data = line if line.endswith("\n") else line + "\n"
        with self._lock:
            n = self._log_chunk.get(build_id)
            if n is None:
                existing = self._chunk_numbers(build_id)
                n = existing[-1] + 1 if existing else 0
                path = self._path(stream_key(build_id, n))
                path.parent.mkdir(parents=True, exist_ok=True)
                while True:  # claim a fresh chunk file (another writer may own the next number)
                    try:
                        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
                        os.close(fd)
                        break
                    except FileExistsError:
                        n += 1
                        path = self._path(stream_key(build_id, n))
                self._log_chunk[build_id] = n
            path = self._path(stream_key(build_id, n))
            with open(path, "a", encoding="utf-8") as f:
                f.write(data)

    def flush_log(self, build_id: str | None = None) -> None:
        """No-op: every ``append_log`` is already written through to its chunk."""

    def read_log(self, build_id: str) -> bytes:
        return b"".join(self.get_bytes(stream_key(build_id, n)) or b""
                        for n in self._chunk_numbers(build_id))

    # ---- objects -------------------------------------------------------------------------------------
    def _atomic_write(self, path: Path, writer) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
        try:
            with os.fdopen(fd, "wb") as f:
                writer(f)
            os.replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    def put_file(self, key: str, src: Path) -> None:
        path = self._path(key)
        with open(src, "rb") as s:
            self._atomic_write(path, lambda f: shutil.copyfileobj(s, f))

    def get_file(self, key: str, dest: Path) -> bool:
        path = self._path(key)
        if not path.is_file():
            return False
        Path(dest).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, dest)
        return True

    def put_bytes(self, key: str, data: bytes) -> None:
        self._atomic_write(self._path(key), lambda f: f.write(data))

    def get_bytes(self, key: str) -> bytes | None:
        path = self._path(key)
        return path.read_bytes() if path.is_file() else None

    def exists(self, key: str) -> bool:
        return self._path(key).is_file()

    def copy(self, src_key: str, dest_key: str) -> bool:
        """Server-side copy (iterate's ``base.bundle``); False if ``src_key`` is missing."""
        src = self._path(src_key)
        if not src.is_file():
            return False
        with open(src, "rb") as s:
            self._atomic_write(self._path(dest_key), lambda f: shutil.copyfileobj(s, f))
        return True

    # ---- blob route primitives (storage/grants.py) ---------------------------------------------------
    def tmp_path_for(self, key: str) -> Path:
        """A fresh temp file next to ``key``'s final location (same filesystem → atomic commit)."""
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tmp-")
        os.close(fd)
        return Path(tmp)

    def commit(self, tmp: Path, key: str, *, create_only: bool = False) -> None:
        """Move the finished temp file into place. ``create_only`` → ``ChunkExists`` if ``key``
        exists (an exclusive hard link, so two racing creates can never both win)."""
        path = self._path(key)
        try:
            if create_only:
                try:
                    os.link(tmp, path)
                except FileExistsError:
                    raise ChunkExists(f"{key!r} exists") from None
            else:
                os.replace(tmp, path)
        finally:
            Path(tmp).unlink(missing_ok=True)

    def write_stream(self, key: str, chunks: Iterable[bytes], *, create_only: bool = False) -> None:
        tmp = self.tmp_path_for(key)
        try:
            with open(tmp, "wb") as f:
                for chunk in chunks:
                    f.write(chunk)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
        self.commit(tmp, key, create_only=create_only)

    def file_path(self, key: str) -> Path | None:
        path = self._path(key)
        return path if path.is_file() else None

    # ---- grants (slice 4B) ---------------------------------------------------------------------------
    def grant(self, key: str, method: str, *, ttl_s: int, create_only: bool = False,
              base_url: str | None = None) -> Grant:
        """An HMAC-signed ``/internal/blob/<key>`` URL on this service (spec/api.md)."""
        from code0.storage import grants

        method = method.upper()
        if method not in ("GET", "PUT"):
            raise StorageError(f"unsupported grant method {method!r}")
        validate_key(key)
        base = base_url or self.blob_base_url
        if not base:
            from code0.config import get_settings

            base = get_settings().effective_internal_url
        create_only = bool(create_only and method == "PUT")
        expires_at = datetime.now(UTC) + timedelta(seconds=max(1, int(ttl_s)))
        url = grants.blob_url(base, key, method, int(expires_at.timestamp()), create_only)
        return Grant(key=key, method=method, url=url, headers={}, expires_at=expires_at,
                     exists=self.exists(key))
