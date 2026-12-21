"""GitHub export job (spec/architecture.md → "GitHub export and download", spec/capabilities/export.md,
spec/data.md → exports).

``start_export`` (called by ``POST /api/builds/{id}/export/github`` with the build row locked) checks
the rules and inserts a ``pending`` ``exports`` row; the route then hands the id to ``submit``, which
runs ``run_export`` on a background thread (one per lineage — the partial unique index
``ux_exports_root_build_id_active`` refuses a second pending/running export). The UI polls
``GET /api/builds/{id}/exports/{export_id}``.

Rules (409 ``conflict``, plain sentences):
- (Round 2 R3) no usable GitHub access for the person who pressed Export — a ``github:code.write``
  token borrowed from Zer0 for them (``access.borrow``; ``GitHubAccessError`` → the route's 409/503,
  before any row is written);
- the build is not terminal, or has no ``repo.bundle``;
- an export of the lineage is already pending/running;
- a newer revision of the lineage is already on GitHub (compared with the lineage's ``done`` exports).

The job: clone ``builds/<id>/repo.bundle`` (bare, fsck on, hooks off) into a temp dir; the repo is
the one the lineage's earlier exports used (looked up with ``get_repo``), else a new
``<org>/<slug(title)[:40]>-<root id without "b_">`` in the token's ``github_account`` (the team's own
org; the job borrows for ``exports.created_by``: ``github:repo.create`` only to create, ``github:code.write``
for the push) (private per ``CODE0_GITHUB_PRIVATE``; on
``name_taken`` ``-2`` then ``-3``, once each); then ``git push <clone_url> <HEAD>:refs/heads/main
<HEAD>:refs/tags/code0-rev-<revision>`` — no force, so GitHub refuses anything that isn't a fast
forward. Auth comes only from ``GitHubClient.push_env()`` (``GIT_CONFIG_*`` in git's environment);
git runs with a scrubbed env, ``GIT_TERMINAL_PROMPT=0``, no credential helper, no system/global
config, no redirects, and a 10-minute budget. Whatever happens the row ends ``done`` or ``failed``
(with a plain sentence; never git output, never the token).

A ``pending``/``running`` export older than ``STALE_AFTER`` (the process died mid-export) is marked
``failed`` when the lineage is next exported, so a crash never blocks the lineage for good.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from code0.builds import code
from code0.config import Settings, get_settings
from code0.db.engine import session_scope
from code0.db.models import (
    ACTIVE_EXPORT_STATUSES,
    TERMINAL_STATUSES,
    Build,
    Export,
    ExportStatus,
    User,
    utcnow,
)
from code0.errors import AppError
from code0.github import access
from code0.github.exchange import (
    SCOPE_CODE_WRITE, SCOPE_REPO_CREATE, BorrowedToken, GitHubAccessError, access_error,
)
from code0.logging import get_logger
from code0.storage import StorageError, get_storage

from .github import (
    GitHubClient, GitHubError, git_config_env, git_config_pairs, git_origin_for,
)

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

log = get_logger("code0.export")

EXPORT_TIMEOUT_S = 600          # the whole job (spec: "Timeout 10 min")
CLONE_TIMEOUT_S = 120
STALE_AFTER = timedelta(minutes=15)
NAME_MAX = 40
NAME_SUFFIXES = ("", "-2", "-3")

PERSONAL_ACCOUNT = "code0 can only create repos in a GitHub organisation."
NOT_TERMINAL = "This build is still running — export it once it has finished."
NO_CODE = "This build has no code to export yet."
ALREADY_RUNNING = "An export of this build is already running."
NEWER_ON_GITHUB = "A newer revision is already on GitHub."
STORAGE_DOWN = "code0 couldn't read this build's code. Try again in a minute."
UNEXPECTED = "The export failed unexpectedly. Try again."
INTERRUPTED = "The export was interrupted. Try again."
PUSH_REJECTED = ("GitHub's copy has changes code0 doesn't have, so it was not overwritten. "
                 "Export to a new repo or bring those changes into code0 first.")
PUSH_REFUSED_TOKEN = "GitHub refused the token."
PUSH_UNAVAILABLE = "GitHub is unavailable, try again."
PUSH_FAILED = "The push to GitHub failed. Try again."
PUSH_TIMEOUT = "The push to GitHub took longer than 10 minutes and was stopped."

GITHUB_MESSAGES = {"unauthorized": PUSH_REFUSED_TOKEN, "unavailable": PUSH_UNAVAILABLE}


class ExportFailed(Exception):
    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


# ---- names ---------------------------------------------------------------------------------------------


def slugify(text: str | None, fallback: str = "app") -> str:
    """Lowercase ``a-z0-9`` words joined by ``-`` (no leading/trailing ``-``)."""
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return slug or fallback


def repo_base_name(title: str | None, root_build_id: str) -> str:
    """``<slug(title)[:40]>-<root id without "b_">``."""
    slug = slugify(title)[:NAME_MAX].strip("-") or "app"
    root = root_build_id[2:] if root_build_id.startswith("b_") else root_build_id
    return f"{slug}-{root}"


def tag_name(revision: int) -> str:
    return f"code0-rev-{int(revision)}"


# ---- rules + start ------------------------------------------------------------------------------------


def _lock_lineage(session: Session, root: str) -> None:
    session.execute(select(func.pg_advisory_xact_lock(func.hashtext(f"code0.export:{root}"))))


def expire_stale(session: Session, root: str | None = None) -> int:
    """Mark pending/running exports older than ``STALE_AFTER`` failed (their process is gone)."""
    stmt = (update(Export)
            .where(Export.status.in_([s.value for s in ACTIVE_EXPORT_STATUSES]),
                   Export.created_at < utcnow() - STALE_AFTER)
            .values(status=ExportStatus.failed.value, error=INTERRUPTED, finished_at=utcnow()))
    if root is not None:
        stmt = stmt.where(Export.root_build_id == root)
    return session.execute(stmt.execution_options(synchronize_session=False)).rowcount or 0


def newest_pushed_revision(session: Session, root: str) -> int | None:
    """The highest revision of the lineage with a ``done`` export, or None."""
    return session.execute(
        select(func.max(Build.revision)).select_from(Export).join(Build, Build.id == Export.build_id)
        .where(Export.root_build_id == root, Export.status == ExportStatus.done.value)).scalar()


def start_export(session: Session, build: Build, user_id: Any, settings: Settings | None = None,
                 storage=None) -> Export:
    """Check the rules and insert a ``pending`` export of ``build`` (locked by the caller). Raises
    ``AppError`` (409/503) or ``GitHubAccessError`` (no GitHub access for the user). The caller commits, then calls ``submit(export.id)``."""
    settings = settings or get_settings()
    # R3: the first rule after the tenant 404 — a token borrowed for the person pressing Export.
    # ``GitHubAccessError`` propagates (the route maps it with ``access.to_app_error``); no row yet.
    user = session.get(User, user_id)
    if user is None:
        raise access_error("refused")
    access.get_access(settings).borrow(session, user, [SCOPE_CODE_WRITE])
    if build.status not in TERMINAL_STATUSES:
        raise AppError("conflict", NOT_TERMINAL, detail={"reason": "not_terminal",
                                                         "status": build.status})
    root = build.root_build_id or build.id
    _lock_lineage(session, root)
    expire_stale(session, root)
    newest = newest_pushed_revision(session, root)
    revision = build.revision or 1
    if newest is not None and newest > revision:
        raise AppError("conflict", NEWER_ON_GITHUB,
                       detail={"reason": "newer_pushed", "pushed_revision": newest})
    storage = storage or get_storage()
    try:
        has_code = code.code_key(session, build, storage) is not None   # 5H (H2)
    except (StorageError, OSError):
        log.error("export_bundle_check_failed", extra={"build_id": build.id}, exc_info=True)
        raise AppError("unavailable", STORAGE_DOWN, status=503) from None
    if not has_code:
        raise AppError("conflict", NO_CODE, detail={"reason": "no_code"})
    row = Export(id=uuid.uuid4(), build_id=build.id, root_build_id=root,
                 status=ExportStatus.pending.value, created_by=user_id, created_at=utcnow())
    try:
        with session.begin_nested():
            session.add(row)
            session.flush()
    except IntegrityError:   # ux_exports_root_build_id_active
        raise AppError("conflict", ALREADY_RUNNING, detail={"reason": "export_running"}) from None
    log.info("export_queued", extra={"export_id": str(row.id), "build_id": build.id, "root": root,
                                     "revision": revision})
    return row


# ---- background threads --------------------------------------------------------------------------------

_threads: dict[str, threading.Thread] = {}
_threads_lock = threading.Lock()


def submit(export_id: uuid.UUID | str) -> threading.Thread:
    """Run ``run_export`` on a daemon thread (call after the row is committed)."""
    key = str(export_id)
    t = threading.Thread(target=_run_safely, args=(key,), name=f"code0-export-{key[:8]}",
                         daemon=True)
    with _threads_lock:
        _threads[key] = t
    t.start()
    return t


def _run_safely(export_id: str) -> None:
    try:
        run_export(export_id)
    except Exception:  # noqa: BLE001 — a thread must never die silently with the row running
        log.error("export_thread_failed", extra={"export_id": export_id}, exc_info=True)
    finally:
        with _threads_lock:
            _threads.pop(export_id, None)


def join_all(timeout: float = 60.0) -> bool:
    """Wait for every running export thread (tests, shutdown). True when none is left."""
    deadline = time.monotonic() + timeout
    while True:
        with _threads_lock:
            threads = list(_threads.values())
        if not threads:
            return True
        for t in threads:
            t.join(max(0.0, deadline - time.monotonic()))
        if time.monotonic() >= deadline:
            with _threads_lock:
                return not _threads


# ---- the job -------------------------------------------------------------------------------------------


@dataclass
class _Job:
    export_id: uuid.UUID
    build_id: str
    root: str
    revision: int
    title: str | None
    tenant: str = ""
    user_id: uuid.UUID | None = None


def _claim(export_id: uuid.UUID) -> _Job | None:
    with session_scope() as s:
        row = s.execute(select(Export).where(Export.id == export_id).with_for_update()).scalar_one_or_none()
        if row is None or row.status != ExportStatus.pending.value:
            return None
        build = s.get(Build, row.build_id)
        if build is None:
            return None
        row.status = ExportStatus.running.value
        return _Job(export_id=row.id, build_id=build.id, root=row.root_build_id,
                    revision=build.revision or 1, title=build.title, tenant=build.tenant,
                    user_id=row.created_by)


def _update(export_id: uuid.UUID, **values) -> None:
    with session_scope() as s:
        s.execute(update(Export).where(Export.id == export_id).values(**values)
                  .execution_options(synchronize_session=False))


def run_export(export_id: uuid.UUID | str, *, settings: Settings | None = None) -> str | None:
    """Run one export to the end. Returns the final status (None when there was nothing to run)."""
    export_id = uuid.UUID(str(export_id))
    job = _claim(export_id)
    if job is None:
        return None
    settings = settings or get_settings()
    started = time.monotonic()
    log.info("export_started", extra={"export_id": str(export_id), "build_id": job.build_id,
                                      "revision": job.revision})
    try:
        repo_name, repo_url, sha = _export(job, settings)
    except ExportFailed as exc:
        _update(export_id, status=ExportStatus.failed.value, error=exc.message, finished_at=utcnow())
        log.warning("export_failed", extra={"export_id": str(export_id), "build_id": job.build_id,
                                            "reason": exc.message,
                                            "duration_s": round(time.monotonic() - started, 2)})
        return ExportStatus.failed.value
    except Exception:  # noqa: BLE001
        _update(export_id, status=ExportStatus.failed.value, error=UNEXPECTED, finished_at=utcnow())
        log.error("export_crashed", extra={"export_id": str(export_id), "build_id": job.build_id},
                  exc_info=True)
        return ExportStatus.failed.value
    _update(export_id, status=ExportStatus.done.value, repo_full_name=repo_name, repo_url=repo_url,
            pushed_sha=sha, error=None, finished_at=utcnow())
    log.info("export_done", extra={"export_id": str(export_id), "build_id": job.build_id,
                                   "repo": repo_name, "sha": sha, "revision": job.revision,
                                   "duration_s": round(time.monotonic() - started, 2)})
    return ExportStatus.done.value


def _export(job: _Job, settings: Settings) -> tuple[str, str, str]:
    deadline = time.monotonic() + EXPORT_TIMEOUT_S
    tmp_root = settings.data_path / "tmp"
    tmp_root.mkdir(parents=True, exist_ok=True)
    work = Path(tmp_root) / f"export-{job.export_id.hex}"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    client: GitHubClient | None = None
    try:
        bundle = work / "repo.bundle"
        try:
            storage = get_storage()
            key = code.code_key_by_id(job.build_id, storage)   # 5H (H2)
            found = key is not None and storage.get_file(key, bundle)
        except (StorageError, OSError):
            log.error("export_bundle_fetch_failed", extra={"build_id": job.build_id}, exc_info=True)
            raise ExportFailed(STORAGE_DOWN) from None
        if not found:
            raise ExportFailed(NO_CODE)
        repo = work / "repo.git"
        sha = _clone(bundle, repo, work)
        bundle.unlink(missing_ok=True)

        # The forward-only rule again, now that we are about to push (a newer revision may have been
        # exported between the request and this thread).
        with session_scope() as s:
            newest = newest_pushed_revision(s, job.root)
            previous = s.execute(
                select(Export.repo_full_name).where(
                    Export.root_build_id == job.root, Export.repo_full_name.is_not(None),
                    Export.id != job.export_id)
                .order_by(Export.created_at.desc()).limit(1)).scalar()
        if newest is not None and newest > job.revision:
            raise ExportFailed(NEWER_ON_GITHUB)

        write = _borrow_for_job(job, settings, [SCOPE_CODE_WRITE])
        client = access.client_for(write, settings)
        try:
            info = _resolve_repo(client, write, settings, job, previous)
        except GitHubError as exc:
            raise ExportFailed(GITHUB_MESSAGES.get(exc.code, exc.message)) from None
        _check_clone_origin(info.clone_url, settings)
        _update(job.export_id, repo_full_name=info.full_name, repo_url=info.html_url)
        _push(client, repo, info.clone_url, sha, job.revision, work, settings,
              max(1.0, deadline - time.monotonic()), token=write.token)
        return info.full_name, info.html_url, sha
    finally:
        _close_client(client)
        shutil.rmtree(work, ignore_errors=True)


def _close_client(client: object | None) -> None:
    """Close a client the job made (``HttpGitHubClient`` holds an httpx pool); never raises."""
    close = getattr(client, "close", None)
    if close is None:
        return
    try:
        close()
    except Exception:  # noqa: BLE001 — closing must never turn a finished export into a failure
        log.warning("export_client_close_failed", exc_info=True)


def _borrow_for_job(job: _Job, settings: Settings, scopes: list[str]) -> BorrowedToken:
    """A token for ``exports.created_by`` (whose tenant must be the build's), else ``ExportFailed``."""
    try:
        with session_scope() as s:
            user = s.get(User, job.user_id) if job.user_id is not None else None
            if user is None or user.tenant != job.tenant:
                raise access_error("refused")
            return access.get_access(settings).borrow(s, user, scopes)
    except GitHubAccessError as exc:
        log.warning("export_borrow_failed", extra={"export_id": str(job.export_id),
                                                   "reason": exc.reason})
        raise ExportFailed(exc.message) from None


def _check_clone_origin(clone_url: str, settings: Settings) -> None:
    """A token is only ever sent to the configured GitHub's git host."""
    if not (clone_url or "").startswith(git_origin_for(settings.github_api_url)):
        log.error("export_clone_origin_refused", extra={"clone_url_host": clone_url[:60]})
        raise ExportFailed(PUSH_FAILED)


def _resolve_repo(client: GitHubClient, write: BorrowedToken, settings: Settings, job: _Job,
                  previous: str | None):
    org = write.account
    description = f"{(job.title or 'code0 build').strip()} — built by code0"
    if previous:
        info = client.get_repo(previous)
        if info is not None:
            return info
        # The lineage's repo is gone from GitHub: create it again under the same name.
        base = previous.partition("/")[2] or repo_base_name(job.title, job.root)
        log.info("export_repo_missing", extra={"export_id": str(job.export_id), "repo": previous})
    else:
        base = repo_base_name(job.title, job.root)
    # Creating a repo needs its own scope (``github:repo.create``), borrowed only now.
    creator = _borrow_for_job(job, settings, [SCOPE_REPO_CREATE])
    create_client = access.client_for(creator, settings)
    tried = []
    try:
        for suffix in NAME_SUFFIXES:
            name = f"{base}{suffix}"
            tried.append(name)
            try:
                info = create_client.create_repo(org, name, private=settings.github_private,
                                                 description=description)
            except GitHubError as exc:
                if exc.code == "name_taken":
                    log.info("export_name_taken", extra={"export_id": str(job.export_id),
                                                         "repo": f"{org}/{name}"})
                    continue
                if exc.code == "not_found":   # the connection is on a personal account, not an org
                    raise ExportFailed(PERSONAL_ACCOUNT) from None
                raise
            log.info("export_repo_created", extra={"export_id": str(job.export_id),
                                                   "repo": info.full_name})
            return info
    finally:
        _close_client(create_client)
    raise ExportFailed(f"The repo names {', '.join(tried)} are all taken in {org} on GitHub.")


# ---- git -----------------------------------------------------------------------------------------------

_GIT_BASE_CONFIG = [
    ("core.hooksPath", os.devnull),
    ("credential.helper", ""),
    ("core.askPass", ""),
    ("http.followRedirects", "false"),
    ("transfer.fsckObjects", "true"),
    ("protocol.allow", "never"),
    ("protocol.https.allow", "always"),
    ("protocol.http.allow", "always"),
    ("protocol.file.allow", "always"),
]


def git_env(work: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    """A scrubbed environment for git: no inherited ``GIT_*`` (no traces, no askpass), no system or
    global config, never a prompt; config only through ``GIT_CONFIG_*`` (base + ``extra``'s)."""
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(work),
           "LANG": os.environ.get("LANG", "C.UTF-8"),
           "GIT_TERMINAL_PROMPT": "0", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
           "GCM_INTERACTIVE": "never", "SSH_ASKPASS": "", "GIT_ASKPASS": ""}
    pairs = list(_GIT_BASE_CONFIG) + git_config_pairs(extra or {})
    env.update(git_config_env(pairs))
    return env


def run_git(argv: list[str], *, cwd: Path, env: dict[str, str], timeout: float
            ) -> subprocess.CompletedProcess:
    """The one place the export runs git (tests wrap it to record argv)."""
    return subprocess.run(argv, cwd=cwd, env=env, capture_output=True, text=True,
                          timeout=timeout, check=False, stdin=subprocess.DEVNULL)


# GitHub (or the network) being down, as git reports it: a 5xx HTTP status from the remote
# ("The requested URL returned error: 503"), a DNS/connect failure, or a timeout. Deliberately not a
# bare " 50" substring, which also matched e.g. "50 objects" or "Writing objects: 50%".
_UNAVAILABLE_RE = re.compile(
    r"(?i)(the requested url returned error:\s*5\d\d\b"
    r"|\bHTTP\s+5\d\d\b"
    r"|could not resolve|failed to connect|connection (?:timed out|refused|reset)"
    r"|operation timed out|timed out after)")

_AUTH_RE = re.compile(r"(authorization:\s*)\S+(\s+\S+)?", re.IGNORECASE)


def redact(text: str, settings: Settings | None = None, *tokens: str | None) -> str:
    """git output for logs: auth headers, the configured PAT and any borrowed ``tokens`` blanked,
    last 600 chars."""
    text = _AUTH_RE.sub(r"\1[redacted]", text or "")
    secrets = [t for t in tokens if t]
    if settings and settings.github_token:
        secrets.append(settings.github_token.get_secret_value())
    for secret in secrets:
        text = text.replace(secret, "[redacted]")
    return text[-600:]


def _clone(bundle: Path, repo: Path, work: Path) -> str:
    try:
        out = run_git(["git", "clone", "--bare", "--quiet", "--no-hardlinks", str(bundle), str(repo)],
                      cwd=work, env=git_env(work), timeout=CLONE_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        raise ExportFailed("Unpacking this build's code took too long.") from None
    if out.returncode != 0:
        log.warning("export_clone_failed", extra={"stderr": redact(out.stderr)})
        raise ExportFailed("This build's code snapshot could not be unpacked.")
    for ref in ("HEAD", "refs/heads/main", "refs/heads/master"):
        rev = run_git(["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], cwd=repo,
                      env=git_env(work), timeout=30)
        sha = rev.stdout.strip()
        if rev.returncode == 0 and re.fullmatch(r"[0-9a-f]{40,64}", sha):
            return sha
    raise ExportFailed("This build's code snapshot has no main branch.")


def _push(client: GitHubClient, repo: Path, clone_url: str, sha: str, revision: int, work: Path,
          settings: Settings, timeout: float, token: str | None = None) -> None:
    argv = ["git", "push", "--porcelain", "--no-verify", clone_url,
            f"{sha}:refs/heads/main", f"{sha}:refs/tags/{tag_name(revision)}"]
    try:
        out = run_git(argv, cwd=repo, env=git_env(work, client.push_env()), timeout=timeout)
    except subprocess.TimeoutExpired:
        raise ExportFailed(PUSH_TIMEOUT) from None
    if out.returncode == 0:
        return
    text = f"{out.stdout}\n{out.stderr}"
    low = text.lower()
    log.warning("export_push_failed", extra={"returncode": out.returncode,
                                             "output": redact(text, settings, token)})
    if "[rejected]" in low or "non-fast-forward" in low or "fetch first" in low \
            or "already exists" in low or "! [remote rejected]" in low:
        raise ExportFailed(PUSH_REJECTED)
    if ("authentication failed" in low or "could not read username" in low or " 401" in low
            or " 403" in low or "permission" in low):
        raise ExportFailed(PUSH_REFUSED_TOKEN)
    if _UNAVAILABLE_RE.search(text):
        raise ExportFailed(PUSH_UNAVAILABLE)
    raise ExportFailed(PUSH_FAILED)


__all__ = ["start_export", "run_export", "submit", "join_all", "expire_stale", "slugify",
           "repo_base_name", "tag_name", "git_env", "run_git", "redact", "ExportFailed",
           "NEWER_ON_GITHUB", "ALREADY_RUNNING", "PERSONAL_ACCOUNT"]
