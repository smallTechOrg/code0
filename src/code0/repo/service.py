"""Repo-change service: start, plan, approval, revision (R3-E; ``record_result`` is R3-F).

``start_change`` (``POST /api/changes``): validation → the team's Claude login → at most 5 unfinished
changes → a ``github:read`` token borrowed for the person → ``GET /repos/{repo}`` (must be in the token's
own org) → the service-side clone into ``base.bundle`` (``repo/clone.py``; inside the request) → one
transaction: the ``builds`` row (``kind repo_change``, ``queued``) + its ``repo_changes`` row + the
``queued`` event. The worker never holds a GitHub token: it receives the bundle through a storage grant.

``record_plan`` stores the plan session's result and moves ``running → awaiting_approval`` (a plan is
never approved by a timeout — only ``approve_plan`` by an editor, or a cancel / the idle sweep's cancel,
ends the wait). ``approve_plan`` / ``revise_plan`` run with the build row locked by the caller.
``describe`` is ``BuildDetail.repo_change`` (``mock_html`` is never returned, only ``plan_mock_url``).
"""

from __future__ import annotations

import re
import secrets
from typing import TYPE_CHECKING, Any

from pydantic import ValidationError
from sqlalchemy import func, select

from code0 import events
from code0.claude import policy
from code0.config import get_settings
from code0.db.models import (
    TERMINAL_STATUSES,
    Build,
    BuildKind,
    BuildStatus,
    BundleKind,
    EventKind,
    RepoChange,
    Stage,
    User,
    new_build_id,
    utcnow,
)
from code0.errors import AppError
from code0.export.github import GitHubError
from code0.github import access
from code0.github.exchange import SCOPE_CODE_WRITE, SCOPE_READ, access_error
from code0.logging import get_logger
from code0.repo import clone
from code0.repo.schema import RepoPlan, _validation_errors
from code0.storage import get_storage
from code0.timefmt import iso
from code0.usertext import strip_user_tags

if TYPE_CHECKING:  # pragma: no cover
    from sqlalchemy.orm import Session

log = get_logger("code0.repo")

REPO_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}$")
REQUEST_MIN, REQUEST_MAX = 10, 4000
REQUEST_RAW_MAX = 4 * REQUEST_MAX
FEEDBACK_MIN, FEEDBACK_MAX = 3, 2000
FEEDBACK_RAW_MAX = 4 * FEEDBACK_MAX
MAX_UNFINISHED = 5
MAX_REVISIONS = 3
TITLE_MAX = 120
NOT_FOUND_REPO = "Repo not found in your team's GitHub."
NOT_FOUND_BUILD = "Build not found."
PLAN_READY_TITLE = "The plan is ready for your approval"
MOCK_MISSING = "The mock picture was missing."


# ---- validation ---------------------------------------------------------------------------------------------


def clean_text(text: Any) -> str:
    """Person-typed text as stored and prompted: NULs dropped, line endings normalised, ``<user_text>``
    tags removed (so it can't close its own wrapper), outer whitespace trimmed; newlines inside kept."""
    text = str(text or "").replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n")
    return strip_user_tags(text).strip()


def validate_repo(raw: Any) -> str:
    if not isinstance(raw, str) or not REPO_RE.match(raw.strip()) or raw.strip().partition("/")[2] in (".", ".."):
        raise AppError("validation", "Pick a repository as owner/name.", detail={"field": "repo"})
    return raw.strip()


def _length_error(field: str, lo: int, hi: int, n: int, what: str) -> AppError:
    return AppError("validation", f"{what} in {lo}–{hi} characters.", detail={"field": field, "length": n})


def validate_request(raw: Any) -> str:
    if not isinstance(raw, str):
        raise AppError("validation", "Describe the change you want.", detail={"field": "request"})
    if len(raw) > REQUEST_RAW_MAX:      # before any cleaning: the tag strip stays bounded
        raise _length_error("request", REQUEST_MIN, REQUEST_MAX, len(raw), "Describe the change")
    request = clean_text(raw)
    if not REQUEST_MIN <= len(request) <= REQUEST_MAX:
        raise _length_error("request", REQUEST_MIN, REQUEST_MAX, len(request), "Describe the change")
    return request


