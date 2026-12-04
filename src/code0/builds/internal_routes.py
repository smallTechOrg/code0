"""Internal ask-bridge API + the worker's "finished" nudge (spec/api.md → Internal; spec/agent.md §5).

Auth ``bridge``: ``Authorization: Bearer <per-build token>``; the token's SHA-256 is compared in
constant time with ``builds.bridge_token_hash``. Valid only while the build is non-terminal; any
failure (missing/wrong token, unknown or finished build) → 401 ``unauthenticated`` with no hint
which part was wrong.

``POST /internal/builds/{id}/finished`` also accepts the token of a build that has just ended (its
hash is kept as ``retired:<sha256>``, see ``queue.retire_token``) for ``FINISHED_WINDOW_S`` after
``finished_at``; it runs ``Dispatcher.dispatch_next()`` so the next queued build starts at once and answers
``{"started": <count>}`` (never build ids — they may belong to other tenants). Phase 3 (3B): it then
runs one bounded ``notify.outbox.sweep(build_id=<caller>)`` (≤ 5 s, the calling build's due rows first)
before answering, so the whole call stays well inside the worker's 10 s client timeout
(``worker/token.py``).
"""

from __future__ import annotations

import hmac
from datetime import UTC, timedelta
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from code0 import questions
from code0.db.engine import session_scope
from code0.db.models import TERMINAL_STATUSES, Build, QuestionCard, User, utcnow
from code0.errors import AppError
from code0.logging import get_logger
from code0.notify import outbox as notify_outbox

from . import queue

log = get_logger("code0.builds")

router = APIRouter(prefix="/internal")

FINISHED_WINDOW_S = 3600.0
NOTIFY_SWEEP_BUDGET_S = 5.0     # < half the worker's 10 s /finished timeout


def _supplied_hash(request: Request) -> str:
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    return queue.hash_token(token.strip()) if scheme.lower() == "bearer" and token.strip() else ""


def _authorize(s: Session, request: Request, build_id: str) -> Build:
    supplied = _supplied_hash(request)
    # Verify the token with a plain read first: an unauthenticated caller must never take (or wait
    # on) the build's FOR UPDATE row lock.
    expected = s.execute(select(Build.bridge_token_hash).where(Build.id == build_id)).scalar_one_or_none()
    if not hmac.compare_digest(supplied or "-", expected or "--"):
        raise AppError("unauthenticated", "Invalid build token.")
    build = queue.lock_build(s, build_id)
    if build is None or build.status in TERMINAL_STATUSES or build.bridge_token_hash != expected:
        raise AppError("unauthenticated", "Invalid build token.")
    return build


def _card_state(s: Session, card: QuestionCard) -> dict[str, Any]:
    name = None
    if card.answered_by is not None:
        user = s.get(User, card.answered_by)
        name = user.name if user else None
    return {"status": card.status, "answers": card.answers, "answered_by_name": name}


@router.post("/builds/{build_id}/questions", status_code=201)
async def create_question(build_id: str, request: Request):
    try:
        payload = await request.json()
    except ValueError:
        payload = None
    return await run_in_threadpool(_create_question, build_id, request, payload)


def _create_question(build_id: str, request: Request, payload: Any):
    with session_scope() as s:
        build = _authorize(s, request, build_id)
        try:
            data = questions.AskUserInput.model_validate(payload)
        except ValidationError as e:
            raise AppError("validation", questions.ask_user_input_problem(e)) from None
        card = queue.open_build_question(s, build, data)
        return JSONResponse({"card_id": str(card.id), "deadline_at": card.deadline_at.astimezone(UTC).isoformat()},
                            status_code=201)


@router.get("/builds/{build_id}/questions/{card_id}")
def get_question(build_id: str, card_id: str, request: Request):
    with session_scope() as s:
        _authorize(s, request, build_id)
        card = questions.get_card(s, build_id, card_id)
        if card is None:
            raise AppError("not_found", "Question card not found.")
        return _card_state(s, card)


@router.post("/builds/{build_id}/questions/{card_id}/assume")
def assume(build_id: str, card_id: str, request: Request):
    with session_scope() as s:
        build = _authorize(s, request, build_id)
        card = questions.get_card(s, build_id, card_id)
        if card is None:
            raise AppError("not_found", "Question card not found.")
        card, changed = questions.assume_defaults(s, card, None)
        if changed:
            queue.record_assumed(s, build, card, None)
        return _card_state(s, card)


@router.post("/builds/{build_id}/finished")
async def finished(build_id: str, request: Request):
    return await run_in_threadpool(_finished, build_id, request)


def _notify_sweep(build_id: str) -> None:
    """Phase 3 (3B): one bounded notification sweep before answering, so a scaled-to-zero service
    sends the ``succeeded``/``failed`` notification while this request holds CPU. Never fails the call."""
    try:
        notify_outbox.sweep(budget_s=NOTIFY_SWEEP_BUDGET_S, build_id=build_id)
    except Exception as exc:  # noqa: BLE001 — notifications never block or fail a build
        log.warning("notify_sweep_failed", extra={"build_id": build_id,
                                                  "error_type": type(exc).__name__})


def _finished(build_id: str, request: Request):
    supplied = _supplied_hash(request) or "-"
    with session_scope() as s:
        row = s.execute(select(Build.bridge_token_hash, Build.status, Build.finished_at)
                        .where(Build.id == build_id)).one_or_none()
    expected = (row.bridge_token_hash if row else None) or "--"
    ok = hmac.compare_digest(supplied, expected)
    if not ok and expected.startswith(queue.RETIRED_PREFIX):
        recent = (row.finished_at is not None
                  and utcnow() - row.finished_at <= timedelta(seconds=FINISHED_WINDOW_S))
        ok = hmac.compare_digest(supplied, expected[len(queue.RETIRED_PREFIX):]) and recent
    if not ok:
        raise AppError("unauthenticated", "Invalid build token.")
    dispatcher = getattr(request.app.state, "dispatcher", None)
    if dispatcher is None:  # app without lifespan (e.g. a bare test client)
        from .runner import get_runner

        dispatcher = queue.Dispatcher(get_runner())
    started = dispatcher.dispatch_next()
    _notify_sweep(build_id)
    # Only a count: the dispatcher may have started other tenants' builds, whose ids are not the
    # caller's business.
    return {"started": len(started)}
