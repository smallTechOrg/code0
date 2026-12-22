"""Publishing a finished change: push ``refs/heads/code0/<id>`` and open the pull request (R3-G;
spec/architecture.md → "Publishing").

``run_once(build_id, *, user_id=None, budget_s=240)`` is single-flight per build (a session-level Postgres
advisory lock on a dedicated connection held for the whole run: a second caller gets ``busy`` at once) and
idempotent (the same sha pushed twice is "up to date"; an existing pull request for the branch is reused and
its body updated), so ``/finished`` being posted again, the tick's sweep and a "Try again" click can overlap
without a second push or a second pull request.

Order of events, every refusal *before* anything reaches GitHub:

1. load the change under the build's row lock; a build that is not ``publishing`` is left alone; one that is
   cancel-requested is cancelled here and never published;
2. borrow ``github:code.write`` for the acting user (errors → ``publish_error``, the build stays
   ``publishing``);
3. fetch ``repo.bundle``, bare-clone it (fsck on, hooks off) and check it: the tip of ``code0/<id>`` equals
   ``result.head_sha`` (what ``repo-result`` recorded), is based on ``base_sha``, differs from it, has at most
   500 new commits, touches nothing under ``.github/workflows/`` or ``.code0/`` and adds no blob over 50 MB
   (a failure → ``failed publish_refused`` with the check's sentence);
4. re-read the repo (same id; not archived; the push target is neither the base nor the default branch);
5. **re-check the build under its row lock right before the push** (cancelled / cancel-requested → no push),
   then push ``<head>:refs/heads/code0/<id>`` — the refspec is built from constants only, never a forced update, no
   other ref, the token only in the git environment (never argv, URL or log);
6. re-check again (a cancel while pushing: the branch stays, no pull request, logged ``publish_cancelled``),
   open (or reuse) the pull request — a draft unless the tests passed — and finish ``publishing → succeeded``.

No merge call exists anywhere in code0 (``tests/unit/repo/test_no_merge.py``).
"""

from __future__ import annotations

import re
import shutil
import subprocess
import time
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any, Literal

from sqlalchemy import func, select

from code0 import events
from code0.builds import lifecycle
from code0.config import Settings, get_settings
from code0.db.engine import get_engine, session_scope
from code0.db.models import (
    Build,
    BuildKind,
    BuildStatus,
    Event,
    EventKind,
    FailureKind,
    RepoChange,
    Stage,
    User,
    utcnow,
)
from code0.export.github import GitHubClient, GitHubError, git_origin_for
from code0.export.service import git_env, redact, run_git
from code0.github import access
from code0.github.exchange import SCOPE_CODE_WRITE, BorrowedToken, GitHubAccessError, access_error
from code0.logging import get_logger
from code0.repo import prbody
from code0.storage import get_storage
from code0.storage.base import bundle_key

log = get_logger("code0.repo.publish")

LOCK_PREFIX = "code0.publish:"
WATCH_MINUTES = 30
BACKOFF_MIN = (1, 2, 5, 10, 30)
RETRY_EVERY_MIN = 60
RETRY_WINDOW = timedelta(hours=24)
MAX_COMMITS = 500
MAX_BLOB_BYTES = 50 * 1024 * 1024
TITLE_SUMMARY_MAX = 70
GIT_STEP_TIMEOUT_S = 120.0
SWEEP_BATCH = 20

_BUILD_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_RAW_RE = re.compile(r"^:(\d{6}) (\d{6}) ([0-9a-f]{40}) ([0-9a-f]{40}) ([A-Z])\d*$")
ZEROS = "0" * 40

