"""Checkpoints to storage and the restore after an interruption (spec/data.md → Storage layout;
spec/agent.md §4.6).

``Checkpointer.snapshot(force=…)`` writes ``git bundle create <file> --all`` of the workspace to
``builds/<id>/repo.bundle``, the Claude session transcript (``worker/claude_session.py``) to
``builds/<id>/claude-session.tar.gz`` and ``builds/<id>/state.json`` (``{claude_session_id, last_seq,
stage, phase, head, attempts…, session_snapshot, updated_at}``). It skips when the repo has no commit
yet, and — unless forced — when neither the refs nor the transcript changed since the last snapshot.
A bundle/state write is tried 3× (``StorageError`` after that → the worker fails the build with
``storage_error``); the session snapshot is best effort (a resume without it starts a fresh session).
The worker calls it after every ``commit`` highlight, at most every ``PERIODIC_S`` seconds while lines
stream, and at the end.

Phase 3 (hint & retry): the worker's final snapshot (``snapshot(final=True)``) writes ``state.json`` and
the session snapshot even before the first commit (no bundle then); ``read_state`` reads that
``state.json`` without requiring a bundle.

Phase 5 (H5, slice 5G — spec/agent.md §4.9 "Non-blocking I/O"): while the CLI streams, a checkpoint
runs on the worker's background uploader, never on the stdout reader. ``Checkpointer.job(state)``
returns that job: the ``state.json`` values (``claude_session_id``, ``last_seq``, ``stage``, ``phase``,
counters) are captured when the job is **submitted** — so they describe the commit that triggered it —
and the job does the rest when it runs (``git bundle create`` only when the refs changed, the uploads
with their 3 tries, then ``on_bundle(head)`` — the worker's ``POST …/checkpoint {head}`` — after a
bundle upload). Snapshots are serialised (one lock), so the final, synchronous snapshot on the main
thread never overlaps a job.

``load_state`` / ``has_checkpoint`` tell whether a build can resume; ``restore_repo`` rebuilds a fresh
workspace from the bundle (HEAD ``main``, every committed phase intact, no remote; Phase 5: plus
``refs/code0/wip`` when the bundle has it and the caller asks — ``with_wip``, the after-limit start
only, spec/agent.md §4.10) and ``restore_session`` puts the
transcript back under the new cwd's project dir.
"""

from __future__ import annotations

