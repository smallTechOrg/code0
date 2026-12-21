"""Hint & retry API (slice 3D; spec/api.md → "Phase 3", spec/agent.md §4.7, spec/data.md → Build
lifecycle "retry back-edge").

``POST /api/builds/{id}/retry {hint}`` (editor): a ``failed`` build with retries left goes back to
``queued`` through ``queue.retry`` (one transaction: hint history entry, ``retry_count`` + 1,
``retry_pending``, failure cleared, back of its login pool's queue, ``retry`` + ``status`` events) and
answers 202 with the BuildDetail. The dispatcher starts it like any queued build; the worker sees
``retry_pending`` and takes the retry path (``worker/session.py``).

Errors: 404 ``not_found`` (other tenant / unknown id), 403 for a viewer (``require_editor``), 422
``validation`` for a hint outside 3–2000 characters after trimming and tag stripping, 409 ``conflict``
when the build is not ``failed`` or has used ``CODE0_MAX_RETRIES`` retries, or the tenant has no
Claude login (``claude.policy.require_login``, checked before the row lock and the transition), or (Phase 4)
another revision of the same lineage (same ``root_build_id``) is not terminal yet ("Another revision of
this build is still running: <id>" — the same rule and lock as iterate's, so a lineage never has two
revisions running at once), or (Phase 5, L2) the build is not its lineage's latest revision ("Retry the
latest revision: <id>", ``detail.reason = "not_latest"``; checked under the lineage lock, after "only a
failed build" and before the retry budget). A raw hint longer than
``4 × 2000`` characters is rejected with the same 422 before any cleaning or locking.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy import func, select

from code0.auth import scope
from code0.auth.routes import require_editor
from code0.auth.sessions import CurrentUser
from code0.db.engine import session_scope
from code0.db.models import TERMINAL_STATUSES, Build, BuildStatus, BundleKind
from code0.errors import AppError
from code0.claude.policy import require_login

from . import queue
from .lifecycle import refuse_repo_change

router = APIRouter()


def _lineage_busy_conflict(s, build: Build) -> None:
    """409 when another revision of ``build``'s lineage is non-terminal. Takes iterate's lineage
    advisory lock (``builds.iterate._lock_lineage``) so a concurrent iterate and retry serialise.
    Phase 5 (L2): then a failed build that is not the lineage's latest revision → 409 ``not_latest``
    (a non-failed build is left to ``queue.retry``'s "Only a failed build" answer)."""
    root = build.root_build_id or build.id
    s.execute(select(func.pg_advisory_xact_lock(func.hashtext(f"code0.lineage:{root}"))))
    busy = s.execute(
        select(Build.id).where(Build.root_build_id == root, Build.tenant == build.tenant,
                               Build.id != build.id,
                               Build.status.not_in([st.value for st in TERMINAL_STATUSES]))
        .order_by(Build.revision.desc()).limit(1)).scalar()
    if busy is not None:
        raise AppError("conflict", f"Another revision of this build is still running: {busy}",
                       detail={"reason": "lineage_busy", "running_revision_id": busy})
    if build.status == BuildStatus.failed:
        latest = s.execute(
            select(Build.id).where(Build.root_build_id == root, Build.tenant == build.tenant)
            .order_by(Build.revision.desc(), Build.created_at.desc()).limit(1)).scalar()
        if latest is not None and latest != build.id:
            raise AppError("conflict", f"Retry the latest revision: {latest}",
                           detail={"reason": "not_latest", "latest_revision_id": latest})


class RetryBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    hint: Any = None


@router.post("/api/builds/{build_id}/retry")
def retry_build(build_id: str, body: RetryBody, user: CurrentUser = Depends(require_editor)):
    from .routes import detail_dict

    if not isinstance(body.hint, str):
        raise AppError("validation", "Write a hint for the retry.", detail={"field": "hint"})
    if len(body.hint) > queue.HINT_RAW_MAX:
        # Before any cleaning and before the build row lock: tag stripping is bounded by this size.
        raise AppError("validation", f"Write a hint of {queue.HINT_MIN}–{queue.HINT_MAX} characters.",
                       detail={"field": "hint", "length": len(body.hint)})
    with session_scope() as s:
        build = scope.load_build(s, user.tenant, build_id)          # 404 for another tenant, no lock yet
        refuse_repo_change(build, "retry")                    # R3: a new change is the retry
        require_login(build.tenant, "retry")   # 409 before the transition (no row lock held meanwhile)
        build = scope.load_build(s, user.tenant, build_id, for_update=True)
        _lineage_busy_conflict(s, build)     # 4E (spec gap from 4D): one running revision per lineage
        queue.retry(s, build, body.hint, user_id=user.user_id, user_name=user.name or user.email)
        if build.bundle_kind == BundleKind.none:
            build.bundle_kind = None   # 5H: "no code" was a terminal answer; the retry may make some
        s.flush()
        out = detail_dict(s, build, user)
    return JSONResponse(out, status_code=202)


def start(app: FastAPI) -> None:
    """No lifespan work (the retry endpoint is request-only)."""


def stop(app: FastAPI) -> None:
    """No lifespan work."""


__all__ = ["router", "start", "stop", "retry_build"]