NOTHING = "Nothing to publish."
NO_WORKFLOWS = "code0 changed the repo's CI workflow files, which it never pushes."
NO_SYMLINKS = "code0 changed a symbolic link at or under .github or .code0, which it never pushes."
NO_CODE0_PATHS = "code0 changed files under .code0/, which it never pushes."
NOT_BASED = "The work isn't based on the repository's branch the plan was written for."
UNCHANGED = "The change contains no new commits."
TOO_MANY = f"The change has more than {MAX_COMMITS} commits."
TOO_BIG = "A file in this change is over 50 MB, which code0 never pushes."
MISMATCH = "The saved work doesn't match the result code0 recorded for it."
UNREADABLE = "code0 couldn't read the saved work of this change."
SAME_BRANCH = "code0 never pushes to the repository's own branch."
RENAMED = "The repository was renamed or replaced on GitHub."
ARCHIVED = "This repository is archived on GitHub."
EXISTS = "A branch code0/{id} already exists on GitHub with other work."
UNAVAILABLE = "GitHub is unavailable, try again."
TOO_SLOW = "Publishing took too long. Try again."
PUSH_FAILED = "code0 couldn't push the branch. Try again."
PUSH_REFUSED = "GitHub refused the push. Check that code0 may write to this repository, then try again."
PR_FAILED = "GitHub didn't open the pull request. Try again."
BAD_BASE = "The base branch {base} no longer exists on GitHub."
INTERNAL = "code0 couldn't publish this change. Try again."
CANCELLED = "This change was cancelled."


@dataclass(frozen=True)
class PublishOutcome:
    status: Literal["opened", "error", "refused", "busy", "cancelled"]
    message: str | None = None


class _Refused(Exception):
    """A check failed before anything was pushed: the build fails ``publish_refused``."""


class _Retry(Exception):
    """A problem that may pass: ``publish_error``, the build stays ``publishing``."""


class _Cancelled(Exception):
    """The build was cancelled (or asked to be) — nothing more is pushed or opened."""


@dataclass
class _Snap:
    build_id: str
    tenant: str
    repo_full_name: str
    repo_id: int
    base_branch: str
    base_sha: str
    branch: str
    head_sha: str
    summary: str
    tests_status: str
    acting_user_id: Any
    title: str


# ---- single-flight --------------------------------------------------------------------------------------


def _lock_key(build_id: str):
    return func.hashtext(f"{LOCK_PREFIX}{build_id}")


def _try_lock(build_id: str):
    """A dedicated autocommit connection holding the advisory lock, or ``None`` when another run has it."""
    conn = get_engine().connect().execution_options(isolation_level="AUTOCOMMIT")
    try:
        got = conn.execute(select(func.pg_try_advisory_lock(_lock_key(build_id)))).scalar_one()
    except Exception:
        conn.invalidate()
        conn.close()
        raise
    if not got:
        conn.close()
        return None
    return conn


def _unlock(conn, build_id: str) -> None:
    try:
        conn.execute(select(func.pg_advisory_unlock(_lock_key(build_id))))
    except Exception:  # noqa: BLE001 — a dead connection releases its session lock itself
        conn.invalidate()
    finally:
        conn.close()


# ---- entry points ---------------------------------------------------------------------------------------


def run_once(build_id: str, *, user_id=None, budget_s: float = 240) -> PublishOutcome:
    """Publish ``build_id`` once (module doc). Never raises: a problem is ``publish_error`` on the change (the
    build stays ``publishing``) or a ``publish_refused`` failure; the outcome says which."""
    deadline = time.monotonic() + max(1.0, float(budget_s))
    conn = _try_lock(build_id)
    if conn is None:
        log.info("publish_busy", extra={"build_id": build_id})
        return PublishOutcome("busy")
    try:
        return _run_locked(build_id, user_id, deadline)
    except Exception:  # noqa: BLE001 — publishing never raises into /finished, the tick or the API
        log.error("publish_crashed", extra={"build_id": build_id}, exc_info=True)
        try:
            _record_error(build_id, INTERNAL)
        except Exception:  # noqa: BLE001
            log.error("publish_error_not_recorded", extra={"build_id": build_id}, exc_info=True)
        return PublishOutcome("error", INTERNAL)
    finally:
        _unlock(conn, build_id)


