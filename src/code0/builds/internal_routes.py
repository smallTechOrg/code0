"""Internal API: the ask bridge, the worker's "finished" nudge, and (Phase 4, slice 4B) the worker's
whole interface (spec/api.md → Internal; "Phase 4 — the worker's whole interface"; spec/agent.md §5, §4.9).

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

**Phase 4 (B3) — the worker's interface.** ``POST …/claim`` takes the one-time claim code as its
bearer (``builds/worker_ops.claim``; refused → 403 ``forbidden``, no hint which check failed). Every
other worker endpoint takes the bridge token and acts only on the build in the path: a token for
another build (or none) → 401 ``unauthenticated``; the build's own *retired* token (the build has
ended) → 409 ``conflict``, except ``GET …/state`` (answers) and ``/finished`` (above). The write
endpoints (heartbeat, events, session, claude-status, transition, storage grants, checkpoint) also
answer 409 for a build not holding its slot (e.g. re-queued for resume, whose token is cleared too). Heartbeat,
events (idempotent by ``idem``), session id, Claude status, transitions and storage grants are
implemented in ``builds/worker_ops.py``; local blob URLs in ``storage/grants.py``.

**Phase 5 (5F, H3 + M8).** The claim's ``build`` carries ``after_limit`` (this start resumes a build
parked by a usage-limit pause; the claim clears ``parked_at``). ``POST …/transition`` goes through
``builds.lifecycle`` (a disallowed edge → ``{applied: false, status}``); ``{to: "paused"}`` answers
``exit: true`` and ``{to: "parked"}`` clears the bridge token, after which the exiting worker's token
answers 401.

**Phase 5 (5G, H5/H2).** ``POST …/checkpoint {head}`` — the worker's uploader stored
``builds/<id>/repo.bundle`` → 204 and ``bundle_kind = 'repo'`` (``worker_ops.register_checkpoint``; a
malformed ``head`` → 422). Slot-holding rule as the other write endpoints.
"""

from __future__ import annotations

import hmac
from datetime import UTC, timedelta
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from code0 import questions
from code0.config import get_settings
from code0.db.engine import session_scope
from code0.db.models import SLOT_STATUSES, TERMINAL_STATUSES, Build, QuestionCard, User, utcnow
from code0.errors import AppError
from code0.logging import get_logger
from code0.notify import outbox as notify_outbox
from code0.tokens import hash_token
from code0.storage import grants as storage_grants

from . import queue, worker_ops

log = get_logger("code0.builds")

router = APIRouter(prefix="/internal")
router.include_router(storage_grants.router)   # GET/PUT /internal/blob/{key:path} (local storage only)

FINISHED_WINDOW_S = 3600.0
_PARKED = ("awaiting_approval", "publishing")   # R3: non-slot, non-terminal statuses with a retired token
PUBLISH_BUDGET_S = 240.0
NOTIFY_SWEEP_BUDGET_S = 5.0     # < half the worker's 10 s /finished timeout


def _supplied_hash(request: Request) -> str:
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    return hash_token(token.strip()) if scheme.lower() == "bearer" and token.strip() else ""


def _authorize(s: Session, request: Request, build_id: str) -> Build:
    supplied = _supplied_hash(request)
    # Verify the token with a plain read first: an unauthenticated caller must never take (or wait
    # on) the build's FOR UPDATE row lock.
    expected = s.execute(select(Build.bridge_token_hash).where(Build.id == build_id)).scalar_one_or_none()
    if not hmac.compare_digest(supplied or "-", expected or "--"):
        raise AppError("unauthenticated", "Invalid build token.")
    build = queue.lock_build(s, build_id)
    # Only a build holding its slot asks questions: a terminal build, or one re-queued for resume
    # whose old execution is still alive (a zombie), is refused.
    if build is None or build.status not in SLOT_STATUSES or build.bridge_token_hash != expected:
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


def _publish_first(build_id: str, status: str | None) -> None:
    """R3-G: a ``publishing`` repo change is published before this call answers (the worker waits up to 300 s;
    ``/finished`` may be posted again meanwhile — ``run_once`` is single-flight and idempotent). Problems are
    recorded on the change, never in the response."""
    if status != "publishing":
        return
    try:
        from code0.repo import publish

        publish.run_once(build_id, budget_s=PUBLISH_BUDGET_S)
    except Exception as exc:  # noqa: BLE001 — a publish problem never fails the worker's nudge
        log.warning("publish_from_finished_failed", extra={"build_id": build_id,
                                                           "error_type": type(exc).__name__})


