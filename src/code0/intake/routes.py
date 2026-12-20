"""Slice 1C routes + lifespan (spec/api.md → Builds).

- ``POST /api/builds`` (spec/api.md: slice "1C (3A, 4C)"; moved here from ``code0.builds.routes`` in
  3A) creates the build through ``queue.create_build``, applies the Phase-3 options (``notify``,
  ``answer_timeout_min``; ``intake.service.apply_create_options``) and runs every callable in
  ``code0.builds.queue.ON_BUILD_CREATED`` on the intake executor (no ``BackgroundTasks``). ``start(app)`` registers
  ``on_build_created`` there (and ``stop`` removes it), so the live app asks round 1 (or, for
  "Just build it", the brief) right after the build is created. Phase 4 (4C): a tenant without a
  Claude login gets 409 ``conflict`` "No Claude login for this team yet…" before any row is written
  (``code0.tenants.service.require_claude_login``).
- ``POST /api/builds/{id}/intake/retry`` (editor) re-runs the round whose card is in ``error`` → 202.
- Answers to intake cards go through 1D's public answer endpoint; the intake loop (``loop.py``,
  started here) notices them and runs the next round.
"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, field_validator

from code0.auth.routes import require_editor
from code0.auth.sessions import CurrentUser
from code0.config import get_settings
from code0.builds import queue
from code0.builds import routes as builds_routes
from code0.db.engine import session_scope
from code0.db.models import Scope
from code0.errors import AppError
from code0.logging import get_logger

from . import service
from .loop import IntakeLoop, shutdown, submit

log = get_logger("code0.intake.routes")
router = APIRouter()


def on_build_created(build_id: str) -> None:
    """``ON_BUILD_CREATED`` hook: queue the first round (or the skip-intake brief) on the intake
    executor — never blocks the caller. Safe to race with the loop tick — rounds are single-flight."""
    submit(build_id)


def register_hook() -> None:
    if on_build_created not in queue.ON_BUILD_CREATED:
        queue.ON_BUILD_CREATED.append(on_build_created)


def unregister_hook() -> None:
    while on_build_created in queue.ON_BUILD_CREATED:
        queue.ON_BUILD_CREATED.remove(on_build_created)


class CreateBody(BaseModel):
    model_config = ConfigDict(extra="ignore")
    idea: str
    scope: Literal["phase1", "full"] = "phase1"
    skip_intake: bool = False
    notify: bool | None = None                 # None → the person's notify_default (Phase 3)
    answer_timeout_min: float | None = None    # one of ANSWER_TIMEOUT_CHOICES or null (Phase 3)

    @field_validator("notify", mode="before")
    @classmethod
    def _strict_notify(cls, v: Any) -> Any:
        if v is not None and not isinstance(v, bool):
            raise ValueError("notify must be true or false")
        return v

    @field_validator("answer_timeout_min", mode="before")
    @classmethod
    def _timeout_choice(cls, v: Any) -> Any:
        return service.validate_answer_timeout(v)


@router.post("/api/builds", status_code=201)
def create_build(body: CreateBody, user: CurrentUser = Depends(require_editor)):
    service.require_claude_login(user.tenant)   # 4C: 409 before anything is stored
    with session_scope() as s:
        build = queue.create_build(s, user, body.idea, Scope(body.scope).value, body.skip_intake)
        service.apply_create_options(s, build, user.user_id, notify=body.notify,
                                     answer_timeout_min=body.answer_timeout_min)
        s.flush()
        out = builds_routes.detail_dict(s, build)
    for hook in list(queue.ON_BUILD_CREATED):
        try:
            hook(out["id"])
        except Exception:  # noqa: BLE001 — the loop picks up anything missed
            log.error("build_created_hook_failed", extra={"build_id": out["id"]}, exc_info=True)
    return out


@router.post("/api/builds/{build_id}/intake/retry", status_code=202)
def retry(build_id: str, user: CurrentUser = Depends(require_editor)):
    with session_scope() as s:
        build = queue.lock_build(s, build_id)
        if build is None or build.tenant != user.tenant:
            raise AppError("not_found", "Build not found.")
        service.request_retry(s, build)
    if service.in_flight(build_id):
        raise AppError("conflict", "code0 is already preparing these questions.")
    submit(build_id, retry=True)
    return JSONResponse({"ok": True, "build_id": build_id}, status_code=202)


async def start(app: FastAPI) -> None:
    register_hook()
    if not get_settings().in_process_loops:    # R1-S: production = request-driven only
        return
    intake_loop = IntakeLoop()
    app.state.intake_loop = intake_loop
    await intake_loop.start()


async def stop(app: FastAPI) -> None:
    unregister_hook()
    intake_loop = getattr(app.state, "intake_loop", None)
    if intake_loop is not None:
        await intake_loop.stop()
    shutdown()    # ``submit`` may have created the executor lazily
