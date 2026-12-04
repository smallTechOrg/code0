"""Storage protocol (spec/architecture.md → Interfaces)."""

from __future__ import annotations

from pathlib import Path
from typing import Protocol, runtime_checkable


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


class StorageError(OSError):
    pass


def validate_key(key: str) -> list[str]:
    """Split ``key`` into path parts; ``StorageError`` on anything that could escape the root."""
    parts = key.split("/") if key else []
    if not parts or key.startswith("/") or "\\" in key or "\x00" in key \
            or any(part in ("", ".", "..") for part in parts):
        raise StorageError(f"invalid storage key: {key!r}")
    return parts


def stream_prefix(build_id: str) -> str:
    validate_key(f"builds/{build_id}")
    return f"builds/{build_id}/stream/"


def stream_key(build_id: str, n: int = 0) -> str:
    return f"builds/{build_id}/stream/{n}.jsonl"


def bundle_key(build_id: str) -> str:
    return f"builds/{build_id}/repo.bundle"


def state_key(build_id: str) -> str:
    return f"builds/{build_id}/state.json"


def session_key(build_id: str) -> str:
    """Snapshot of the build's Claude session transcript (``--resume`` after an interruption)."""
    return f"builds/{build_id}/claude-session.tar.gz"