def _finished(build_id: str, request: Request):
    supplied = _supplied_hash(request) or "-"
    with session_scope() as s:
        row = s.execute(select(Build.bridge_token_hash, Build.status, Build.finished_at, Build.updated_at)
                        .where(Build.id == build_id)).one_or_none()
    expected = (row.bridge_token_hash if row else None) or "--"
    ok = hmac.compare_digest(supplied, expected)
    if not ok and expected.startswith(queue.RETIRED_PREFIX):
        # R3: a repo change parked in awaiting_approval / publishing has no finished_at; its token was
        # retired at the status change (``updated_at``)
        ended_at = row.finished_at or (row.updated_at if row.status in _PARKED else None)
        recent = (ended_at is not None
                  and utcnow() - ended_at <= timedelta(seconds=FINISHED_WINDOW_S))
        ok = hmac.compare_digest(supplied, expected[len(queue.RETIRED_PREFIX):]) and recent
    if not ok:
        raise AppError("unauthenticated", "Invalid build token.")
    _publish_first(build_id, row.status)
    dispatcher = getattr(request.app.state, "dispatcher", None)
    if dispatcher is None:  # app without lifespan (e.g. a bare test client)
        from .runner import get_runner

        dispatcher = queue.Dispatcher(get_runner())
    started = dispatcher.dispatch_next()
    _notify_sweep(build_id)
    # Only a count: the dispatcher may have started other tenants' builds, whose ids are not the
    # caller's business.
    return {"started": len(started)}


# ---- Phase 4 (4B): the worker's whole interface ----------------------------------------------------------


def _bearer(request: Request) -> str:
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    return token.strip() if scheme.lower() == "bearer" else ""


def _worker_auth(s: Session, request: Request, build_id: str, *, lock: bool = True,
                 allow_ended: bool = False, slot_only: bool = False) -> Build:
    """The build's live bridge token → the (locked) non-terminal build. Its retired token → 409
    ``conflict`` (the build ended), or the build when ``allow_ended``. Anything else → 401.

    ``slot_only`` (every worker *write*): the build must also hold its login pool's slot (running /
    waiting / paused) — a build that was re-queued for resume while an old execution lingered
    answers 409, so that zombie can never write to the build its successor will run."""
    supplied = _supplied_hash(request) or "-"
    expected = s.execute(select(Build.bridge_token_hash).where(Build.id == build_id)).scalar_one_or_none()
    expected = expected or "--"
    live = hmac.compare_digest(supplied, expected)
    retired = expected.startswith(queue.RETIRED_PREFIX) and hmac.compare_digest(
        supplied, expected[len(queue.RETIRED_PREFIX):])
    if not (live or retired):
        raise AppError("unauthenticated", "Invalid build token.")
    build = queue.lock_build(s, build_id) if lock else s.get(Build, build_id)
    if build is None or build.bridge_token_hash != (expected if expected != "--" else None):
        raise AppError("unauthenticated", "Invalid build token.")
    if (retired or build.status in TERMINAL_STATUSES) and not allow_ended:
        raise AppError("conflict", "This build has ended.", detail={"status": build.status})
    if slot_only and build.status not in SLOT_STATUSES:
        raise AppError("conflict", "This build is not running.", detail={"status": build.status})
    return build


async def _json(request: Request) -> Any:
    try:
        return await request.json()
    except ValueError:
        return None


@router.post("/builds/{build_id}/claim")
async def claim_build(build_id: str, request: Request):
    payload = await _json(request)
    return await run_in_threadpool(_claim, build_id, _bearer(request), payload)


def _claim(build_id: str, code: str, payload: Any):
    execution = payload.get("execution") if isinstance(payload, dict) else None
    # Plain read first: a wrong code must never take (or wait on) the build's row lock.
    with session_scope() as s:
        stored = s.execute(select(Build.claim_hash).where(Build.id == build_id)).scalar_one_or_none()
    if not code or not worker_ops.claim_matches(stored, code):
        log.warning("worker_claim_refused", extra={"build_id": build_id, "reason": "bad_code"})
        raise AppError("forbidden", "Claim refused.")
    try:
        with session_scope() as s:
            return worker_ops.claim(s, build_id, code, execution)
    except worker_ops.ClaimRefused:
        raise AppError("forbidden", "Claim refused.") from None


