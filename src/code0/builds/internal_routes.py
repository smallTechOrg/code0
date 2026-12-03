"""Internal ask-bridge API (spec/api.md → Internal; spec/agent.md §5).

Auth ``bridge``: ``Authorization: Bearer <per-build token>``; the token's SHA-256 is compared in
constant time with ``builds.bridge_token_hash``. Valid only while the build is non-terminal; any
failure (missing/wrong token, unknown or finished build) → 401 ``unauthenticated`` with no hint
which part was wrong.
"""

from __future__ import annotations

import hmac
from datetime import UTC
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from code0 import questions
from code0.db.engine import session_scope
from code0.db.models import TERMINAL_STATUSES, Build, QuestionCard, User
from code0.errors import AppError

from . import queue

router = APIRouter(prefix="/internal")


def _authorize(s: Session, request: Request, build_id: str) -> Build:
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    supplied = queue.hash_token(token.strip()) if scheme.lower() == "bearer" and token.strip() else ""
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