def sweep(budget_s: float) -> int:
    """Retry the builds whose ``next_publish_at`` is due (the tick; locally every 10 s) → how many were run."""
    deadline = time.monotonic() + max(0.0, float(budget_s))
    with session_scope() as s:
        ids = list(s.execute(
            select(Build.id).join(RepoChange, RepoChange.build_id == Build.id)
            .where(Build.status == BuildStatus.publishing.value, Build.kind == BuildKind.repo_change.value,
                   RepoChange.next_publish_at.is_not(None), RepoChange.next_publish_at <= utcnow())
            .order_by(RepoChange.next_publish_at).limit(SWEEP_BATCH)).scalars())
    ran = 0
    for build_id in ids:
        left = deadline - time.monotonic()
        if left <= 1.0:
            break
        if run_once(build_id, budget_s=min(120.0, left)).status != "busy":
            ran += 1
    return ran


# ---- the run ----------------------------------------------------------------------------------------------


def _run_locked(build_id: str, user_id, deadline: float) -> PublishOutcome:
    settings = get_settings()
    snap = _load(build_id)
    if isinstance(snap, PublishOutcome):
        return snap
    work = settings.data_path / "tmp" / f"publish-{build_id}"
    client: GitHubClient | None = None
    try:
        try:
            _static_checks(snap)
            token = _borrow(snap, user_id)
            client = access.client_for(token, settings)
            shutil.rmtree(work, ignore_errors=True)
            work.mkdir(parents=True)
            repo, changes = _check_bundle(snap, work, deadline)
            info = _check_repo(client, snap, settings)
            _save_refinements(snap, changes)
            _push(client, token, repo, work, snap, info.clone_url, settings, deadline)
            _still_publishing(snap.build_id, after_push=True)
            pr = _open_pull_request(client, snap, info.owner, deadline)
            return _finish(snap, pr)
        except _Refused as e:
            return _refuse(snap.build_id, str(e))
        except _Retry as e:
            return _record_error(snap.build_id, str(e))
        except _Cancelled:
            return PublishOutcome("cancelled", CANCELLED)
        except GitHubAccessError as e:
            return _record_error(snap.build_id, e.message, needs_someone=e.reason == "no_delegation")
    finally:
        close = getattr(client, "close", None)
        if close is not None:
            try:
                close()
            except Exception:  # noqa: BLE001
                pass
        shutil.rmtree(work, ignore_errors=True)


def _load(build_id: str) -> _Snap | PublishOutcome:
    """The change as a plain snapshot, read under the build's row lock. A build that is not ``publishing`` is
    left alone (an already published one answers ``opened``); a cancel-requested one is cancelled here."""
    with session_scope() as s:
        build = lifecycle.lock_build(s, build_id)
        rc = s.get(RepoChange, build_id) if build is not None else None
        if build is None or rc is None or build.kind != BuildKind.repo_change.value:
            return PublishOutcome("error", NOTHING)
        if build.status == BuildStatus.succeeded:
            return PublishOutcome("opened")
        if build.status == BuildStatus.cancelled:
            return PublishOutcome("cancelled", CANCELLED)
        if build.status != BuildStatus.publishing:
            return PublishOutcome("error", NOTHING)
        if build.cancel_requested:
            lifecycle.finish(s, build, BuildStatus.cancelled,
                             by_name=lifecycle.cancel_requested_by(s, build.id))
            log.info("publish_cancelled", extra={"build_id": build_id, "phase": "before"})
            return PublishOutcome("cancelled", CANCELLED)
        result = rc.result if isinstance(rc.result, dict) else {}
        tests = result.get("tests") if isinstance(result.get("tests"), dict) else {}
        plan = rc.plan if isinstance(rc.plan, dict) else {}
        return _Snap(
            build_id=build.id, tenant=build.tenant, repo_full_name=rc.repo_full_name, repo_id=rc.repo_id,
            base_branch=rc.base_branch, base_sha=str(rc.base_sha or ""), branch=rc.branch,
            head_sha=str(result.get("head_sha") or "").lower(),
            summary=str(plan.get("summary") or result.get("summary") or build.title or "").strip(),
            tests_status=str(tests.get("status") or "none"), acting_user_id=rc.acting_user_id,
            title=build.title or "")