def validate_feedback(raw: Any) -> str:
    if not isinstance(raw, str):
        raise AppError("validation", "Say what should change in the plan.", detail={"field": "feedback"})
    if len(raw) > FEEDBACK_RAW_MAX:
        raise _length_error("feedback", FEEDBACK_MIN, FEEDBACK_MAX, len(raw), "Write your feedback")
    text = clean_text(raw)
    if not FEEDBACK_MIN <= len(text) <= FEEDBACK_MAX:
        raise _length_error("feedback", FEEDBACK_MIN, FEEDBACK_MAX, len(text), "Write your feedback")
    return text


def _flat(text: str, limit: int) -> str:
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "…"


def make_title(repo: str, request: str) -> str:
    first = next((ln for ln in request.splitlines() if ln.strip()), request)
    return _flat(f"{repo}: {' '.join(first.split())}", TITLE_MAX)


# ---- start ------------------------------------------------------------------------------------------------


def _unfinished(session: Session, tenant: str) -> int:
    return session.execute(
        select(func.count()).select_from(Build).where(
            Build.tenant == tenant, Build.kind == BuildKind.repo_change.value,
            Build.status.notin_([s.value for s in TERMINAL_STATUSES]))).scalar_one()


def _too_many() -> AppError:
    return AppError("conflict", f"Your team already has {MAX_UNFINISHED} repo changes in progress — "
                    "finish or cancel one first.", detail={"reason": "too_many_changes"})


def _lock_tenant(session: Session, tenant: str) -> None:
    session.execute(select(func.pg_advisory_xact_lock(func.hashtext(f"code0.repochange:{tenant}"))))


def start_change(session: Session, user: User, repo: str, request: str, *, notify: bool | None = None,
                 origin: str = "web") -> Build:
    """Check, clone and create a repo change (module doc). Raises ``AppError`` (409 / 404 / 422 / 503) or
    ``GitHubAccessError`` (the route maps it with ``access.to_app_error``). The caller commits.

    The session's transaction is committed after the checks, so no connection is held during the clone."""
    settings = get_settings()
    repo = validate_repo(repo)
    request = validate_request(request)
    policy.require_login(user.tenant, "repo")
    if _unfinished(session, user.tenant) >= MAX_UNFINISHED:
        raise _too_many()
    token = access.get_access(settings).borrow(session, user, [SCOPE_READ])
    client = access.client_for(token, settings)
    tenant, user_id = user.tenant, user.id
    session.commit()
    build_id = new_build_id()
    storage = get_storage()
    stored = False
    try:
        try:
            info = client.get_repo(repo)
        except GitHubError as e:
            log.warning("github", extra={"op": "get_repo", "tenant": tenant, "repo": repo, "status": e.code})
            raise access_error("unavailable" if e.code == "unavailable" else "refused") from None
        if info is None or not token.account or info.owner.lower() != token.account.lower():
            log.info("repo_not_in_team", extra={"tenant": tenant, "repo": repo})
            raise AppError("not_found", NOT_FOUND_REPO)
        if info.archived:
            raise AppError("conflict", "This repository is archived.", detail={"reason": "repo_archived"})
        if info.size_kb == 0:
            raise clone.empty()
        if info.size_kb > settings.repo_max_mb * 1024:
            raise clone.too_big(settings.repo_max_mb)
        result = clone.clone_to_bundle(client, info, build_id, storage, settings)
        stored = True
        user = session.get(User, user_id)
        if user is None or user.tenant != tenant:
            raise AppError("unauthenticated", "Please sign in.")
        _lock_tenant(session, tenant)
        if _unfinished(session, tenant) >= MAX_UNFINISHED:    # raced with other requests during the clone
            raise _too_many()
        build = _insert(session, user, info, result, build_id, request, notify, origin)
        stored = False
    finally:
        close = getattr(client, "close", None)
        if close is not None:
            close()
        if stored:
            clone.discard(storage, build_id)
    log.info("repo_change_started", extra={"build_id": build_id, "tenant": tenant, "repo": info.full_name,
                                           "user_id": str(user_id)})
    return build


