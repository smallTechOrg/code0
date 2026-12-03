"""Repo checkpoints to storage (spec/data.md → Storage layout).

``Checkpointer.snapshot(force=…)`` writes ``git bundle create <file> --all`` of the workspace to
``builds/<id>/repo.bundle`` plus ``builds/<id>/state.json`` (``{claude_session_id, last_seq, stage,
updated_at}``). It skips when the repo has no commit yet, and — unless forced — when the refs have not
changed since the last snapshot. A storage write is tried 3× (``StorageError`` after that → the worker
fails the build with ``storage_error``). The worker calls it after every ``commit`` highlight, at most
every ``PERIODIC_S`` seconds while lines stream, and at the end.
"""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from code0.config import get_settings
from code0.db.models import utcnow
from code0.logging import get_logger
from code0.storage.base import Storage, StorageError, bundle_key, state_key
from code0.worker.workspace import git

log = get_logger("code0.worker")

ATTEMPTS = 3
RETRY_S = 1.0
PERIODIC_S = 120.0


def refs_fingerprint(ws: Path) -> str | None:
    """Hash of HEAD + every ref; None when the repo has no commit yet."""
    head = git(ws, "rev-parse", "--verify", "-q", "HEAD", check=False)
    if head.returncode != 0:
        return None
    refs = git(ws, "for-each-ref", "--format=%(refname) %(objectname)", check=False).stdout
    sym = git(ws, "symbolic-ref", "-q", "HEAD", check=False).stdout
    return hashlib.sha256(f"{head.stdout}{sym}{refs}".encode()).hexdigest()


class Checkpointer:
    def __init__(self, ws: Path, build_id: str, storage: Storage,
                 state: Callable[[], dict[str, Any]] | None = None, sleep=time.sleep):
        self.ws = Path(ws)
        self.build_id = build_id
        self.storage = storage
        self.state = state or (lambda: {})
        self.sleep = sleep
        self.last_fingerprint: str | None = None
        self.last_at = time.monotonic()
        self.count = 0

    def due(self) -> bool:
        return time.monotonic() - self.last_at >= PERIODIC_S

    def snapshot(self, force: bool = False) -> bool:
        """True if a bundle was written. Raises ``StorageError`` after 3 failed writes."""
        self.last_at = time.monotonic()
        fp = refs_fingerprint(self.ws)
        if fp is None or (not force and fp == self.last_fingerprint):
            return False
        tmp_dir = get_settings().data_path / "tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        bundle = tmp_dir / f"bundle-{self.build_id}-{uuid.uuid4().hex[:8]}.bundle"
        try:
            git(self.ws, "bundle", "create", str(bundle), "--all", timeout=300)
            state = {**self.state(), "updated_at": utcnow().isoformat()}
            self._put(lambda: self.storage.put_file(bundle_key(self.build_id), bundle))
            self._put(lambda: self.storage.put_bytes(state_key(self.build_id),
                                                     json.dumps(state).encode()))
        finally:
            bundle.unlink(missing_ok=True)
        self.last_fingerprint = fp
        self.count += 1
        log.info("checkpoint", extra={"build_id": self.build_id, "n": self.count})
        return True

    def _put(self, write: Callable[[], None]) -> None:
        for attempt in range(1, ATTEMPTS + 1):
            try:
                write()
                return
            except OSError as e:  # StorageError is an OSError
                log.warning("checkpoint_write_failed", extra={"build_id": self.build_id,
                                                              "attempt": attempt,
                                                              "error": e.__class__.__name__})
                if attempt == ATTEMPTS:
                    raise StorageError(f"bundle upload failed {ATTEMPTS}x") from e
                self.sleep(RETRY_S * attempt)