def _static_checks(snap: _Snap) -> None:
    """Checks that need nothing from GitHub. The push target is built from constants only."""
    if not _BUILD_ID_RE.match(snap.build_id) or snap.branch != f"code0/{snap.build_id}":
        raise _Refused(SAME_BRANCH)
    if snap.base_branch == snap.branch or f"refs/heads/{snap.base_branch}" == _dest(snap):
        raise _Refused(SAME_BRANCH)
    if not _SHA_RE.match(snap.head_sha):
        raise _Refused(MISMATCH)
    if not _SHA_RE.match(snap.base_sha):
        raise _Refused(NOT_BASED)


def _dest(snap: _Snap) -> str:
    return f"refs/heads/code0/{snap.build_id}"


# ---- credentials ------------------------------------------------------------------------------------------


def _borrow(snap: _Snap, user_id) -> BorrowedToken:
    """``github:code.write`` for the clicker (``user_id``, who then becomes the acting user) or the acting
    user; the user must belong to the build's tenant."""
    uid = user_id or snap.acting_user_id
    with session_scope() as s:
        user = s.get(User, uid) if uid is not None else None
        if user is None or user.tenant != snap.tenant:
            raise access_error("refused")
        token = access.get_access().borrow(s, user, [SCOPE_CODE_WRITE])
        if user_id is not None and user_id != snap.acting_user_id:
            rc = s.get(RepoChange, snap.build_id)
            if rc is not None:
                rc.acting_user_id = user.id
    return token


# ---- the saved work ---------------------------------------------------------------------------------------


def _left(deadline: float, cap: float = GIT_STEP_TIMEOUT_S) -> float:
    left = deadline - time.monotonic()
    if left <= 0.5:
        raise _Retry(TOO_SLOW)
    return min(cap, left)


def _git(argv: list[str], cwd: Path, env: dict[str, str], deadline: float) -> subprocess.CompletedProcess:
    try:
        return run_git(argv, cwd=cwd, env=env, timeout=_left(deadline))
    except subprocess.TimeoutExpired:
        raise _Retry(TOO_SLOW) from None


def _check_bundle(snap: _Snap, work: Path, deadline: float) -> tuple[Path, list[tuple[str, str]]]:
    """Fetch and clone ``repo.bundle`` and run every pre-push check → ``(bare repo, [(status, path)])``."""
    bundle = work / "repo.bundle"
    if not get_storage().get_file(bundle_key(snap.build_id), bundle):
        raise _Refused(UNREADABLE)
    env = git_env(work)
    repo = work / "repo.git"
    out = _git(["git", "clone", "--bare", "--quiet", "--no-hardlinks", "--", str(bundle), str(repo)],
               work, env, deadline)
    if out.returncode != 0:
        log.warning("publish_bundle_unreadable", extra={"build_id": snap.build_id,
                                                        "output": redact(out.stderr)})
        raise _Refused(UNREADABLE)
    tip = _git(["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{snap.branch}^{{commit}}"],
               repo, env, deadline).stdout.strip().lower()
    if tip != snap.head_sha:         # the sha pushed must be the tip in the bundle AND the recorded head
        raise _Refused(MISMATCH)
    base, head = snap.base_sha, snap.head_sha
    if head == base:
        raise _Refused(UNCHANGED)
    if _git(["git", "merge-base", "--is-ancestor", base, head], repo, env, deadline).returncode != 0:
        raise _Refused(NOT_BASED)
    count = _git(["git", "rev-list", "--count", f"{base}..{head}"], repo, env, deadline).stdout.strip()
    if not count.isdigit() or int(count) > MAX_COMMITS:
        raise _Refused(TOO_MANY)
    raw = _git(["git", "diff", "--raw", "-z", "--no-renames", "--no-abbrev", base, head], repo, env, deadline)
    if raw.returncode != 0:
        raise _Refused(UNREADABLE)
    changes, blobs, symlinks = _parse_raw(raw.stdout)
    for path in symlinks:
        low = path.lower()
        if low in (".github", ".code0") or low.startswith((".github/", ".code0/")):
            raise _Refused(NO_SYMLINKS)
    for _, path in changes:
        low = path.lower()
        if low == ".github/workflows" or low.startswith(".github/workflows/"):
            raise _Refused(NO_WORKFLOWS)
        if low == ".code0" or low.startswith(".code0/"):
            raise _Refused(NO_CODE0_PATHS)
    if any(size > MAX_BLOB_BYTES for size in _blob_sizes(repo, env, blobs, deadline)):
        raise _Refused(TOO_BIG)
    return repo, changes