def _insert(session: Session, user: User, info, result: clone.CloneResult, build_id: str, request: str,
            notify: bool | None, origin: str) -> Build:
    now = utcnow()
    chosen = bool(user.notify_default) if notify is None else bool(notify)
    if origin == "web":     # R4-B: a Slack-started change never rewrites the person's web default
        user.notify_default = chosen
    build = Build(
        id=build_id, tenant=user.tenant, created_by=user.id, idea=request, scope="phase1", skip_intake=True,
        title=make_title(info.full_name, request), status=BuildStatus.queued.value,
        stage=Stage.queued.value, kind=BuildKind.repo_change.value, bundle_kind=BundleKind.base.value,
        origin=origin, notify=chosen, created_at=now, queued_at=now, updated_at=now)
    session.add(build)
    session.flush()
    session.add(RepoChange(
        build_id=build.id, tenant=user.tenant, repo_full_name=info.full_name, repo_id=info.id,
        repo_url=info.html_url, base_branch=result.base_branch, base_sha=result.base_sha,
        branch=f"code0/{build.id}", request=request, next_session="plan",
        shots_key=secrets.token_urlsafe(32)))
    session.flush()
    events.append(session, build.id, EventKind.status, "Queued — code0 will read the repository and write a plan",
                  {"status": BuildStatus.queued.value, "from": None})
    build.notify_cursor = build.last_seq or 0      # nothing before creation ever notifies
    session.flush()
    return build


# ---- plan: record, approve, revise -------------------------------------------------------------------------


def _change(session: Session, build: Build) -> RepoChange:
    if build.kind != BuildKind.repo_change.value:
        raise AppError("not_found", NOT_FOUND_BUILD)
    # populate_existing: a caller may hold a stale RepoChange (a commit between its read and the build lock does not
    # expire it); every decision under the lock must see the stored plan_version
    rc = session.get(RepoChange, build.id, populate_existing=True)
    if rc is None:
        raise AppError("not_found", NOT_FOUND_BUILD)
    return rc


def validate_plan(data: Any) -> tuple[RepoPlan | None, list[str]]:
    """The plan re-validated by the service (the same model the worker used)."""
    if not isinstance(data, dict):
        return None, ["the plan must be a JSON object"]
    try:
        return RepoPlan.model_validate(data), []
    except ValidationError as e:
        return None, _validation_errors(e) or ["the plan is invalid"]


def mock_key_for(build_id: str, version: int) -> str:
    return f"builds/{build_id}/shots/mock-{version}.png"


def record_plan(session: Session, build: Build, payload: dict[str, Any]) -> int:
    """Store the plan session's result and park the build in ``awaiting_approval`` (spec/api.md →
    ``…/repo-plan``). ``build`` is locked by the caller. → the new ``plan_version``.

    409 unless the build is a ``repo_change`` whose ``next_session`` is ``plan`` and which is ``running``;
    422 ``validation`` (``detail.errors``) when the plan does not validate (the worker's repair round)."""
    from code0.builds import lifecycle

    rc = _change(session, build)
    if rc.next_session != "plan" or build.status != BuildStatus.running:
        raise AppError("conflict", "This build is not waiting for a plan.", detail={"status": build.status})
    plan, errors = validate_plan(payload.get("plan") if isinstance(payload, dict) else None)
    if plan is None:
        raise AppError("validation", "The plan is not valid.", detail={"errors": errors})
    detected = payload.get("detected_test")
    version = (rc.plan_version or 0) + 1
    note = payload.get("mock_note") if isinstance(payload.get("mock_note"), str) else None
    mock_key = payload.get("mock_key") if isinstance(payload.get("mock_key"), str) else None
    if mock_key is not None:
        if mock_key != mock_key_for(build.id, version) or not get_storage().exists(mock_key):
            mock_key, note = None, MOCK_MISSING
    rc.plan = plan.model_dump(mode="json")
    rc.plan_version = version
    rc.plan_mock_key = mock_key
    rc.plan_note = _flat(note, 300) if note else None
    if isinstance(detected, dict):
        cmd = detected.get("command")
        rc.detected_test = {"command": cmd if isinstance(cmd, str) and cmd.strip() else None,
                            "rule": _flat(str(detected.get("rule") or ""), 300)}
    session.flush()
    events.append(session, build.id, EventKind.needs_you, PLAN_READY_TITLE,
                  {"plan": True, "plan_version": version, "summary": _flat(plan.summary, 300),
                   "files": len(plan.files)})
    build.stage = Stage.awaiting_approval.value
    if not lifecycle.transition(session, build, BuildStatus.awaiting_approval):
        raise AppError("conflict", "This build is not running.", detail={"status": build.status})
    log.info("repo_plan_stored", extra={"build_id": build.id, "plan_version": version,
                                        "files": len(plan.files), "mock": mock_key is not None})
    return version


