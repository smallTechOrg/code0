"""The CI / preview watcher for an opened pull request (R3-G; spec/architecture.md → "CI and preview watcher").

``sweep(budget_s)`` (the tick, after the outbox; locally every 30 s) takes the changes with ``watch_until``
still in the future and ``next_watch_at`` due, oldest first. A change is *claimed* with a lease (``next_watch_at``
pushed out, conditional on it still being due) so two sweeps never read the same change at once.

Per change, for the pushed sha, as the acting user with ``github:code.write`` — the one scope that carries
``checks: read``, ``statuses: read`` **and** ``deployments: read`` (``github:read`` has no deployments; the
watcher reads nothing else and writes only the pull request's body):

- ``GET /repos/{full}/commits/{sha}/check-runs`` and ``…/status`` → ``ci {total, success, pending, failed,
  updated_at}``;
- ``GET /repos/{full}/deployments?sha={sha}`` and, for the newest non-production ones (≤ 5), their statuses →
  the preview URL: the newest deployment whose environment does not match ``(?i)prod`` and that is not
  ``production_environment``, with a ``success`` status → ``environment_url`` else ``target_url``; else a
  commit status whose context matches ``(?i)(preview|deploy|vercel|netlify|render|staging|pages)`` and whose
  state is ``success`` → ``target_url``; only ``https://`` URLs count;
- when ``ci`` or the preview changed: re-render the body and ``PATCH …/pulls/{n}`` with the body only.

The last run is the one whose next try would fall at or after ``watch_until``: it also settles the body's
"didn't report a preview deploy" line; after that ``next_watch_at`` is null and a change makes no more GitHub
calls. A borrow that fails stops the watch (``watch_note``). The watcher never touches the pull request's
draft state, title, branch or state, and never merges.
"""

from __future__ import annotations

import re
import time
from datetime import timedelta
from typing import Any

from sqlalchemy import select, update

from code0.config import get_settings
from code0.db.engine import session_scope
from code0.db.models import RepoChange, User, utcnow
from code0.export.github import GitHubClient, GitHubError
from code0.github import access
from code0.github.exchange import SCOPE_CODE_WRITE, GitHubAccessError, access_error
from code0.logging import get_logger
from code0.repo import prbody

log = get_logger("code0.repo.watch")

INTERVAL_S = 60
LEASE_S = 180
BATCH = 20
DEPLOYMENTS_MAX = 5
STOPPED_ACCESS = "code0 stopped checking CI: GitHub access ran out."
STOPPED_GONE = "code0 stopped checking CI: the pull request or the repository wasn't found."

_PROD = re.compile(r"(?i)prod")
_PREVIEW_CONTEXT = re.compile(r"(?i)(preview|deploy|vercel|netlify|render|staging|pages)")
_OK_CONCLUSIONS = ("success", "neutral", "skipped")


def sweep(budget_s: float) -> int:
    """Watch every due change within ``budget_s`` → how many were looked at."""
    deadline = time.monotonic() + max(0.0, float(budget_s))
    now = utcnow()
    with session_scope() as s:
        ids = list(s.execute(
            select(RepoChange.build_id).where(
                RepoChange.watch_until.is_not(None), RepoChange.watch_until > now,
                RepoChange.next_watch_at.is_not(None), RepoChange.next_watch_at <= now,
                RepoChange.pr_number.is_not(None), RepoChange.pushed_sha.is_not(None))
            .order_by(RepoChange.next_watch_at).limit(BATCH)).scalars())
    done = 0
    for build_id in ids:
        if time.monotonic() >= deadline:
            break
        try:
            if _watch_one(build_id):
                done += 1
        except Exception:  # noqa: BLE001 — one change never stops the others
            log.error("watch_failed", extra={"build_id": build_id}, exc_info=True)
    return done


def _claim(build_id: str) -> dict[str, Any] | None:
    """Take the lease on a due change; its facts as a plain dict, or ``None`` (not due / taken)."""
    now = utcnow()
    with session_scope() as s:
        got = s.execute(
            update(RepoChange).where(
                RepoChange.build_id == build_id, RepoChange.watch_until > now,
                RepoChange.next_watch_at.is_not(None), RepoChange.next_watch_at <= now)
            .values(next_watch_at=now + timedelta(seconds=LEASE_S)).returning(RepoChange.build_id)
        ).first()
        if got is None:
            return None
        rc = s.get(RepoChange, build_id)
        user = s.get(User, rc.acting_user_id) if rc.acting_user_id else None
        return {"tenant": rc.tenant, "repo": rc.repo_full_name, "sha": rc.pushed_sha, "pr": rc.pr_number,
                "watch_until": rc.watch_until, "ci": rc.ci, "preview": rc.preview_url,
                "user_ok": user is not None and user.tenant == rc.tenant, "user_id": rc.acting_user_id}


