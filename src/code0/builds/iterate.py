"""Iterate — change a finished build (spec/agent.md §4.8, spec/api.md → "Phase 4", spec/data.md →
"Phase 4 revisions", spec/capabilities/iterate.md).

``POST /api/builds/{id}/iterate {request}`` (editor) → 201 ``BuildDetail`` of the **new** revision,
status ``queued`` (no intake: the change request is final). ``create_revision`` holds the rules:

- the tenant has a Claude login (``claude.policy.require_login``; 409 before any write and before the row lock);
- the parent is terminal (``succeeded``/``failed``/``cancelled``) — 409 otherwise;
- only the lineage's latest revision ("Iterate on the latest revision: <id>") — 409;
- one non-terminal revision per lineage ("Another revision of this build is still running: <id>") — 409;
- the parent has code (``builds.code.code_key``: its ``repo.bundle``, else — Phase 5, H2 — its
  ``base.bundle``) ("This build has no code to change yet") — 409.

Concurrency: the route locks the parent row (``FOR UPDATE``) and ``create_revision`` takes a
transaction-scoped advisory lock on the lineage, so concurrent requests are serialised and the loser
sees the winner's revision (→ 409 "latest revision"). The unique ``(root_build_id, revision)``
constraint backstops anything that slips past (→ the same 409).

The new row: ``parent_build_id`` = the parent, ``root_build_id`` set explicitly to the parent's root,
``revision`` = parent's + 1, ``change_request`` = ``idea`` = the cleaned request, ``title``/``brief``/
``phase1_path``/``assumptions``/``scope``/``answer_timeout_min`` copied from the parent. Then the
service copies the parent's code key → ``builds/<child>/base.bundle`` (server-side) before
answering and sets the child's ``bundle_kind = 'base'``; a failed copy → 503 ``internal`` and the transaction rolls back (no revision row left).
The dispatcher starts the revision like any queued build; the worker sees ``parent_build_id`` and
takes the iterate path (``worker/iterate.py``).

The request: a raw value over ``4 × 4000`` chars → 422 before any cleaning; then the same cleaning as
the retry hint (``usertext.strip_user_tags``, NULs dropped, trimmed) and 3–4000 chars → else 422.
"""

from __future__ import annotations

import uuid
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from code0 import events
from code0.auth import scope
from code0.auth.routes import require_editor
from code0.auth.sessions import CurrentUser
from code0.claude.policy import require_login
from code0.config import get_settings
from code0.db.engine import session_scope
from code0.db.models import (
    TERMINAL_STATUSES,
    Build,
    BuildStatus,
    BundleKind,
    EventKind,
    Origin,
    Stage,
    User,
    utcnow,
)
from code0.errors import AppError
from code0.logging import get_logger
from code0.storage import StorageError, get_storage
from code0.storage.base import base_bundle_key
from code0.worker.iterate import REQUEST_MAX, REQUEST_MIN, REQUEST_RAW_MAX, clean_change_request

from . import code, queue
from .lifecycle import refuse_repo_change

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from code0.storage.base import Storage

log = get_logger("code0.iterate")

router = APIRouter()

NO_CODE = "This build has no code to change yet."
NOT_TERMINAL = "This build is still running — wait for it to finish, then ask for a change."
COPY_FAILED = "code0 couldn't copy this build's code for the new revision. Try again in a minute."


class IterateBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request: Any = None


def _length_error(length: int) -> AppError:
    return AppError("validation", f"Describe the change in {REQUEST_MIN}–{REQUEST_MAX} characters.",
                    detail={"field": "request", "length": length})


def validate_request(raw: Any) -> str:
    """The cleaned change request, or 422 ``validation``. A raw value over ``REQUEST_RAW_MAX`` is
    refused before any cleaning (the tag strip stays bounded)."""
    if not isinstance(raw, str):
        raise AppError("validation", "Describe the change you want.", detail={"field": "request"})
    if len(raw) > REQUEST_RAW_MAX:
        raise _length_error(len(raw))
    request = clean_change_request(raw)
    if not REQUEST_MIN <= len(request) <= REQUEST_MAX:
        raise _length_error(len(request))
    return request


def _lock_lineage(session: Session, root: str) -> None:
    session.execute(select(func.pg_advisory_xact_lock(func.hashtext(f"code0.lineage:{root}"))))


def copy_bundle(storage: Storage, src_key: str, dest_key: str) -> bool:
    """Server-side copy where the storage has one (``LocalBucket``, ``GcsBucket``); else through a temp
    file. False when the source is missing."""
    copy = getattr(storage, "copy", None)
    if callable(copy):
        return bool(copy(src_key, dest_key))
    tmp_dir = get_settings().data_path / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    tmp = tmp_dir / f"copy-{uuid.uuid4().hex}.bundle"
    try:
        if not storage.get_file(src_key, tmp):
            return False
        storage.put_file(dest_key, tmp)
        return True
    finally:
        tmp.unlink(missing_ok=True)