def _awaiting(rc: RepoChange, build: Build) -> None:
    if build.status != BuildStatus.awaiting_approval:
        raise AppError("conflict", "This plan isn't waiting for approval.",
                       detail={"reason": "not_awaiting", "status": build.status})


def _requeue(session: Session, build: Build, title: str) -> None:
    """``awaiting_approval → queued`` for the next worker session (back of the pool's queue)."""
    from code0.builds import lifecycle

    now = utcnow()
    build.cancel_requested = False
    build.resume_attempts = 0
    build.finished_at = None
    build.queued_at = now
    build.attempt_started_at = None
    build.heartbeat_at = None
    build.paused_until = None
    build.parked_at = None
    build.claim_hash = None
    build.claim_expires_at = None
    build.bridge_token_hash = None
    build.stage = Stage.queued.value
    lifecycle.transition(session, build, BuildStatus.queued, title=title)


def approve_plan(session: Session, build: Build, user: User, plan_version: int) -> Build:
    """An editor approves the plan version on their screen (build locked; ``user`` is a ``User`` row).
    Raises ``AppError`` 404 / 409 or ``GitHubAccessError`` (the approver's ``github:code.write`` borrow
    failed — nothing is changed)."""
    rc = _change(session, build)
    _awaiting(rc, build)
    if plan_version != (rc.plan_version or 0):
        raise AppError("conflict", "The plan changed — reload the page to see the new one.",
                       detail={"reason": "plan_changed", "plan_version": rc.plan_version})
    policy.require_login(build.tenant, "repo")
    if user.tenant != build.tenant:
        raise AppError("not_found", NOT_FOUND_BUILD)
    access.get_access().borrow(session, user, [SCOPE_CODE_WRITE])      # fail early, before any change
    now = utcnow()
    rc.approved_by, rc.approved_at = user.id, now
    rc.approved_plan_version = rc.plan_version
    rc.acting_user_id = user.id
    rc.next_session = "change"
    events.append(session, build.id, EventKind.approved, f"Plan approved by {user.name or user.email}",
                  {"plan_version": rc.plan_version})
    _requeue(session, build, "Queued — code0 will make the change")
    log.info("repo_plan_approved", extra={"build_id": build.id, "plan_version": rc.plan_version,
                                          "user_id": str(user.id)})
    return build


