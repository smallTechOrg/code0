"""Notification preferences + per-build toggle (spec/api.md → Phase 3) and the lifespan hooks that run
the outbox sweep loop (``notify.loop``).

- ``PUT /api/me/prefs`` (viewer) ``{notify_default: bool}`` → ``{prefs: {notify_default}}``.
- ``POST /api/builds/{id}/notify`` (editor) ``{enabled: bool}`` → ``{notify}``. Only the build's
  creator or an admin (403 ``forbidden`` otherwise: notifications go to the creator). Switching on sets
  ``notify_cursor = last_seq`` so earlier events never notify. Allowed in any status.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, FastAPI
from pydantic import BaseModel, ConfigDict, StrictBool

from code0.auth.routes import require_editor, require_viewer
from code0.auth.sessions import CurrentUser
from code0.config import get_settings
from code0.db.engine import session_scope
from code0.db.models import Build, Role, User
from code0.errors import AppError
from code0.logging import get_logger

from . import loop

log = get_logger("code0.notify")

router = APIRouter()


class PrefsBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    notify_default: StrictBool


class NotifyBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: StrictBool


@router.put("/api/me/prefs")
def put_prefs(body: PrefsBody, user: CurrentUser = Depends(require_viewer)):
    with session_scope() as s:
        row = s.get(User, user.user_id, with_for_update=True)
        if row is None:
            raise AppError("unauthenticated", "Please sign in.")
        row.notify_default = body.notify_default
        return {"prefs": {"notify_default": bool(row.notify_default)}}


@router.post("/api/builds/{build_id}/notify")
def toggle_notify(build_id: str, body: NotifyBody, user: CurrentUser = Depends(require_editor)):
    with session_scope() as s:
        build = s.get(Build, build_id, with_for_update=True, populate_existing=True)
        if build is None or build.tenant != user.tenant:
            raise AppError("not_found", "Build not found.")
        if build.created_by != user.user_id and not user.has_role(Role.admin):
            raise AppError("forbidden", "Only the person who started this build (or an admin) can "
                                        "change its notifications: they go to that person.")
        if body.enabled and not build.notify:
            build.notify_cursor = build.last_seq
        build.notify = body.enabled
        log.info("notify_toggle", extra={"build_id": build.id, "enabled": body.enabled,
                                         "cursor": build.notify_cursor})
        return {"notify": bool(build.notify)}


async def start(app: FastAPI) -> None:
    if not get_settings().in_process_loops:    # R1-S: production = request-driven only
        return
    await loop.start(app)


async def stop(app: FastAPI) -> None:
    await loop.stop(app)
