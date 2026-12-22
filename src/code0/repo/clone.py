"""Service-side clone of a repository into ``builds/<id>/base.bundle`` (R3-E; spec/architecture.md →
"Service-side clone").

The worker never holds a GitHub token, so the *service* clones — inside ``POST /api/changes``, because on
Cloud Run a background thread gets no CPU outside a request — with the person's borrowed token and hands
the worker a bundle of the default branch. ``git clone --bare --single-branch --branch <default>
--no-tags`` (no partial-clone filter and no ``--depth``: a bundle needs every object of the branch's
history) with ``export.service.git_env`` (scrubbed env, hooks off, fsck on, no redirects, ``protocol.allow``
never except http/https/file) and auth only through ``client.push_env()`` (``GIT_CONFIG_*``, never argv).
At most ``MAX_CLONES`` clones run per process; one more is refused with 503. Git LFS objects and submodules
are not fetched (pointers / gitlinks stay as they are).

Failures are ``AppError``: 409 ``repo_empty`` / ``repo_too_big`` (nothing stored), 503 ``unavailable``.
The temp directory is removed in ``finally`` and nothing reaches storage unless the bundle is complete.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from code0.errors import AppError
from code0.export.github import git_origin_for
from code0.export.service import git_env, redact, run_git
from code0.logging import get_logger
from code0.storage.base import ask_tree_key, base_bundle_key

if TYPE_CHECKING:  # pragma: no cover
    from code0.config import Settings
    from code0.export.github import GitHubClient, RepoInfo
    from code0.storage.base import Storage

log = get_logger("code0.repo.clone")

CLONE_TIMEOUT_S = 150
MAX_CLONES = 2

BUSY = "code0 is copying other repositories right now. Try again in a minute."
COPY_FAILED = "code0 couldn't copy the repository. Try again in a minute."
EMPTY = "This repository is empty — there is nothing to change yet."

_BRANCH_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_slots = threading.BoundedSemaphore(MAX_CLONES)


def too_big(max_mb: int) -> AppError:
    return AppError("conflict", f"This repository is too big for code0 (over {max_mb} MB).",
                    detail={"reason": "repo_too_big", "max_mb": max_mb})


def empty() -> AppError:
    return AppError("conflict", EMPTY, detail={"reason": "repo_empty"})


@dataclass(frozen=True)
class CloneResult:
    base_branch: str
    base_sha: str
    size_bytes: int


@dataclass(frozen=True)
class TreeResult:
    base_branch: str
    base_sha: str
    size_bytes: int
    reused: bool


def _git(argv: list[str], cwd: Path, env: dict[str, str], deadline: float):
    left = deadline - time.monotonic()
    if left <= 0:
        raise subprocess.TimeoutExpired(argv, 0)
    return run_git(argv, cwd=cwd, env=env, timeout=left)


def clone_to_bundle(client: GitHubClient, repo: RepoInfo, build_id: str, storage: Storage,
                    settings: Settings) -> CloneResult:
    """Clone ``repo``'s default branch with ``client``'s token and store it as ``builds/<id>/base.bundle``."""
    if not _slots.acquire(blocking=False):
        log.info("repo_clone_busy", extra={"build_id": build_id})
        raise AppError("unavailable", BUSY, status=503, detail={"reason": "clone_busy"})
    work = settings.data_path / "tmp" / f"clone-{build_id}"
    try:
        if not repo.clone_url.startswith(git_origin_for(settings.github_api_url)):
            # a token is only ever sent to the configured GitHub's git host
            log.error("repo_clone_origin_refused", extra={"build_id": build_id})
            raise AppError("unavailable", COPY_FAILED, status=503, detail={"reason": "clone_failed"})
        branch = repo.default_branch
        if not _BRANCH_RE.match(branch or ""):
            raise AppError("unavailable", COPY_FAILED, status=503, detail={"reason": "clone_failed"})
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        return _clone(client, repo, branch, build_id, storage, settings, work)
    finally:
        shutil.rmtree(work, ignore_errors=True)
        _slots.release()


def _clone(client: GitHubClient, repo: RepoInfo, branch: str, build_id: str, storage: Storage,
           settings: Settings, work: Path) -> CloneResult:
    started = time.monotonic()
    deadline = started + CLONE_TIMEOUT_S
    env = git_env(work, client.push_env())
    bare = work / "repo.git"

    def failed(why: str, out: subprocess.CompletedProcess | None = None) -> AppError:
        log.warning("repo_clone_failed", extra={
            "build_id": build_id, "why": why,
            "output": redact((out.stderr if out is not None else "") or "", settings)})
        return AppError("unavailable", COPY_FAILED, status=503, detail={"reason": "clone_failed"})

    try:
        out = _git(["git", "clone", "--bare", "--single-branch", "--branch", branch, "--no-tags", "--quiet",
                    "--", repo.clone_url, str(bare)], work, env, deadline)
        if out.returncode != 0:
            raise failed("clone", out)
        rev = _git(["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}^{{commit}}"],
                   bare, env, deadline)
        sha = rev.stdout.strip()
        if rev.returncode != 0 or not _SHA_RE.match(sha):
            raise empty()
        bundle = work / "base.bundle"
        out = _git(["git", "bundle", "create", str(bundle), f"refs/heads/{branch}"], bare, env, deadline)
        if out.returncode != 0 or not bundle.is_file():
            raise failed("bundle", out)
        size = bundle.stat().st_size
        if size > settings.repo_max_mb * 1024 * 1024:
            raise too_big(settings.repo_max_mb)
        try:
            storage.put_file(base_bundle_key(build_id), bundle)
        except OSError:
            log.error("repo_clone_store_failed", extra={"build_id": build_id}, exc_info=True)
            raise AppError("unavailable", COPY_FAILED, status=503,
                           detail={"reason": "clone_failed"}) from None
    except subprocess.TimeoutExpired:
        raise failed("timeout") from None
    log.info("repo_cloned", extra={"build_id": build_id, "repo": repo.full_name, "branch": branch,
                                   "bytes": size, "duration_s": round(time.monotonic() - started, 2)})
    return CloneResult(base_branch=branch, base_sha=sha, size_bytes=size)


SNAPSHOT_TIMEOUT_S = 90      # Round 2 R4: ls-remote + depth-1 clone + archive of a code question's snapshot


def snapshot_tree(client: GitHubClient, repo: RepoInfo, ask_id: str, storage: Storage, settings: Settings, *,
                  reuse_from: Callable[[str], str | None] | None = None) -> TreeResult:
    """A code question's snapshot (spec/architecture.md → "Code questions", step 3): ``asks/<ask_id>/tree.tar.gz`` =
    the default branch's files at its head, no history, no ``.git``.

    ``git ls-remote`` gives the head sha; ``reuse_from(sha)`` (the service looks for a question of the same team,
    repo and head made in the last 24 h) may name an earlier question whose tree is then copied server-side (no
    clone). Otherwise ``git clone --depth 1 --single-branch --branch <default> --no-tags`` (the same scrubbed git
    env, the token only in ``http.<origin>.extraHeader`` through ``client.push_env()``, at most ``MAX_CLONES`` at
    once, ≤ 90 s) and ``git archive``. The temp dir is removed in ``finally``; nothing is stored unless the archive
    is complete and within ``CODE0_REPO_MAX_MB``."""
    key = ask_tree_key(ask_id)
    if not repo.clone_url.startswith(git_origin_for(settings.github_api_url)):
        log.error("repo_clone_origin_refused", extra={"ask_id": ask_id})
        raise AppError("unavailable", COPY_FAILED, status=503, detail={"reason": "clone_failed"})
    branch = repo.default_branch
    if not _BRANCH_RE.match(branch or ""):
        raise AppError("unavailable", COPY_FAILED, status=503, detail={"reason": "clone_failed"})
    work = settings.data_path / "tmp" / f"ask-{ask_id}"
    started = time.monotonic()
    deadline = started + SNAPSHOT_TIMEOUT_S
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    env = git_env(work, client.push_env())

    def failed(why: str, out: subprocess.CompletedProcess | None = None) -> AppError:
        log.warning("snapshot_failed", extra={
            "ask_id": ask_id, "why": why, "output": redact((out.stderr if out is not None else "") or "", settings)})
        return AppError("unavailable", COPY_FAILED, status=503, detail={"reason": "clone_failed"})

    try:
        try:
            # protocol v0: one cheap GET of the ref advertisement (v2 would POST a ``git-upload-pack`` ls-refs)
            ls = _git(["git", "-c", "protocol.version=0", "ls-remote", "--", repo.clone_url,
                       f"refs/heads/{branch}"], work, env, deadline)
            if ls.returncode != 0:
                raise failed("ls-remote", ls)
            head = ls.stdout.split("\t", 1)[0].strip() if ls.stdout.strip() else ""
            if not _SHA_RE.match(head):
                raise empty()
            source = reuse_from(head) if reuse_from is not None else None
            if source is not None:
                src_key = ask_tree_key(source)
                copy = getattr(storage, "copy", None)
                if callable(copy) and copy(src_key, key):
                    size = _stored_size(storage, key, work)
                    log.info("snapshot_reused", extra={"ask_id": ask_id, "from": source, "repo": repo.full_name})
                    return TreeResult(base_branch=branch, base_sha=head, size_bytes=size, reused=True)
            if not _slots.acquire(blocking=False):
                log.info("repo_clone_busy", extra={"ask_id": ask_id})
                raise AppError("unavailable", BUSY, status=503, detail={"reason": "clone_busy"})
            try:
                return _snapshot_clone(repo, branch, ask_id, key, storage, settings, work, env, deadline, failed)
            finally:
                _slots.release()
        except subprocess.TimeoutExpired:
            raise failed("timeout") from None
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _stored_size(storage: Storage, key: str, work: Path) -> int:
    data = storage.get_bytes(key)
    return len(data) if data is not None else 0


def _snapshot_clone(repo: RepoInfo, branch: str, ask_id: str, key: str, storage: Storage, settings: Settings,
                    work: Path, env: dict[str, str], deadline: float, failed) -> TreeResult:
    started = time.monotonic()
    out = _git(["git", "clone", "--depth", "1", "--single-branch", "--branch", branch, "--no-tags", "--quiet",
                "--", repo.clone_url, "repo"], work, env, deadline)
    if out.returncode != 0:
        raise failed("clone", out)
    checkout = work / "repo"
    rev = _git(["git", "rev-parse", "--verify", "--quiet", "HEAD^{commit}"], checkout, env, deadline)
    sha = rev.stdout.strip()
    if rev.returncode != 0 or not _SHA_RE.match(sha):
        raise empty()
    archive = work / "tree.tar.gz"
    out = _git(["git", "archive", "--format=tar.gz", "-o", str(archive), "HEAD"], checkout, env, deadline)
    if out.returncode != 0 or not archive.is_file():
        raise failed("archive", out)
    size = archive.stat().st_size
    if size > settings.repo_max_mb * 1024 * 1024:
        raise too_big(settings.repo_max_mb)
    try:
        storage.put_file(key, archive)
    except OSError:
        log.error("snapshot_store_failed", extra={"ask_id": ask_id}, exc_info=True)
        raise AppError("unavailable", COPY_FAILED, status=503, detail={"reason": "clone_failed"}) from None
    log.info("snapshot_cloned", extra={"ask_id": ask_id, "repo": repo.full_name, "branch": branch, "bytes": size,
                                       "duration_s": round(time.monotonic() - started, 2)})
    return TreeResult(base_branch=branch, base_sha=sha, size_bytes=size, reused=False)


def discard_tree(storage: Storage, ask_id: str) -> None:
    """Best effort: remove ``asks/<id>/tree.tar.gz`` (a later step of the call failed, or the prune)."""
    try:
        key = ask_tree_key(ask_id)
        delete = getattr(storage, "delete", None)
        if callable(delete):
            delete(key)
            return
        path = getattr(storage, "_path", None)
        if callable(path):
            path(key).unlink(missing_ok=True)
    except Exception:  # noqa: BLE001 — cleanup never masks the real error
        log.warning("snapshot_discard_failed", extra={"ask_id": ask_id}, exc_info=True)


def discard(storage: Storage, build_id: str) -> None:
    """Best effort: remove ``builds/<id>/base.bundle`` after a later step of the request failed."""
    key = base_bundle_key(build_id)
    try:
        delete = getattr(storage, "delete", None)
        if callable(delete):
            delete(key)
            return
        path = getattr(storage, "_path", None)
        if callable(path):
            path(key).unlink(missing_ok=True)
    except Exception:  # noqa: BLE001 — cleanup never masks the real error
        log.warning("repo_clone_discard_failed", extra={"build_id": build_id}, exc_info=True)


__all__ = ["CloneResult", "TreeResult", "clone_to_bundle", "snapshot_tree", "discard_tree", "discard", "too_big", "empty", "BUSY", "COPY_FAILED", "EMPTY"]
