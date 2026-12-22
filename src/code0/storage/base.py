"""Storage protocol (spec/architecture.md → Interfaces) + key helpers + the Phase-4 ``Grant``."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal, Protocol, runtime_checkable

GrantMethod = Literal["GET", "PUT"]


@dataclass(frozen=True)
class Grant:
    """A short-lived, service-issued permission to GET or PUT exactly one object (slice 4B).

    ``url`` + ``headers`` are everything the holder needs (GCS: a V4 signed URL and its signed
    headers; local: an HMAC-signed ``/internal/blob/…`` URL). ``exists`` tells whether the object
    existed when the grant was issued (so a worker can skip a GET of a missing object)."""
    key: str
    method: str
    url: str
    headers: dict[str, str]
    expires_at: datetime
    exists: bool


@runtime_checkable
class Storage(Protocol):
    def append_log(self, build_id: str, line: str) -> None: ...        # raw stream line, newline added
    def flush_log(self, build_id: str | None = None) -> None: ...       # make buffered log lines durable
    def read_log(self, build_id: str) -> bytes: ...                    # whole raw stream log (all chunks)
    def put_file(self, key: str, src: Path) -> None: ...
    def get_file(self, key: str, dest: Path) -> bool: ...                # False if missing
    def put_bytes(self, key: str, data: bytes) -> None: ...
    def get_bytes(self, key: str) -> bytes | None: ...
    def exists(self, key: str) -> bool: ...
    # Phase 4 (4B), service side only: LocalBucket / GcsBucket issue grants; the worker's
    # ServiceBucket refuses (it can only *use* grants).
    def grant(self, key: str, method: GrantMethod, *, ttl_s: int,
              create_only: bool = False) -> Grant: ...


class StorageError(OSError):
    pass


class ChunkExists(StorageError):
    """A create-only write found the object already there (GCS 412 / local ``O_EXCL``)."""


def validate_key(key: str) -> list[str]:
    """Split ``key`` into path parts; ``StorageError`` on anything that could escape the root."""
    parts = key.split("/") if key else []
    if not parts or key.startswith("/") or "\\" in key or "\x00" in key \
            or any(part in ("", ".", "..") for part in parts):
        raise StorageError(f"invalid storage key: {key!r}")
    return parts


# A grantable key part: no traversal, no percent-encoding, no separators of any kind (slice 4B).
_GRANT_PART_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def build_prefix(build_id: str) -> str:
    """``builds/<build_id>/`` (the build id itself must be one plain key part)."""
    if not isinstance(build_id, str) or not _GRANT_PART_RE.match(build_id):
        raise StorageError(f"invalid build id: {build_id!r}")
    return f"builds/{build_id}/"


def key_in_build(key: str, build_id: str) -> bool:
    """True iff ``key`` is a plain object key strictly under ``builds/<build_id>/`` — no ``..``, no
    percent-encoded traversal, no empty or dot parts, every part ``[A-Za-z0-9][A-Za-z0-9._-]*``."""
    try:
        prefix = build_prefix(build_id)
        parts = validate_key(key)
    except StorageError:
        return False
    if not key.startswith(prefix) or len(parts) < 3:
        return False
    return all(_GRANT_PART_RE.match(p) for p in parts)


# Round 2 R4: a code question's snapshot, ``asks/<id>/tree.tar.gz`` (``a_`` + 10 base32 chars).
ASK_TREE_KEY_RE = re.compile(r"^asks/a_[a-z2-7]{10}/tree\.tar\.gz$")


def ask_tree_key(ask_id: str) -> str:
    """``asks/<ask_id>/tree.tar.gz``; ``StorageError`` for anything that is not a code-question id."""
    key = f"asks/{ask_id}/tree.tar.gz"
    if not isinstance(ask_id, str) or not ASK_TREE_KEY_RE.match(key):
        raise StorageError(f"invalid ask id: {ask_id!r}")
    return key


def stream_prefix(build_id: str) -> str:
    validate_key(f"builds/{build_id}")
    return f"builds/{build_id}/stream/"


def stream_key(build_id: str, n: int = 0) -> str:
    return f"builds/{build_id}/stream/{n}.jsonl"


def bundle_key(build_id: str) -> str:
    return f"builds/{build_id}/repo.bundle"


def base_bundle_key(build_id: str) -> str:
    """(Phase 4) the iterate revision's starting point, copied by the service from the parent."""
    return f"builds/{build_id}/base.bundle"


def state_key(build_id: str) -> str:
    return f"builds/{build_id}/state.json"


def session_key(build_id: str) -> str:
    """Snapshot of the build's Claude session transcript (``--resume`` after an interruption)."""
    return f"builds/{build_id}/claude-session.tar.gz"