def _watch_one(build_id: str) -> bool:
    facts = _claim(build_id)
    if facts is None:
        return False
    settings = get_settings()
    try:
        with session_scope() as s:
            user = s.get(User, facts["user_id"]) if facts["user_ok"] else None
            if user is None:
                raise access_error("refused")
            token = access.get_access(settings).borrow(s, user, [SCOPE_CODE_WRITE])
    except GitHubAccessError as e:
        log.info("watch_stopped", extra={"build_id": build_id, "reason": e.reason})
        _stop(build_id, STOPPED_ACCESS)
        return True
    client = access.client_for(token, settings)
    try:
        ci, preview = _read(client, facts)
        changed = (ci != _plain_ci(facts["ci"])) or preview != facts["preview"]
        last = utcnow() + timedelta(seconds=INTERVAL_S) >= facts["watch_until"]
        if changed or last:
            _update(client, build_id, facts, ci, preview, last)
        else:
            _schedule(build_id, last=False)
            return True
        _schedule(build_id, last=last)
        return True
    except GitHubError as e:
        if e.code == "not_found":
            _stop(build_id, STOPPED_GONE)
        elif e.code == "unauthorized":
            _stop(build_id, STOPPED_ACCESS)
        else:
            log.info("watch_retry", extra={"build_id": build_id, "code": e.code})
            _schedule(build_id, last=False)
        return True
    finally:
        close = getattr(client, "close", None)
        if close is not None:
            close()


# ---- reading CI --------------------------------------------------------------------------------------------


def _plain_ci(ci: Any) -> dict[str, int] | None:
    if not isinstance(ci, dict) or not isinstance(ci.get("total"), int):
        return None
    return {k: int(ci.get(k) or 0) for k in ("total", "success", "pending", "failed")}


def _read(client: GitHubClient, facts: dict[str, Any]) -> tuple[dict[str, int] | None, str | None]:
    repo, sha = facts["repo"], facts["sha"]
    runs = client.check_runs(repo, sha)
    statuses = client.commit_statuses(repo, sha)
    deployments = client.deployments(repo, sha)
    ci = {"total": 0, "success": 0, "pending": 0, "failed": 0}
    for run in runs:
        ci["total"] += 1
        if run.get("status") != "completed":
            ci["pending"] += 1
        elif run.get("conclusion") in _OK_CONCLUSIONS:
            ci["success"] += 1
        else:
            ci["failed"] += 1
    for st in statuses:
        ci["total"] += 1
        state = st.get("state")
        if state == "success":
            ci["success"] += 1
        elif state in ("failure", "error"):
            ci["failed"] += 1
        else:
            ci["pending"] += 1
    return (ci if ci["total"] else None), _preview(client, repo, deployments, statuses)


def _preview(client: GitHubClient, repo: str, deployments: list[dict[str, Any]],
             statuses: list[dict[str, Any]]) -> str | None:
    candidates = [d for d in deployments
                  if isinstance(d.get("id"), int) and not d.get("production_environment")
                  and not _PROD.search(str(d.get("environment") or ""))]
    candidates.sort(key=lambda d: d["id"], reverse=True)
    for dep in candidates[:DEPLOYMENTS_MAX]:
        for st in client.deployment_statuses(repo, dep["id"])[:1]:       # newest first
            if st.get("state") != "success":
                continue
            url = prbody.public_https_url(st.get("environment_url")) or prbody.public_https_url(st.get("target_url"))
            if url:
                return url
    for st in statuses:
        if st.get("state") == "success" and _PREVIEW_CONTEXT.search(str(st.get("context") or "")):
            url = prbody.public_https_url(st.get("target_url"))
            if url:
                return url
    return None


# ---- writing ------------------------------------------------------------------------------------------------


def _update(client: GitHubClient, build_id: str, facts: dict[str, Any], ci: dict[str, int] | None,
            preview: str | None, last: bool) -> None:
    """Store ``ci`` / ``preview_url`` (and, on the last run, close the watch) and PATCH the PR body."""
    from code0.db.models import Build

    settings = get_settings()
    now = utcnow()
    with session_scope() as s:
        build, rc = s.get(Build, build_id), s.get(RepoChange, build_id)
        if build is None or rc is None:
            return
        if ci is not None:
            rc.ci = {**ci, "updated_at": now.isoformat()}
        rc.preview_url = preview
        if last:
            rc.next_watch_at = None            # the body is rendered as "the watch is over"
        requester = s.get(User, build.created_by)
        approver = s.get(User, rc.approved_by) if rc.approved_by else None
        result = rc.result if isinstance(rc.result, dict) else {}
        changes = [(str(a), str(b)) for a, b in result.get("name_status") or []] or None
        body = prbody.render(
            rc, build, requester=(requester.name or requester.email) if requester else "a teammate",
            approver=(approver.name or approver.email) if approver else None, team=build.tenant,
            public_url=settings.public_url, changes=changes, now=now)
        s.flush()
        # the body only — never draft / state / base. Inside the transaction: a PATCH that fails rolls the
        # stored ci / preview back, so the next run notices the difference and tries again.
        client.update_pull_request(facts["repo"], int(facts["pr"]), body=body)


def _schedule(build_id: str, *, last: bool) -> None:
    with session_scope() as s:
        rc = s.get(RepoChange, build_id)
        if rc is not None:
            rc.next_watch_at = None if last else utcnow() + timedelta(seconds=INTERVAL_S)


def _stop(build_id: str, note: str) -> None:
    with session_scope() as s:
        rc = s.get(RepoChange, build_id)
        if rc is not None:
            rc.watch_until = utcnow()
            rc.next_watch_at = None
            rc.watch_note = note
