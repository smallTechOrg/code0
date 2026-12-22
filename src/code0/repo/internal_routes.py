"""``POST /internal/builds/{id}/repo-plan`` (R3-E) and ``…/repo-result`` (R3-F) for the worker.

Auth is the per-build bridge token like every other worker endpoint (``builds.internal_routes._worker_auth``:
another build's token or none → 401; the build must hold its slot, else 409). ``repo-plan`` is only for a
``repo_change`` build whose next session is the plan session (else 409); the service re-validates the plan
(422 with the error list — the worker's repair round), stores it and parks the build in
``awaiting_approval``, which retires the token and frees the slot. The worker then calls ``/finished``.
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, FastAPI, Request
from starlette.concurrency import run_in_threadpool

from code0.builds.internal_routes import _worker_auth
from code0.db.engine import session_scope
from code0.errors import AppError
from code0.logging import get_logger

from . import service

log = get_logger("code0.repo.internal")

router = APIRouter(prefix="/internal")

PLAN_BODY_MAX = 1024 * 1024      # 1 MiB
RESULT_KEY_HEADER = "X-Code0-Result-Key"
RESULT_BODY_MAX = 256 * 1024     # a RepoResult is a few KB (summary ≤ 1500, tail ≤ 8000, ≤ 5 shot pairs)


async def _body(request: Request, cap: int) -> Any:
    raw = await request.body()
    if len(raw) > cap:
        raise AppError("payload_too_large", "That request is too large.")
    try:
        return json.loads(raw or b"null")
    except ValueError:
        return None


@router.post("/builds/{build_id}/repo-plan")
async def repo_plan(build_id: str, request: Request):
    payload = await _body(request, PLAN_BODY_MAX)
    return await run_in_threadpool(_repo_plan, build_id, request, payload)


def _repo_plan(build_id: str, request: Request, payload: Any):
    with session_scope() as s:
        build = _worker_auth(s, request, build_id, slot_only=True)
        if not isinstance(payload, dict):
            raise AppError("validation", "Send {plan, detected_test, mock_key, mock_note}.")
        if build.kind != "repo_change":
            raise AppError("conflict", "This build is not a repo change.", detail={"status": build.status})
        version = service.record_plan(s, build, payload)
        return {"plan_version": version}


@router.post("/builds/{build_id}/repo-result")
async def repo_result(build_id: str, request: Request):
    payload = await _body(request, RESULT_BODY_MAX)
    published = await run_in_threadpool(_repo_result, build_id, request, payload)
    if not published:     # committed as cancelled; the worker treats the 409 as "the build ended"
        raise AppError("conflict", "This build was cancelled.", detail={"reason": "cancelled"})
    return {}


def _repo_result(build_id: str, request: Request, payload: Any):
    with session_scope() as s:
        build = _worker_auth(s, request, build_id, slot_only=True)
        if build.kind != "repo_change":
            raise AppError("conflict", "This build is not a repo change.", detail={"status": build.status})
        if not service.result_key_ok(build, request.headers.get(RESULT_KEY_HEADER)):
            raise AppError("unauthenticated", "Invalid result key.")
        return service.record_result(s, build, payload)


def start(app: FastAPI) -> None:
    """No lifespan work."""


def stop(app: FastAPI) -> None:
    """No lifespan work."""