@router.post("/builds/{build_id}/heartbeat")
def worker_heartbeat(build_id: str, request: Request):
    with session_scope() as s:
        build = _worker_auth(s, request, build_id, slot_only=True)
        return worker_ops.heartbeat(build)


@router.get("/builds/{build_id}/state")
def worker_state(build_id: str, request: Request):
    with session_scope() as s:
        build = _worker_auth(s, request, build_id, lock=False, allow_ended=True)
        return worker_ops.state(build)


@router.post("/builds/{build_id}/events")
async def worker_events(build_id: str, request: Request):
    payload = await _json(request)
    return await run_in_threadpool(_worker_events, build_id, request, payload)


def _worker_events(build_id: str, request: Request, payload: Any):
    if not isinstance(payload, dict):
        raise AppError("validation", "Send {events: [...], stage?}.")
    with session_scope() as s:
        build = _worker_auth(s, request, build_id, slot_only=True)
        last = worker_ops.append_events(s, build, payload.get("events") or [], payload.get("stage"))
        return {"last_seq": last}


@router.get("/builds/{build_id}/events")
def worker_events_since(build_id: str, request: Request, since: int = 0):
    with session_scope() as s:
        _worker_auth(s, request, build_id, lock=False)
        return {"events": worker_ops.events_since(s, build_id, since)}


@router.post("/builds/{build_id}/session", status_code=204)
async def worker_session(build_id: str, request: Request):
    payload = await _json(request)
    await run_in_threadpool(_worker_session, build_id, request, payload)
    return Response(status_code=204)


def _worker_session(build_id: str, request: Request, payload: Any) -> None:
    with session_scope() as s:
        build = _worker_auth(s, request, build_id, slot_only=True)
        worker_ops.set_session(build, payload.get("claude_session_id") if isinstance(payload, dict)
                               else None)


@router.post("/builds/{build_id}/claude-status")
async def worker_claude_status(build_id: str, request: Request):
    payload = await _json(request)
    return await run_in_threadpool(_worker_claude_status, build_id, request, payload)


def _worker_claude_status(build_id: str, request: Request, payload: Any):
    with session_scope() as s:
        build = _worker_auth(s, request, build_id, slot_only=True)
        worker_ops.claude_status(s, build, payload)
        return {"ok": True}


@router.post("/builds/{build_id}/transition")
async def worker_transition(build_id: str, request: Request):
    payload = await _json(request)
    return await run_in_threadpool(_worker_transition, build_id, request, payload)


def _worker_transition(build_id: str, request: Request, payload: Any):
    with session_scope() as s:
        build = _worker_auth(s, request, build_id, slot_only=True)
        return worker_ops.transition(s, build, payload)


@router.post("/builds/{build_id}/checkpoint", status_code=204)
async def worker_checkpoint(build_id: str, request: Request):
    """Phase 5 (H5/H2): the worker's uploader stored ``repo.bundle`` → ``bundle_kind = 'repo'``."""
    payload = await _json(request)
    await run_in_threadpool(_worker_checkpoint, build_id, request, payload)
    return Response(status_code=204)


def _worker_checkpoint(build_id: str, request: Request, payload: Any) -> None:
    with session_scope() as s:
        build = _worker_auth(s, request, build_id, slot_only=True)
        worker_ops.register_checkpoint(build, payload.get("head") if isinstance(payload, dict) else None)


@router.post("/builds/{build_id}/storage/grants")
async def worker_grants(build_id: str, request: Request):
    payload = await _json(request)
    base_url = str(request.base_url)
    return await run_in_threadpool(_worker_grants, build_id, request, payload, base_url)


def _worker_grants(build_id: str, request: Request, payload: Any, base_url: str):
    with session_scope() as s:
        _worker_auth(s, request, build_id, lock=False, slot_only=True)
    ops = storage_grants.parse_ops(payload)
    from code0.storage import StorageError, get_storage

    try:
        granted = storage_grants.issue(get_storage(), build_id, ops,
                                       ttl_s=get_settings().signed_url_ttl_s, base_url=base_url)
    except storage_grants.GrantRefused:
        raise AppError("forbidden", "That storage key is outside this build.") from None
    except StorageError as e:
        log.warning("grant_failed", extra={"build_id": build_id, "error": e.__class__.__name__})
        raise AppError("internal", "Storage is unavailable.", status=503) from None
    return {"grants": [storage_grants.grant_dict(g) for g in granted]}
