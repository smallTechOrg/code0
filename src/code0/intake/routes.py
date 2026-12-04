"""Slice 1C routes + lifespan (spec/api.md → Builds).

- ``POST /api/builds`` itself lives in ``code0.builds.routes`` (1D); it runs every callable in
  ``code0.builds.queue.ON_BUILD_CREATED`` as a background task. ``start(app)`` registers
  ``on_build_created`` there (and ``stop`` removes it), so the live app asks round 1 (or, for
  "Just build it", the brief) right after the build is created.
- ``POST /api/builds/{id}/intake/retry`` (editor) re-runs the round whose card is in ``error`` → 202.
- Answers to intake cards go through 1D's public answer endpoint; the intake loop (``loop.py``,
  started here) notices them and runs the next round.
"""

from __future__ import annotations

from fastapi import APIRouter, BackgroundTasks, Depends, FastAPI
from fastapi.responses import JSONResponse

from code0.auth.routes import require_editor
from code0.auth.sessions import CurrentUser
from code0.builds import queue
from code0.db.engine import session_scope
from code0.errors import AppError

from . import service
from .loop import IntakeLoop

router = APIRouter()


def on_build_created(build_id: str) -> None:
    """``ON_BUILD_CREATED`` hook: first round (or the skip-intake brief), in the request's
    background task. Safe to race with the loop tick — ``run_round`` is single-flight."""
    service.run_round(build_id)


def register_hook() -> None:
    if on_build_created not in queue.ON_BUILD_CREATED:
        queue.ON_BUILD_CREATED.append(on_build_created)


def unregister_hook() -> None:
    while on_build_created in queue.ON_BUILD_CREATED:
        queue.ON_BUILD_CREATED.remove(on_build_created)


@router.post("/api/builds/{build_id}/intake/retry", status_code=202)
def retry(build_id: str, background: BackgroundTasks,
          user: CurrentUser = Depends(require_editor)):
    with session_scope() as s:
        build = queue.lock_build(s, build_id)
        if build is None or build.tenant != user.tenant:
            raise AppError("not_found", "Build not found.")
        service.request_retry(s, build)
    if service.in_flight(build_id):
        raise AppError("conflict", "code0 is already preparing these questions.")
    background.add_task(service.run_round, build_id, retry=True)
    return JSONResponse({"ok": True, "build_id": build_id}, status_code=202)


async def start(app: FastAPI) -> None:
    register_hook()
    intake_loop = IntakeLoop()
    app.state.intake_loop = intake_loop
    await intake_loop.start()


async def stop(app: FastAPI) -> None:
    unregister_hook()
    intake_loop = getattr(app.state, "intake_loop", None)
    if intake_loop is not None:
        await intake_loop.stop()
