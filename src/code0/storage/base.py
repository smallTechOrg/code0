"""Storage protocol (spec/architecture.md → Interfaces)."""

from __future__ import annotations

from pathlib import Path
from typing import Protocol, runtime_checkable


@runtime_checkable
class Storage(Protocol):
    def append_log(self, build_id: str, line: str) -> None: ...        # raw stream line, newline added
    def put_file(self, key: str, src: Path) -> None: ...
    def get_file(self, key: str, dest: Path) -> bool: ...                # False if missing
    def put_bytes(self, key: str, data: bytes) -> None: ...
    def get_bytes(self, key: str) -> bytes | None: ...
    def exists(self, key: str) -> bool: ...


class StorageError(OSError):
    pass


def stream_key(build_id: str, n: int = 0) -> str:
    return f"builds/{build_id}/stream/{n}.jsonl"


def bundle_key(build_id: str) -> str:
    return f"builds/{build_id}/repo.bundle"


def state_key(build_id: str) -> str:
    return f"builds/{build_id}/state.json"