def revise_plan(session: Session, build: Build, user: User, feedback: str) -> Build:
    """"Ask for changes": the feedback is stored and a new plan session is queued (≤ 3 times)."""
    rc = _change(session, build)
    _awaiting(rc, build)
    entries = [f for f in rc.feedback or [] if isinstance(f, dict)]
    if len(entries) >= MAX_REVISIONS:
        raise AppError("conflict", f"This plan has been revised {MAX_REVISIONS} times — approve it or start "
                       "a new change.", detail={"reason": "revisions_used"})
    policy.require_login(build.tenant, "repo")
    text = validate_feedback(feedback)
    who = user.name or user.email
    rc.feedback = [*entries, {"text": text, "by": str(user.id), "by_name": who, "at": iso(utcnow()),
                              "plan_version": rc.plan_version}]
    rc.next_session = "plan"
    events.append(session, build.id, EventKind.plan_revision, f"{who} asked for changes to the plan",
                  {"plan_version": rc.plan_version, "feedback_excerpt": _flat(text, 80)})
    _requeue(session, build, "Queued — code0 will revise the plan")
    log.info("repo_plan_revised", extra={"build_id": build.id, "plan_version": rc.plan_version,
                                         "revisions": len(entries) + 1})
    return build


# ---- BuildDetail.repo_change -------------------------------------------------------------------------------


def shot_url(rc: RepoChange, name: str) -> str:
    """An absolute URL of a picture on ``CODE0_PUBLIC_URL`` (``repo/shots.py`` serves it)."""
    return f"{get_settings().public_url.rstrip('/')}/shots/{rc.build_id}/{rc.shots_key}/{name}"


def _mock_url(rc: RepoChange) -> str | None:
    key = rc.plan_mock_key
    prefix = f"builds/{rc.build_id}/shots/"
    if not key or not key.startswith(prefix):
        return None
    return shot_url(rc, key[len(prefix):])


def public_plan(plan: dict[str, Any] | None) -> dict[str, Any] | None:
    """The plan as the API returns it: never the raw ``mock_html``."""
    if not isinstance(plan, dict):
        return None
    return {k: v for k, v in plan.items() if k != "mock_html"}


def describe(session: Session, build: Build, user: Any = None) -> dict[str, Any] | None:
    """``BuildDetail.repo_change`` (spec/api.md → Round 2 R3); ``None`` for an ``mvp`` build. ``user`` is
    the session user (``CurrentUser``) — ``can_approve`` needs their role."""
    from code0.builds.routes import repo_state

    if build.kind != BuildKind.repo_change.value:
        return None
    rc = session.get(RepoChange, build.id)
    if rc is None:
        return None
    state = repo_state(build, rc)
    is_editor = user is not None and callable(getattr(user, "has_role", None)) and user.has_role("editor")
    approver = session.get(User, rc.approved_by) if rc.approved_by else None
    feedback = [{"text": f.get("text"), "by_name": f.get("by_name"), "at": f.get("at"),
                 "plan_version": f.get("plan_version")}
                for f in rc.feedback or [] if isinstance(f, dict)]
    result = rc.result if isinstance(rc.result, dict) else {}
    shots = []
    for pair in result.get("shots") or []:
        if isinstance(pair, dict):
            shots.append({"label": pair.get("label"), "path": pair.get("path"),
                          "before_url": _key_url(rc, pair.get("before_key")),
                          "after_url": _key_url(rc, pair.get("after_key"))})
    pr = None
    if rc.pr_number is not None:
        pr = {"number": rc.pr_number, "url": rc.pr_url, "draft": rc.pr_draft,
              "state": (rc.ci or {}).get("pr_state", "open") if isinstance(rc.ci, dict) else "open"}
    return {
        "repo_full_name": rc.repo_full_name, "repo_url": rc.repo_url, "base_branch": rc.base_branch,
        "base_sha": rc.base_sha, "branch": rc.branch, "request": rc.request, "state": state,
        "plan": public_plan(rc.plan), "plan_version": rc.plan_version or 0,
        "plan_mock_url": _mock_url(rc), "plan_note": rc.plan_note,
        "detected_test": rc.detected_test, "feedback": feedback,
        "revisions_left": max(0, MAX_REVISIONS - len(feedback)),
        "approved_by": {"name": approver.name} if approver is not None else None,
        "approved_at": iso(rc.approved_at), "approved_plan_version": rc.approved_plan_version,
        "can_approve": bool(is_editor and state == "awaiting_approval"),
        "tests": result.get("tests"), "summary": result.get("summary"),
        "risks": list(result.get("risks") or []), "shots": shots, "shots_note": result.get("shots_note"),
        "pr": pr, "preview_url": rc.preview_url, "ci": rc.ci, "watch_note": rc.watch_note,
        "publish_error": rc.publish_error,
        "can_publish": bool(is_editor and state == "publishing"),
        # the CI / preview watcher still has a look to take ("No preview deploy reported yet" vs "didn't report")
        "watching": bool(rc.pr_number is not None and rc.watch_until is not None and rc.next_watch_at is not None),
    }


