"""``POST /internal/asks/{id}/claim`` and ``POST /internal/asks/{id}/answer`` for the code-question worker (Round 2 R4,
slice R4-D; spec/api.md → "Internal — code questions").

Both answer only for the ask in the path: the claim code / ask token is bound to one ask id and stored as a SHA-256.
Another ask's code or token is refused exactly like a wrong one (claim → 403 with no hint, answer → 401). Bodies are
at most 256 KiB (413 above). The answer needs a ``running`` question (else 409); the question's own retired token →
409 as well, anything else → 401.
"""

from __future__ import annotations

import hmac
import json
from typing import Any

from fastapi import APIRouter, FastAPI, Request
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from code0.db.engine import session_scope
from code0.db.models import AskStatus, CodeAsk
from code0.errors import AppError
from code0.logging import get_logger
from code0.tokens import hash_token

from . import service

log = get_logger("code0.asks.internal")

router = APIRouter(prefix="/internal")

BODY_MAX = 256 * 1024


async def _body(request: Request) -> Any:
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > BODY_MAX:
        raise AppError("payload_too_large", "That request is too large.")
    raw = b""
    async for chunk in request.stream():      # stop reading once past the cap
        raw += chunk
        if len(raw) > BODY_MAX:
            raise AppError("payload_too_large", "That request is too large.")
    try:
        return json.loads(raw or b"null")
    except ValueError:
        return None


def _bearer(request: Request) -> str:
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    return token.strip() if scheme.lower() == "bearer" else ""


@router.post("/asks/{ask_id}/claim")
async def claim_ask(ask_id: str, request: Request):
    payload = await _body(request)
    return await run_in_threadpool(_claim, ask_id, _bearer(request), payload)


def _claim(ask_id: str, code: str, payload: Any):
    execution = payload.get("execution") if isinstance(payload, dict) else None
    # a plain read first: a wrong code never takes (or waits on) the question's row lock
    with session_scope() as s:
        stored = s.execute(select(CodeAsk.claim_hash).where(CodeAsk.id == ask_id)).scalar_one_or_none()
    from code0.builds import worker_ops

    if not code or not worker_ops.claim_matches(stored, code):
        log.warning("ask_claim_refused", extra={"ask_id": ask_id, "reason": "bad_code"})
        raise AppError("forbidden", "Claim refused.")
    try:
        with session_scope() as s:
            return service.record_claim(s, ask_id, code, execution)
    except service.ClaimRefused:
        raise AppError("forbidden", "Claim refused.") from None


@router.post("/asks/{ask_id}/answer")
async def answer_ask(ask_id: str, request: Request):
    payload = await _body(request)
    await run_in_threadpool(_answer, ask_id, _bearer(request), payload)
    return {}


def _answer(ask_id: str, token: str, payload: Any) -> None:
    supplied = hash_token(token) if token else "-"
    with session_scope() as s:
        expected = s.execute(select(CodeAsk.token_hash).where(CodeAsk.id == ask_id)).scalar_one_or_none() or "--"
        live = hmac.compare_digest(supplied, expected)
        retired = expected.startswith(service.RETIRED) and hmac.compare_digest(
            supplied, expected[len(service.RETIRED):])
        if not (live or retired):
            raise AppError("unauthenticated", "Invalid token.")
        ask = s.get(CodeAsk, ask_id, with_for_update=True)
        if ask is None or ask.token_hash != expected:
            raise AppError("unauthenticated", "Invalid token.")
        if retired or ask.status != AskStatus.running.value:
            raise AppError("conflict", "This question has ended.", detail={"status": ask.status})
        service.record_answer(s, ask, payload)


def start(app: FastAPI) -> None:
    """No lifespan work."""


def stop(app: FastAPI) -> None:
    """No lifespan work."""