def _user_id(user: Any) -> Any:
    return getattr(user, "user_id", None) or getattr(user, "id", None)


def create_revision(session: Session, parent: Build, user: User | CurrentUser, request: str,
                    storage: Storage, *, origin: str = Origin.web.value) -> Build:
    """Create the next revision of ``parent``'s lineage (see module doc). ``parent`` should be locked
    by the caller; ``request`` is validated/cleaned here again (idempotent). Raises ``AppError``."""
    request = validate_request(request)
    root = parent.root_build_id or parent.id
    _lock_lineage(session, root)
    session.refresh(parent)
    if parent.status not in TERMINAL_STATUSES:
        raise AppError("conflict", NOT_TERMINAL, detail={"status": parent.status})
    lineage = list(session.execute(
        select(Build.id, Build.revision, Build.status)
        .where(Build.root_build_id == root, Build.tenant == parent.tenant)
        .order_by(Build.revision.desc(), Build.created_at.desc())).all())
    latest = lineage[0] if lineage else None
    if latest is not None and latest.id != parent.id:
        raise AppError("conflict", f"Iterate on the latest revision: {latest.id}",
                       detail={"reason": "not_latest", "latest_revision_id": latest.id})
    busy = next((r for r in lineage if r.id != parent.id and r.status not in TERMINAL_STATUSES), None)
    if busy is not None:
        raise AppError("conflict", f"Another revision of this build is still running: {busy.id}",
                       detail={"reason": "lineage_busy", "running_revision_id": busy.id})
    try:
        source_key = code.code_key(session, parent, storage)
    except (StorageError, OSError):
        log.error("iterate_bundle_check_failed", extra={"build_id": parent.id}, exc_info=True)
        raise AppError("internal", COPY_FAILED, status=503) from None
    if source_key is None:
        raise AppError("conflict", NO_CODE, detail={"reason": "no_code"})

    now = utcnow()
    uid = _user_id(user)
    creator = session.get(User, uid) if uid is not None else None
    revision = max([r.revision or 1 for r in lineage] + [parent.revision or 1]) + 1
    child = Build(
        tenant=parent.tenant, created_by=uid, idea=request, scope=parent.scope, skip_intake=True,
        intake_round=0, title=parent.title, brief=parent.brief or parent.idea,
        phase1_path=parent.phase1_path, assumptions=list(parent.assumptions or []),
        status=BuildStatus.queued.value, stage=Stage.queued.value, created_at=now, queued_at=now,
        updated_at=now, answer_timeout_min=parent.answer_timeout_min,
        notify=bool(creator.notify_default) if creator is not None else False,
        parent_build_id=parent.id, root_build_id=root, revision=revision, change_request=request,
        origin=origin, bundle_kind=BundleKind.base.value)
    try:
        with session.begin_nested():   # (begin_nested flushes pending objects first: add inside it)
            session.add(child)
            session.flush()
    except IntegrityError:
        log.info("iterate_conflict", extra={"build_id": parent.id, "revision": revision})
        raise AppError("conflict", "Another change to this build was just started — reload the page.",
                       detail={"reason": "lineage_busy"}) from None
    position = queue.queue_position(session, child) or 1
    events.append(session, child.id, EventKind.status, f"Queued (#{position})",
                  {"status": BuildStatus.queued.value, "from": None, "position": position,
                   "revision": revision, "parent_build_id": parent.id})
    child.notify_cursor = child.last_seq or 0
    try:
        copied = copy_bundle(storage, source_key, base_bundle_key(child.id))
    except (StorageError, OSError):
        log.error("iterate_copy_failed", extra={"build_id": child.id, "parent": parent.id},
                  exc_info=True)
        raise AppError("internal", COPY_FAILED, status=503) from None
    if not copied:   # the parent's bundle vanished between the check and the copy
        raise AppError("conflict", NO_CODE, detail={"reason": "no_code"})
    log.info("iterate_queued", extra={"build_id": child.id, "parent": parent.id, "root": root,
                                      "revision": revision, "position": position})
    return child


@router.post("/api/builds/{build_id}/iterate")
def iterate_build(build_id: str, body: IterateBody, user: CurrentUser = Depends(require_editor)):
    from .routes import detail_dict

    request = validate_request(body.request)     # 422 before any lock or storage call
    with session_scope() as s:
        refuse_repo_change(scope.load_build(s, user.tenant, build_id), "iterate")   # R2: 404 first, no lock yet
        require_login(user.tenant, "iterate")    # 409 before any write (no row lock held meanwhile)
        parent = scope.load_build(s, user.tenant, build_id, for_update=True)
        storage = get_storage()
        child = create_revision(s, parent, user, request, storage)
        s.flush()
        out = detail_dict(s, child, user)
    return JSONResponse(out, status_code=201)


def start(app: FastAPI) -> None:
    """No lifespan work."""


def stop(app: FastAPI) -> None:
    """No lifespan work."""


__all__ = ["router", "start", "stop", "create_revision", "validate_request", "copy_bundle",
           "iterate_build"]