def _key_url(rc: RepoChange, key: Any) -> str | None:
    prefix = f"builds/{rc.build_id}/shots/"
    if isinstance(key, str) and key.startswith(prefix):
        return shot_url(rc, key[len(prefix):])
    return None


# ---- the change session's result ---------------------------------------------------------------------------

RESULT_SUMMARY_MAX = 1500
RESULT_TAIL_MAX = 8000
SHOT_MAX_PAGES = 5
SHOTS_DROPPED_NOTE = "Some screenshots couldn't be saved and were left out."
NOT_SAVED = "The work wasn't saved yet."
_SHOT_RE = re.compile(r"^builds/(?P<id>[^/]+)/shots/(?P<side>before|after)-(?P<n>\d{1,2})\.png$")
_HEAD_FULL_RE = re.compile(r"^[0-9a-fA-F]{40}$")


def result_key(build_id: str, bridge_token_hash: str | None) -> str:
    """The per-claim ``repo-result`` key: ``HMAC(session secret, build id + this claim's bridge-token hash)``.
    The service hands it to the worker process in the claim (memory only: never in ``.code0/mcp.json``, never in
    the session's or the tests' env), so the bridge token the session can read is not enough to post a result.
    Nothing is stored; a new claim (a new token) is a new key, a retired token's key never matches."""
    import hashlib
    import hmac

    secret = get_settings().session_secret.get_secret_value().encode()
    return hmac.new(secret, f"repo-result:{build_id}:{bridge_token_hash or ''}".encode(),
                    hashlib.sha256).hexdigest()


def result_key_ok(build: Build, supplied: str | None) -> bool:
    import hmac

    return hmac.compare_digest(supplied or "-", result_key(build.id, build.bridge_token_hash))


def _checkpoint_head(build_id: str) -> str | None:
    """The head of the build's last checkpoint (``state.json`` is written with each ``repo.bundle`` upload,
    just before the worker registers it with ``POST …/checkpoint``); None without a bundle or state."""
    import json

    from code0.storage import bundle_key, state_key

    storage = get_storage()
    if not storage.exists(bundle_key(build_id)):
        return None
    raw = storage.get_bytes(state_key(build_id))
    try:
        state = json.loads(raw) if raw else None
    except ValueError:
        return None
    head = state.get("head") if isinstance(state, dict) else None
    return head.lower() if isinstance(head, str) and _HEAD_FULL_RE.match(head) else None


def _clean_shots(build_id: str, shots: Any) -> tuple[list[dict[str, str]], bool]:
    """The shot pairs that name this build's own ``before-<n>.png`` / ``after-<n>.png`` (same ``n``) and
    exist in storage → (pairs, whether any were dropped)."""
    storage = get_storage()
    out: list[dict[str, str]] = []
    dropped = False
    seen: set[int] = set()
    for pair in shots if isinstance(shots, list) else []:
        ok = False
        if isinstance(pair, dict):
            b, a = _SHOT_RE.match(str(pair.get("before_key") or "")), _SHOT_RE.match(str(pair.get("after_key") or ""))
            path = str(pair.get("path") or "")
            if (b and a and b["id"] == build_id == a["id"] and b["side"] == "before" and a["side"] == "after"
                    and b["n"] == a["n"] and 1 <= int(b["n"]) <= SHOT_MAX_PAGES and int(b["n"]) not in seen
                    and path.startswith("/") and len(path) <= 200 and not any(c.isspace() for c in path)
                    and storage.exists(pair["before_key"]) and storage.exists(pair["after_key"])):
                seen.add(int(b["n"]))
                out.append({"label": _flat(str(pair.get("label") or path), 80), "path": path,
                            "before_key": pair["before_key"], "after_key": pair["after_key"]})
                ok = True
        dropped = dropped or not ok
    return out, dropped


