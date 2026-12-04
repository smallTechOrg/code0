"""Hint & retry API (slice 3D; spec/api.md → "Phase 3", spec/agent.md §4.7, spec/data.md → Build
lifecycle "retry back-edge").

``POST /api/builds/{id}/retry {hint}`` (editor): a ``failed`` build with retries left goes back to
``queued`` through ``queue.retry`` (one transaction: hint history entry, ``retry_count`` + 1,
``retry_pending``, failure cleared, back of the tenant's queue, ``retry`` + ``status`` events) and
answers 202 with the BuildDetail. The dispatcher starts it like any queued build; the worker sees
``retry_pending`` and takes the retry path (``worker/session.py``).

Errors: 404 ``not_found`` (other tenant / unknown id), 403 for a viewer (``require_editor``), 422
``validation`` for a hint outside 3–2000 characters after trimming and tag stripping, 409 ``conflict``
when the build is not ``failed`` or has used ``CODE0_MAX_RETRIES`` retries, or the tenant has no
Claude login (``tenants.service.require_claude_login``, checked before the transition). A raw hint longer than
``4 × 2000`` characters is rejected with the same 422 before any cleaning or locking.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from code0.auth.routes import require_editor
from code0.auth.sessions import CurrentUser
from code0.db.engine import session_scope
from code0.errors import AppError
from code0.tenants.service import require_claude_login

from . import queue

router = APIRouter()


class RetryBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    hint: Any = None


@router.post("/api/builds/{build_id}/retry")
def retry_build(build_id: str, body: RetryBody, user: CurrentUser = Depends(require_editor)):
    from .routes import _load, detail_dict

    if not isinstance(body.hint, str):
        raise AppError("validation", "Write a hint for the retry.", detail={"field": "hint"})
    if len(body.hint) > queue.HINT_RAW_MAX:
        # Before any cleaning and before the build row lock: tag stripping is bounded by this size.
        raise AppError("validation", f"Write a hint of {queue.HINT_MIN}–{queue.HINT_MAX} characters.",
                       detail={"field": "hint", "length": len(body.hint)})
    with session_scope() as s:
        build = _load(s, user, build_id, for_update=True)
        require_claude_login(build.tenant)   # 4C: 409 "No Claude login…" before the transition
        queue.retry(s, build, body.hint, user_id=user.user_id, user_name=user.name or user.email)
        s.flush()
        out = detail_dict(s, build)
    return JSONResponse(out, status_code=202)


def start(app: FastAPI) -> None:
    """No lifespan work (the retry endpoint is request-only)."""


def stop(app: FastAPI) -> None:
    """No lifespan work."""


__all__ = ["router", "start", "stop", "retry_build"]
