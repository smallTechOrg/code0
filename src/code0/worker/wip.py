"""Uncommitted work across a usage-limit pause (spec/agent.md §4.10, Phase 5 slice 5F — H3).

A paused worker checkpoints and exits; the next worker starts on a fresh workspace from the bundle.
So that the agent's uncommitted edits survive the gap, they travel in the bundle as one commit under
``refs/code0/wip`` — never on ``main``, never in the real index:

- ``save(ws)`` — with a temporary index (``GIT_INDEX_FILE``) seeded from a **copy of the real index**
  (``.git/index``; no index yet → ``git read-tree HEAD``), so every path git tracks stays in the tree —
  a path HEAD tracks even if ``.gitignore`` now matches it, and an ignored file the agent force-added
  (``git add -f``) but has not committed. Then ``git add -A`` (``.gitignore`` respected for untracked paths,
  so ``.venv/``, ``data/``, ``.code0/`` stay out), ``git write-tree``, ``git commit-tree -p HEAD -m
  "code0 wip"``, ``git update-ref refs/code0/wip <sha>``. A tree equal to HEAD's deletes the ref
  instead. ``main``, HEAD and the real index are untouched. Returns the wip commit (None: nothing to
  save, no commit yet, or git failed — the pause still proceeds with the committed checkpoint).
- ``fetch(ws, storage, build_id)`` — make sure ``refs/code0/wip`` is in a restored workspace. Since 5G
  ``checkpoint.restore_repo(..., with_wip=True)`` (the after-limit start only) already fetches it with
  the branches (one download), so the worker does not call this; when the ref is already there it returns True without touching storage, otherwise it
  fetches the ref from the stored bundle.
- ``restore(ws)`` — if ``refs/code0/wip`` exists: ``git read-tree -u --reset refs/code0/wip`` then
  ``git reset -q`` (work tree = the saved tree incl. deletions, index = HEAD, new files come back
  untracked), and the ref is deleted. A git failure here is logged (``wip_restore_failed``) and the
  run continues without the wip (returns False) — the committed checkpoint still stands.

DB-free (the worker imports it).
"""

from __future__ import annotations

import shutil
import subprocess
import uuid
from pathlib import Path

from code0.config import get_settings
from code0.logging import get_logger
from code0.storage.base import Storage, bundle_key
from code0.worker.workspace import GIT_EMAIL, GIT_NAME, GIT_TIMEOUT_S, git, git_env

log = get_logger("code0.worker")

WIP_REF = "refs/code0/wip"
WIP_MESSAGE = "code0 wip"
_GIT_ERRORS = (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError)


def _git_with_index(ws: Path, index: Path, *args: str) -> str:
    env = git_env()
    env.update({"GIT_INDEX_FILE": str(index), "GIT_AUTHOR_NAME": GIT_NAME, "GIT_AUTHOR_EMAIL": GIT_EMAIL,
                "GIT_COMMITTER_NAME": GIT_NAME, "GIT_COMMITTER_EMAIL": GIT_EMAIL})
    out = subprocess.run(["git", *args], cwd=ws, capture_output=True, text=True, check=True,
                         timeout=max(GIT_TIMEOUT_S, 300), env=env)
    return out.stdout.strip()


def _has_ref(ws: Path, ref: str) -> bool:
    return git(ws, "rev-parse", "--verify", "-q", ref, check=False).returncode == 0


def save(ws: Path) -> str | None:
    """Record the uncommitted work as ``refs/code0/wip`` (see module doc); the wip commit or None."""
    ws = Path(ws)
    try:
        head = git(ws, "rev-parse", "--verify", "-q", "HEAD", check=False)
        if head.returncode != 0:
            return None            # no commit yet: nothing to anchor a wip commit on
        git_dir = Path(git(ws, "rev-parse", "--absolute-git-dir").stdout.strip())
        index = git_dir / f"code0-wip-index-{uuid.uuid4().hex[:8]}"
        try:
            # Seed from a copy of the real index (else HEAD): an empty index would drop tracked paths
            # that ``.gitignore`` matches (committed earlier, or force-added) from the tree, and
            # ``restore`` (``read-tree -u --reset``) would then delete them from the work tree.
            real_index = git_dir / "index"
            if real_index.is_file():
                shutil.copyfile(real_index, index)
            else:
                _git_with_index(ws, index, "read-tree", "HEAD")
            _git_with_index(ws, index, "add", "-A")
            tree = _git_with_index(ws, index, "write-tree")
        finally:
            index.unlink(missing_ok=True)
        head_tree = git(ws, "rev-parse", "HEAD^{tree}").stdout.strip()
        if tree == head_tree:
            if _has_ref(ws, WIP_REF):
                git(ws, "update-ref", "-d", WIP_REF)
            return None
        sha = _git_with_index(ws, index, "commit-tree", tree, "-p", "HEAD", "-m", WIP_MESSAGE)
        git(ws, "update-ref", WIP_REF, sha)
    except _GIT_ERRORS:
        log.warning("wip_save_failed", exc_info=True)
        return None
    log.info("wip_saved", extra={"sha": sha[:12]})
    return sha


def fetch(ws: Path, storage: Storage, build_id: str) -> bool:
    """``refs/code0/wip`` in ``ws``: already there (``checkpoint.restore_repo`` fetched it) → True with no
    download; else fetched from the stored bundle. True if the ref is now there."""
    ws = Path(ws)
    try:
        if _has_ref(ws, WIP_REF):
            return True
    except _GIT_ERRORS:
        log.warning("wip_fetch_failed", extra={"build_id": build_id}, exc_info=True)
        return False
    tmp_dir = get_settings().data_path / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    bundle = tmp_dir / f"wip-{build_id}-{uuid.uuid4().hex[:8]}.bundle"
    try:
        if not storage.get_file(bundle_key(build_id), bundle):
            return False
        heads = git(ws, "bundle", "list-heads", str(bundle), WIP_REF, check=False, timeout=300)
        if heads.returncode != 0 or not heads.stdout.strip():
            return False
        git(ws, "fetch", "-q", str(bundle), f"+{WIP_REF}:{WIP_REF}", timeout=300)
        return _has_ref(ws, WIP_REF)
    except _GIT_ERRORS:
        log.warning("wip_fetch_failed", extra={"build_id": build_id}, exc_info=True)
        return False
    finally:
        bundle.unlink(missing_ok=True)


def restore(ws: Path) -> bool:
    """Put the saved uncommitted work back into the work tree (see module doc); True if it was restored.
    A git failure is logged and returns False: the run continues on the committed checkpoint."""
    ws = Path(ws)
    try:
        if not _has_ref(ws, WIP_REF):
            return False
    except _GIT_ERRORS:
        log.warning("wip_restore_failed", exc_info=True)
        return False
    try:
        git(ws, "read-tree", "-u", "--reset", WIP_REF, timeout=300)
        git(ws, "reset", "-q")
    except _GIT_ERRORS:
        log.warning("wip_restore_failed", exc_info=True)
        return False
    finally:
        try:
            git(ws, "update-ref", "-d", WIP_REF, check=False)
        except _GIT_ERRORS:
            log.warning("wip_ref_delete_failed", exc_info=True)
    log.info("wip_restored")
    return True


__all__ = ["WIP_REF", "WIP_MESSAGE", "save", "fetch", "restore"]