def record_result(session: Session, build: Build, payload: Any) -> bool:
    """``POST …/repo-result`` (spec/api.md): store the change session's ``RepoResult`` and move the build
    ``running``/``waiting → publishing`` (token retired, slot freed, pending cards cancelled); the first
    publish is due at once. ``build`` is locked by the caller and holds its slot.

    409 unless the build is a ``repo_change`` whose ``next_session`` is ``change``; 409 ``work_not_saved``
    "The work wasn't saved yet." when ``head_sha`` is not the head of the last checkpoint (the worker
    re-uploads and retries); 422 ``validation`` when the result does not validate. A build with
    ``cancel_requested`` is cancelled here and never published: returns ``False`` (the caller commits, then
    answers 409 ``cancelled``); otherwise ``True``."""
    from pydantic import ValidationError

    from code0 import questions
    from code0.builds import lifecycle
    from code0.repo.schema import PRE_EXISTING_IDS_MAX, RepoResult

    rc = _change(session, build)
    if rc.next_session != "change":
        raise AppError("conflict", "This build is not waiting for a result.",
                       detail={"reason": "not_change_session", "status": build.status})
    if build.cancel_requested:     # a cancel that lost the race to this post: cancelled, never published
        lifecycle.finish(session, build, BuildStatus.cancelled,
                         by_name=lifecycle.cancel_requested_by(session, build.id))
        return False
    raw = payload.get("result") if isinstance(payload, dict) else None
    if not isinstance(raw, dict):
        raise AppError("validation", "Send {result: RepoResult}.")
    try:
        result = RepoResult.model_validate(raw)
    except ValidationError as e:
        raise AppError("validation", "The result is not valid.", detail={"errors": _validation_errors(e)}) from None
    head = result.head_sha.strip().lower()
    if not _HEAD_FULL_RE.match(head):
        raise AppError("validation", "head_sha must be a full commit id.", detail={"errors": ["head_sha: invalid"]})
    if _checkpoint_head(build.id) != head:
        raise AppError("conflict", NOT_SAVED, detail={"reason": "work_not_saved"})
    shots, dropped = _clean_shots(build.id, [p.model_dump() for p in result.shots])
    note = _flat(result.shots_note, 300) if result.shots_note else None
    if dropped and not note:
        note = SHOTS_DROPPED_NOTE
    t = result.tests
    risks = [_flat(r, 300) for r in result.risks if str(r).strip()][:10]
    tests = {"command": _flat(t.command, 300) if t.command else None, "status": t.status, "exit_code": t.exit_code,
             "passed": t.passed, "failed": t.failed, "errors": t.errors,
             "duration_s": max(0.0, float(t.duration_s or 0.0)), "tail": (t.tail or "")[-RESULT_TAIL_MAX:],
             "note": _flat(t.note, 300) if t.note else None}
    if t.pre_existing:
        tests["pre_existing"] = max(0, int(t.pre_existing))
        tests["pre_existing_ids"] = [_flat(i, 300) for i in t.pre_existing_ids[:PRE_EXISTING_IDS_MAX]]
    rc.result = {"head_sha": head, "summary": (result.summary or "").strip()[:RESULT_SUMMARY_MAX], "risks": risks,
                 "tests": tests, "shots": shots, "shots_note": note}
    rc.publish_attempts = 0
    rc.publish_error = None
    rc.next_publish_at = utcnow()
    build.stage = Stage.publishing.value
    questions.cancel_pending(session, build.id)
    if not lifecycle.transition(session, build, BuildStatus.publishing):
        raise AppError("conflict", "This build is not running.", detail={"status": build.status})
    log.info("repo_result_stored", extra={"build_id": build.id, "tests": t.status, "shots": len(shots)})
    return True