def _parse_raw(text: str) -> tuple[list[tuple[str, str]], list[str], list[str]]:
    """``git diff --raw -z`` → ``([(status letter, path)], [new blob shas of added/changed regular files],
    [paths that became symlinks (mode 120000)])``."""
    parts = text.split("\0")
    changes: list[tuple[str, str]] = []
    blobs: list[str] = []
    symlinks: list[str] = []
    i = 0
    while i < len(parts) - 1:
        meta = _RAW_RE.match(parts[i])
        if not meta:
            i += 1
            continue
        path = parts[i + 1] if i + 1 < len(parts) else ""
        changes.append((meta.group(5), path))
        new_mode, new_sha = meta.group(2), meta.group(4)
        if new_mode == "120000":
            symlinks.append(path)
        if new_sha != ZEROS and new_mode != "160000":      # not a deletion, not a submodule
            blobs.append(new_sha)
        i += 2
    return changes, blobs, symlinks


def _blob_sizes(repo: Path, env: dict[str, str], shas: list[str], deadline: float) -> list[int]:
    if not shas:
        return []
    try:
        out = subprocess.run(["git", "cat-file", "--batch-check"], cwd=repo, env=env, capture_output=True,
                             text=True, input="\n".join(shas) + "\n", timeout=_left(deadline), check=False)
    except subprocess.TimeoutExpired:
        raise _Retry(TOO_SLOW) from None
    if out.returncode != 0:
        raise _Refused(UNREADABLE)
    sizes = []
    for line in out.stdout.splitlines():
        fields = line.split()
        if len(fields) == 3 and fields[2].isdigit():
            sizes.append(int(fields[2]))
    return sizes


# ---- GitHub: the repo, the push, the pull request ---------------------------------------------------------


def _check_repo(client: GitHubClient, snap: _Snap, settings: Settings):
    try:
        info = client.get_repo(snap.repo_full_name)
    except GitHubError as e:
        raise _Retry(_github_sentence(e)) from None
    if info is None or info.id != snap.repo_id:
        raise _Retry(RENAMED)
    if info.archived:
        raise _Retry(ARCHIVED)
    if f"refs/heads/{info.default_branch}" == _dest(snap):
        raise _Refused(SAME_BRANCH)
    if not info.clone_url.startswith(git_origin_for(settings.github_api_url)):
        log.error("publish_origin_refused", extra={"build_id": snap.build_id})
        raise _Retry(PUSH_FAILED)       # a token is only ever sent to the configured GitHub's git host
    return info


def _github_sentence(e: GitHubError) -> str:
    if e.code == "unavailable":
        return UNAVAILABLE
    if e.code == "unauthorized":
        return PUSH_REFUSED
    return e.message or PR_FAILED