import hashlib
import json
import shutil
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from code0.config import get_settings
from code0.db.models import utcnow
from code0.logging import get_logger
from code0.storage.base import Storage, StorageError, bundle_key, session_key, state_key
from code0.worker import claude_session
from code0.worker.wip import WIP_REF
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
                 state: Callable[[], dict[str, Any]] | None = None, sleep=time.sleep,
                 on_bundle: Callable[[str], None] | None = None):
        self.ws = Path(ws)
        self.build_id = build_id
        self.storage = storage
        self.state = state or (lambda: {})
        self.sleep = sleep
        self.on_bundle = on_bundle           # 5G: register the uploaded bundle (POST …/checkpoint)
        self.last_fingerprint: str | None = None
        self.last_session: tuple | None = None
        self.session_saved = False
        self.last_at = time.monotonic()
        self.count = 0
        self._lock = threading.Lock()        # one snapshot at a time (uploader job vs final snapshot)

    def due(self) -> bool:
        return time.monotonic() - self.last_at >= PERIODIC_S

    def job(self, state: dict[str, Any], force: bool = False) -> Callable[[], bool]:
        """The uploader job for a checkpoint (5G): ``state`` is captured now, at submit; the bundle,
        uploads and registration happen when the job runs. Submitting restarts the periodic timer."""
        captured = dict(state)
        self.last_at = time.monotonic()
        return lambda: self.snapshot(force=force, state=captured)

    def snapshot(self, force: bool = False, final: bool = False,
                 state: dict[str, Any] | None = None) -> bool:
        """True if anything was written. Raises ``StorageError`` after 3 failed bundle/state writes.

        ``final`` (the worker's last snapshot, Phase 3): before the first commit there is no bundle,
        but ``state.json`` and the session snapshot are still written, so a hint & retry can
        ``--resume`` the session (spec/agent.md §4.7). ``state`` (5G job form): the values captured at
        submit; without it the ``state`` callable is asked now."""
        with self._lock:
            return self._snapshot(force, final, state)

    def _snapshot(self, force: bool, final: bool, captured: dict[str, Any] | None) -> bool:
        self.last_at = time.monotonic()
        fp = refs_fingerprint(self.ws)
        if fp is None:
            return self._pre_commit_snapshot(captured) if final else False
        state = dict(captured if captured is not None else self.state())
        sid = state.get("claude_session_id")
        sig = claude_session.signature(sid, self.ws) if sid else None
        repo_changed = force or fp != self.last_fingerprint
        session_changed = sig is not None and (force or sig != self.last_session)
        if not repo_changed and not session_changed:
            return False
        tmp_dir = get_settings().data_path / "tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        tag = f"{self.build_id}-{uuid.uuid4().hex[:8]}"
        bundle = tmp_dir / f"bundle-{tag}.bundle"
        tarball = tmp_dir / f"session-{tag}.tar.gz"
        try:
            if repo_changed:
                git(self.ws, "bundle", "create", str(bundle), "--all", timeout=300)
                self._put(lambda: self.storage.put_file(bundle_key(self.build_id), bundle))
            if session_changed:
                self._save_session(sid, sig, tarball)
            head = git(self.ws, "rev-parse", "HEAD", check=False).stdout.strip() or None
            state.update(head=head, session_snapshot=self.session_saved,
                         cwd=str(self.ws), updated_at=utcnow().isoformat())
            self._put(lambda: self.storage.put_bytes(state_key(self.build_id),
                                                     json.dumps(state).encode()))
        finally:
            bundle.unlink(missing_ok=True)
            tarball.unlink(missing_ok=True)
        self.last_fingerprint = fp
        self.count += 1
        log.info("checkpoint", extra={"build_id": self.build_id, "n": self.count,
                                      "repo": repo_changed, "session": session_changed})
        if repo_changed and head and self.on_bundle is not None:
            self.on_bundle(head)             # the bundle is in storage: the service records it
        return True

    def _pre_commit_snapshot(self, captured: dict[str, Any] | None = None) -> bool:
        """No commit yet: session snapshot (if the transcript exists) + ``state.json`` (``head``
        null); no bundle, so ``has_checkpoint`` stays False (no resume after an interruption)."""
        state = dict(captured if captured is not None else self.state())
        sid = state.get("claude_session_id")
        sig = claude_session.signature(sid, self.ws) if sid else None
        if sig is not None and sig != self.last_session:
            tmp_dir = get_settings().data_path / "tmp"
            tmp_dir.mkdir(parents=True, exist_ok=True)
            tarball = tmp_dir / f"session-{self.build_id}-{uuid.uuid4().hex[:8]}.tar.gz"
            try:
                self._save_session(sid, sig, tarball)
            finally:
                tarball.unlink(missing_ok=True)
        state.update(head=None, session_snapshot=self.session_saved, cwd=str(self.ws),
                     updated_at=utcnow().isoformat())
        self._put(lambda: self.storage.put_bytes(state_key(self.build_id),
                                                 json.dumps(state).encode()))
        self.count += 1
        log.info("checkpoint", extra={"build_id": self.build_id, "n": self.count, "repo": False,
                                      "session": self.session_saved, "pre_commit": True})
        return True

    def _save_session(self, sid: str, sig: tuple, tarball: Path) -> None:
        """Best effort: a failed session upload only means a resume starts a fresh session."""
        try:
            if not claude_session.pack(sid, self.ws, tarball):
                return
            self._put(lambda: self.storage.put_file(session_key(self.build_id), tarball))
        except (OSError, ValueError):
            log.warning("session_snapshot_failed", extra={"build_id": self.build_id}, exc_info=True)
            return
        self.last_session = sig
        self.session_saved = True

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


