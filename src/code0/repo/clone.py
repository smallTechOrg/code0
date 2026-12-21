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
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from code0.errors import AppError
from code0.export.github import git_origin_for
from code0.export.service import git_env, redact, run_git
from code0.logging import get_logger
from code0.storage.base import base_bundle_key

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


__all__ = ["CloneResult", "clone_to_bundle", "discard", "too_big", "empty", "BUSY", "COPY_FAILED", "EMPTY"]