def _save_refinements(snap: _Snap, changes: list[tuple[str, str]]) -> None:
    """Under the build's row lock right before the push: the build must still be ``publishing`` and not
    cancel-requested (else nothing is pushed). Also stores what the PR body needs: the name-status list, and
    the shots that belong to the approved plan's pages (a path the worker made up is dropped)."""
    with session_scope() as s:
        build = lifecycle.lock_build(s, snap.build_id)
        rc = s.get(RepoChange, snap.build_id)
        if build is None or rc is None or build.status != BuildStatus.publishing:
            log.info("publish_cancelled", extra={"build_id": snap.build_id, "phase": "before_push"})
            raise _Cancelled()
        if build.cancel_requested:
            lifecycle.finish(s, build, BuildStatus.cancelled,
                             by_name=lifecycle.cancel_requested_by(s, build.id))
            cancelled = True
        else:
            cancelled = False
    if cancelled:        # raised outside the transaction: the cancel must commit
        log.info("publish_cancelled", extra={"build_id": snap.build_id, "phase": "before_push"})
        raise _Cancelled()
    with session_scope() as s:
        build = lifecycle.lock_build(s, snap.build_id)
        rc = s.get(RepoChange, snap.build_id)
        result = dict(rc.result) if isinstance(rc.result, dict) else {}
        keep = {(r["path"], r["before"], r["after"]) for r in prbody.screenshot_rows(rc)}
        shots = [p for p in result.get("shots") or [] if isinstance(p, dict)
                 and (p.get("path"), str(p.get("before_key") or "").rsplit("/", 1)[-1],
                      str(p.get("after_key") or "").rsplit("/", 1)[-1]) in keep]
        if len(shots) != len(result.get("shots") or []) and not result.get("shots_note"):
            result["shots_note"] = "Some screenshots didn't match the approved plan's pages and were left out."
        result["shots"] = shots
        result["name_status"] = [[st, path] for st, path in changes[:500]]
        rc.result = result


def _push(client: GitHubClient, token: BorrowedToken, repo: Path, work: Path, snap: _Snap, clone_url: str,
          settings: Settings, deadline: float) -> None:
    dest = _dest(snap)
    assert dest == f"refs/heads/code0/{snap.build_id}"
    assert dest != f"refs/heads/{snap.base_branch}"
    argv = ["git", "push", "--porcelain", "--no-verify", clone_url, f"{snap.head_sha}:{dest}"]
    try:
        out = run_git(argv, cwd=repo, env=git_env(work, client.push_env()), timeout=_left(deadline))
    except subprocess.TimeoutExpired:
        raise _Retry(TOO_SLOW) from None
    if out.returncode == 0:
        log.info("publish_pushed", extra={"build_id": snap.build_id, "repo": snap.repo_full_name})
        return
    text = f"{out.stdout}\n{out.stderr}"
    low = text.lower()
    log.warning("publish_push_failed", extra={"build_id": snap.build_id, "returncode": out.returncode,
                                              "output": redact(text, settings, token.token)})
    if "[rejected]" in low or "non-fast-forward" in low or "fetch first" in low or "already exists" in low:
        raise _Retry(EXISTS.format(id=snap.build_id))
    if "authentication failed" in low or "could not read username" in low or " 401" in low \
            or " 403" in low or "permission" in low or "remote rejected" in low:
        raise _Retry(PUSH_REFUSED)
    if re.search(r"(?i)(returned error:\s*5\d\d|could not resolve|failed to connect|connection (timed out|refused|reset)"
                 r"|timed out)", text):
        raise _Retry(UNAVAILABLE)
    raise _Retry(PUSH_FAILED)


def _still_publishing(build_id: str, *, after_push: bool = False) -> None:
    """The build must still be ``publishing`` and not cancel-requested; else ``_Cancelled`` (the pushed branch
    stays on GitHub, no pull request is opened)."""
    with session_scope() as s:
        build = lifecycle.lock_build(s, build_id)
        if build is None or build.status != BuildStatus.publishing:
            log.info("publish_cancelled", extra={"build_id": build_id, "phase": "after_push" if after_push
                                                 else "check"})
            raise _Cancelled()
        cancelled = bool(build.cancel_requested)
        if cancelled:
            lifecycle.finish(s, build, BuildStatus.cancelled,
                             by_name=lifecycle.cancel_requested_by(s, build.id))
    if cancelled:        # raised outside the transaction: the cancel must commit
        log.info("publish_cancelled", extra={"build_id": build_id, "phase": "after_push"})
        raise _Cancelled()