# ---- restore (resume after an interruption) ----------------------------------------------------------


def load_state(storage: Storage, build_id: str) -> dict[str, Any] | None:
    """The checkpoint's state.json when both it and the bundle exist; else None."""
    raw = storage.get_bytes(state_key(build_id))
    if raw is None or not storage.exists(bundle_key(build_id)):
        return None
    try:
        state = json.loads(raw)
    except ValueError:
        return None
    return state if isinstance(state, dict) else None


def read_state(storage: Storage, build_id: str) -> dict[str, Any] | None:
    """``state.json`` alone (Phase 3: it may exist without a bundle when the build failed before its
    first commit — a hint & retry still finds the session id there); None when missing/unreadable."""
    try:
        raw = storage.get_bytes(state_key(build_id))
    except OSError:
        return None
    if raw is None:
        return None
    try:
        state = json.loads(raw)
    except ValueError:
        return None
    return state if isinstance(state, dict) else None


def has_checkpoint(storage: Storage, build_id: str) -> bool:
    return storage.exists(state_key(build_id)) and storage.exists(bundle_key(build_id))


def restore_repo(ws: Path, storage: Storage, build_id: str, *, with_wip: bool = False) -> None:
    """Replace ``ws`` by a fresh repo from the bundle: branches restored, HEAD ``main`` checked out.
    ``with_wip`` (only the after-limit start, spec/agent.md §4.10): also ``refs/code0/wip`` when the
    bundle has it (one download; ``wip.restore`` applies it). Other restores (crash resume, retry)
    never bring the ref, so a stale wip can't ride along in later bundles."""
    tmp_dir = get_settings().data_path / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    bundle = tmp_dir / f"restore-{build_id}-{uuid.uuid4().hex[:8]}.bundle"
    try:
        if not storage.get_file(bundle_key(build_id), bundle):
            raise StorageError(f"checkpoint bundle for {build_id} is missing")
        ws = Path(ws)
        if ws.exists():
            shutil.rmtree(ws)
        ws.mkdir(parents=True)
        git(ws, "init", "-q", "-b", "main")
        git(ws, "fetch", "-q", "--update-head-ok", str(bundle), "+refs/heads/*:refs/heads/*",
            timeout=300)
        if git(ws, "rev-parse", "--verify", "-q", "refs/heads/main", check=False).returncode != 0:
            # no `main` in the bundle (unusual): check out whatever branch it had
            first = git(ws, "for-each-ref", "--format=%(refname:short)", "refs/heads",
                        check=False).stdout.split()
            if not first:
                raise StorageError(f"checkpoint bundle for {build_id} has no branch")
            git(ws, "branch", "-m", first[0], "main")
        git(ws, "checkout", "-q", "-f", "main")
        git(ws, "reset", "-q", "--hard", "main")
        if with_wip:
            heads = git(ws, "bundle", "list-heads", str(bundle), WIP_REF, check=False, timeout=300)
            if heads.returncode == 0 and heads.stdout.strip():
                git(ws, "fetch", "-q", str(bundle), f"+{WIP_REF}:{WIP_REF}", timeout=300)
    finally:
        bundle.unlink(missing_ok=True)


def restore_session(ws: Path, storage: Storage, build_id: str, session_id: str | None) -> bool:
    """Put the session transcript back under ``ws``'s project dir; True if ``--resume`` can use it."""
    if not claude_session.valid_session_id(session_id):
        return False
    tmp_dir = get_settings().data_path / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    tarball = tmp_dir / f"restore-session-{build_id}-{uuid.uuid4().hex[:8]}.tar.gz"
    try:
        if not storage.get_file(session_key(build_id), tarball):
            return False
        return claude_session.unpack(tarball, session_id, ws) is not None
    finally:
        tarball.unlink(missing_ok=True)


def commit_log(ws: Path, limit: int = 50) -> str:
    out = git(ws, "log", "--oneline", f"-n{limit}", check=False).stdout.strip()
    return out or "(no commits)"
