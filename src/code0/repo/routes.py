"""``POST /api/changes``, ``POST /api/builds/{id}/plan/approve``, ``…/plan/revise`` (R3-E; publish "Try
again" is R3-G; spec/api.md → "Round 2 R3 — GitHub via Zer0 and repo changes").

All three need an editor. A build of another tenant — or one that is not a repo change — is the R2 404
"Build not found." (``auth.scope.load_build``, before any lock, login check or GitHub call). GitHub access
problems (no connection, no delegation, scope, Zer0 down) are ``access.to_app_error``.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict

from code0.auth import scope
from code0.auth.routes import require_editor
from code0.auth.sessions import CurrentUser
from code0.db.engine import session_scope
from code0.db.models import BuildKind, User
from code0.errors import AppError
from code0.github import access
from code0.github.exchange import GitHubAccessError
from code0.logging import get_logger

from . import service

log = get_logger("code0.repo.routes")

router = APIRouter()


class ChangeBody(BaseModel):
    model_config = ConfigDict(extra="ignore")
    repo: Any = None
    request: Any = None
    notify: Any = None


class ApproveBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plan_version: Any = None


class ReviseBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    feedback: Any = None


def _dispatch_soon() -> None:
    try:
        from code0.builds import tick

        tick.dispatch_soon()
    except Exception:  # noqa: BLE001 — the tick / loops pick the build up anyway
        log.error("dispatch_soon_failed", exc_info=True)


def _change_build(s, user: CurrentUser, build_id: str, *, for_update: bool = False):
    build = scope.load_build(s, user.tenant, build_id, for_update=for_update)
    if build.kind != BuildKind.repo_change.value:
        raise AppError("not_found", scope.NOT_FOUND)
    return build


def _user_row(s, user: CurrentUser) -> User:
    row = s.get(User, user.user_id)
    if row is None or row.tenant != user.tenant:
        raise AppError("unauthenticated", "Please sign in.")
    return row


@router.post("/api/changes", status_code=201)
def start_change(body: ChangeBody, user: CurrentUser = Depends(require_editor)):
    from code0.builds.routes import detail_dict

    repo = service.validate_repo(body.repo)
    request = service.validate_request(body.request)
    if body.notify is not None and not isinstance(body.notify, bool):
        raise AppError("validation", "notify must be true or false.", detail={"field": "notify"})
    with session_scope() as s:
        row = _user_row(s, user)
        try:
            build = service.start_change(s, row, repo, request, notify=body.notify)
        except GitHubAccessError as e:
            raise access.to_app_error(e) from None
        s.flush()
        out = detail_dict(s, build, user)
    _dispatch_soon()
    return JSONResponse(out, status_code=201)


@router.post("/api/builds/{build_id}/plan/approve", status_code=202)
def approve_plan(build_id: str, body: ApproveBody, user: CurrentUser = Depends(require_editor)):
    from code0.builds.routes import detail_dict

    version = body.plan_version
    if isinstance(version, bool) or not isinstance(version, int):
        raise AppError("validation", "Send the plan_version you are approving.",
                       detail={"field": "plan_version"})
    with session_scope() as s:
        _change_build(s, user, build_id)                                  # 404 before any lock
        build = _change_build(s, user, build_id, for_update=True)
        row = _user_row(s, user)
        try:
            service.approve_plan(s, build, row, version)
        except GitHubAccessError as e:
            raise access.to_app_error(e) from None
        s.flush()
        out = detail_dict(s, build, user)
    _dispatch_soon()
    return JSONResponse(out, status_code=202)


@router.post("/api/builds/{build_id}/plan/revise", status_code=202)
def revise_plan(build_id: str, body: ReviseBody, user: CurrentUser = Depends(require_editor)):
    from code0.builds.routes import detail_dict

    feedback = body.feedback
    if not isinstance(feedback, str):
        raise AppError("validation", "Say what should change in the plan.", detail={"field": "feedback"})
    if len(feedback) > service.FEEDBACK_RAW_MAX:         # before any cleaning or row lock
        raise AppError("validation", f"Write your feedback in {service.FEEDBACK_MIN}–{service.FEEDBACK_MAX} "
                       "characters.", detail={"field": "feedback", "length": len(feedback)})
    with session_scope() as s:
        _change_build(s, user, build_id)
        build = _change_build(s, user, build_id, for_update=True)
        row = _user_row(s, user)
        service.revise_plan(s, build, row, feedback)
        s.flush()
        out = detail_dict(s, build, user)
    _dispatch_soon()
    return JSONResponse(out, status_code=202)


def start(app: FastAPI) -> None:
    """No lifespan work in R3-E."""


def stop(app: FastAPI) -> None:
    """No lifespan work in R3-E."""