def _title(snap: _Snap) -> str:
    summary = " ".join(snap.summary.split())
    if len(summary) > TITLE_SUMMARY_MAX:
        summary = summary[: TITLE_SUMMARY_MAX - 1].rstrip() + "…"
    return f"code0: {summary or 'a change'}"


def _render_body(build_id: str) -> str:
    """The PR body from the stored change (fresh read; the plan, the result with its refined shots)."""
    settings = get_settings()
    with session_scope() as s:
        build, rc = s.get(Build, build_id), s.get(RepoChange, build_id)
        requester = s.get(User, build.created_by)
        approver = s.get(User, rc.approved_by) if rc.approved_by else None
        result = rc.result if isinstance(rc.result, dict) else {}
        changes = [(str(a), str(b)) for a, b in result.get("name_status") or []] or None
        return prbody.render(
            rc, build, requester=(requester.name or requester.email) if requester else "a teammate",
            approver=(approver.name or approver.email) if approver else None, team=build.tenant,
            public_url=settings.public_url, changes=changes)


def _open_pull_request(client: GitHubClient, snap: _Snap, owner: str, deadline: float):
    _left(deadline)
    body = _render_body(snap.build_id)
    head_ref = f"code0/{snap.build_id}"
    try:
        pr = client.find_pull_request(snap.repo_full_name, head=f"{owner}:{head_ref}")
        if pr is not None:
            return client.update_pull_request(snap.repo_full_name, pr.number, body=body)
        try:
            return client.create_pull_request(
                snap.repo_full_name, title=_title(snap), head=head_ref, base=snap.base_branch, body=body,
                draft=snap.tests_status != "passed")
        except GitHubError as e:
            if e.code != "pr_exists":
                raise
            pr = client.find_pull_request(snap.repo_full_name, head=f"{owner}:{head_ref}")
            if pr is None:
                raise
            return client.update_pull_request(snap.repo_full_name, pr.number, body=body)
    except GitHubError as e:
        if e.code == "bad_base":
            raise _Retry(BAD_BASE.format(base=snap.base_branch)) from None
        raise _Retry(_github_sentence(e) if e.code in ("unavailable", "unauthorized") else PR_FAILED) from None


def _finish(snap: _Snap, pr) -> PublishOutcome:
    if not str(pr.html_url).startswith(("https://", "http://")):
        raise _Retry(PR_FAILED)
    with session_scope() as s:
        build = lifecycle.lock_build(s, snap.build_id)
        rc = s.get(RepoChange, snap.build_id)
        if build is None or rc is None:
            return PublishOutcome("cancelled", CANCELLED)
        if build.status != BuildStatus.publishing or build.cancel_requested:
            # the cancel landed after the pull request was opened: record it (the person must be able to find
            # and close it), never publish further
            rc.pushed_sha = snap.head_sha
            rc.pr_number, rc.pr_url, rc.pr_draft = int(pr.number), str(pr.html_url), bool(pr.draft)
            rc.next_publish_at = None
            if build.status == BuildStatus.publishing:
                lifecycle.finish(s, build, BuildStatus.cancelled,
                                 by_name=lifecycle.cancel_requested_by(s, build.id))
            events.append(s, build.id, EventKind.note,
                          f"Pull request #{pr.number} was opened before the cancel landed — close it on GitHub "
                          "if unwanted.", {"url": rc.pr_url, "number": rc.pr_number})
            log.info("publish_cancelled", extra={"build_id": snap.build_id, "phase": "after_pr"})
            return PublishOutcome("cancelled", CANCELLED)
        now = utcnow()
        rc.pushed_sha = snap.head_sha
        rc.pr_number, rc.pr_url, rc.pr_draft = int(pr.number), str(pr.html_url), bool(pr.draft)
        rc.publish_error = None
        rc.next_publish_at = None
        rc.watch_until = now + timedelta(minutes=WATCH_MINUTES)
        rc.next_watch_at = now
        rc.watch_note = None
        build.finished_at = now
        build.stage = Stage.done.value
        lifecycle.transition(s, build, BuildStatus.succeeded, title="Pull request opened")
        title = (f"Draft pull request #{pr.number} opened — tests didn't pass" if pr.draft
                 else f"Pull request #{pr.number} opened")
        events.append(s, build.id, EventKind.pr_opened, title,
                      {"url": rc.pr_url, "number": rc.pr_number, "draft": rc.pr_draft})
    log.info("publish_opened", extra={"build_id": snap.build_id, "pr": int(pr.number), "draft": bool(pr.draft)})
    return PublishOutcome("opened")


