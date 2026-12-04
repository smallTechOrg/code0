"""LocalBucket — Phase-1 storage under ``{CODE0_DATA_DIR}/bucket/`` (spec/data.md → Storage layout)."""

from __future__ import annotations

import os
import shutil
import tempfile
import threading
from pathlib import Path

from code0.storage.base import stream_key, validate_key


class LocalBucket:
    def __init__(self, root: Path):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def _path(self, key: str) -> Path:
        return self.root.joinpath(*validate_key(key))

    def append_log(self, build_id: str, line: str) -> None:
        path = self._path(stream_key(build_id, 0))
        path.parent.mkdir(parents=True, exist_ok=True)
        data = line if line.endswith("\n") else line + "\n"
        with self._lock, open(path, "a", encoding="utf-8") as f:
            f.write(data)

    def flush_log(self, build_id: str | None = None) -> None:
        """No-op: every ``append_log`` is already written through to ``0.jsonl``."""

    def read_log(self, build_id: str) -> bytes:
        return self.get_bytes(stream_key(build_id, 0)) or b""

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