# ---- outcomes that stay or end --------------------------------------------------------------------------


def _refuse(build_id: str, sentence: str) -> PublishOutcome:
    with session_scope() as s:
        build = lifecycle.lock_build(s, build_id)
        rc = s.get(RepoChange, build_id)
        if build is None or rc is None or build.status != BuildStatus.publishing:
            return PublishOutcome("cancelled", CANCELLED)
        rc.next_publish_at = None
        rc.publish_error = sentence
        lifecycle.finish(s, build, BuildStatus.failed, failure_kind=FailureKind.publish_refused, reason=sentence)
    log.warning("publish_refused", extra={"build_id": build_id, "reason": sentence})
    return PublishOutcome("refused", sentence)


def _first_attempt(s, build: Build):
    ev = s.execute(select(Event.created_at).where(
        Event.build_id == build.id, Event.kind == EventKind.status.value,
        Event.detail["status"].astext == BuildStatus.publishing.value).order_by(Event.seq.desc()).limit(1)
    ).scalar_one_or_none()
    return ev or build.updated_at or utcnow()


def _asked_for_help(s, build_id: str) -> bool:
    return s.execute(select(Event.seq).where(
        Event.build_id == build_id, Event.kind == EventKind.needs_you.value,
        Event.detail["publish"].astext == "true").limit(1)).first() is not None


def next_delay(attempts: int) -> timedelta:
    """Backoff after ``attempts`` failed tries: 1, 2, 5, 10, 30 minutes, then every 60."""
    return timedelta(minutes=BACKOFF_MIN[attempts - 1] if 1 <= attempts <= len(BACKOFF_MIN) else RETRY_EVERY_MIN)


NEEDS_SOMEONE_TITLE = "code0 needs someone to open the pull request"


def _record_error(build_id: str, message: str, *, needs_someone: bool = False) -> PublishOutcome:
    """``publish_error`` + the next automatic try (none after 24 h of failures); the build stays ``publishing``.

    R4-B: with ``needs_someone`` (the GitHub reason ``no_delegation`` — the approver's access ran out) one
    ``needs_you`` event ``{publish: true}`` is appended per change, in this same transaction (it is the Slack
    notification that asks a person to confirm ``publish_repo_change`` or press Try again)."""
    with session_scope() as s:
        build = lifecycle.lock_build(s, build_id)
        rc = s.get(RepoChange, build_id)
        if build is None or rc is None or build.status != BuildStatus.publishing:
            return PublishOutcome("cancelled", CANCELLED)
        now = utcnow()
        rc.publish_error = message
        rc.publish_attempts = (rc.publish_attempts or 0) + 1
        rc.next_publish_at = (None if now - _first_attempt(s, build) >= RETRY_WINDOW
                              else now + next_delay(rc.publish_attempts))
        if needs_someone and not _asked_for_help(s, build_id):
            events.append(s, build_id, EventKind.needs_you, NEEDS_SOMEONE_TITLE, {"publish": True})
    log.warning("publish_error", extra={"build_id": build_id, "problem": message})
    return PublishOutcome("error", message)
