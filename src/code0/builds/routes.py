"""Slice 1D routes — builds API, SSE timeline, answers, cancel, Claude status (spec/api.md).

``POST /api/builds`` is served by ``code0.intake.routes`` (spec/api.md lists it as slice "1C (3A, 4C)");
it serialises its 201 body with ``detail_dict`` from here. Phase 3 (3A) adds the BuildSummary /
BuildDetail fields ``notify``, ``retry_count``, ``partial_demo_url`` / ``answer_timeout_min``,
``answer_timeout_custom``, ``max_retries``, ``can_retry``, ``hints``, ``partial_demo``. Phase 4 (4A)
adds BuildSummary ``revision``, ``root_build_id``, ``parent_build_id``, ``origin`` and BuildDetail
``change_request``, ``lineage``, ``latest_revision_id``, ``can_iterate``, ``exports``,
``github_available``, ``download_url`` (``phase4_detail``).

The ``/internal/...`` ask-bridge endpoints live in ``internal_routes.py`` and are included here.
Lifespan: ``start(app)`` creates the dispatcher (recovery of orphaned builds, then a tick every
``queue.DISPATCH_INTERVAL_S``); ``stop(app)`` stops the loop — running workers are left alone (they
are their own process groups and the next start re-attaches by pid / heartbeat).

Responses never carry raw transcript text: only build fields, highlight titles/details, cards and
(for failed builds only) ``output_tail``.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, FastAPI, Query, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from code0 import events, questions
from code0.auth.routes import require_editor, require_viewer
from code0.auth.sessions import CurrentUser
from code0.claude import limits
from code0.config import Settings, effective_answer_timeout_min, get_settings
from code0.db.engine import session_scope
from code0.db.models import (
    TERMINAL_STATUSES,
    Build,
    BuildStatus,
    CardStatus,
    DemoStatus,
    Event,
    EventKind,
    Export,
    QuestionCard,
    User,
    utcnow,
)
from code0.demos import partial
from code0.demos import urls as demo_urls
from code0.errors import AppError
from code0.logging import get_logger
from code0.storage import StorageError, get_storage

from . import code, internal_routes, queue, timers
from .runner import get_runner

log = get_logger("code0.builds")

router = APIRouter()
router.include_router(internal_routes.router)

SSE_POLL_S = 1.0
SSE_PING_S = 15.0
SSE_CLOSE_AFTER_TERMINAL_S = 5.0
EXCERPT_MAX = 120
EXPORTS_IN_DETAIL = 5  # BuildDetail.exports: this lineage's newest exports


# ---- lifespan --------------------------------------------------------------------------------------


async def start(app: FastAPI) -> None:
    dispatcher = queue.Dispatcher(get_runner())
    app.state.dispatcher = dispatcher
    await dispatcher.start()


async def stop(app: FastAPI) -> None:
    dispatcher = getattr(app.state, "dispatcher", None)
    if dispatcher is not None:
        await dispatcher.stop()


# ---- serialisation ---------------------------------------------------------------------------------


def _iso(value) -> str | None:
    """Timestamps go out as UTC ISO-8601 (Postgres hands them back in the session's zone)."""
    return value.astimezone(UTC).isoformat() if value is not None else None


def _excerpt(text: str) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= EXCERPT_MAX else text[: EXCERPT_MAX - 1].rstrip() + "…"


def card_dict(card: QuestionCard, names: dict[Any, str]) -> dict[str, Any]:
    return {
        "id": str(card.id), "source": card.source, "round": card.round, "ack": card.ack,
        # intake cards' context holds only the internal ``usage_limit:<n>`` retry marker — never sent
        "context": card.context if card.source == "build" else None,
        "questions": card.questions, "status": card.status,
        "answers": card.answers,
        "answered_by": {"name": names.get(card.answered_by, "")} if card.answered_by else None,
        "deadline_at": _iso(card.deadline_at), "created_at": _iso(card.created_at),
        "answered_at": _iso(card.answered_at), "error": card.error,
    }


def summary_dict(build: Build, creator: User | None, position: int | None,
                 needs_you: bool, partial_demo: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "id": build.id, "title": build.title, "idea_excerpt": _excerpt(build.idea),
        "status": build.status, "stage": build.stage, "scope": build.scope,
        "created_by": {"name": creator.name if creator else "", "email": creator.email if creator else ""},
        "created_at": _iso(build.created_at), "queued_at": _iso(build.queued_at),
        "started_at": _iso(build.started_at), "finished_at": _iso(build.finished_at),
        "paused_seconds": build.paused_seconds or 0, "paused_until": _iso(build.paused_until),
        "queue_position": position, "needs_you": needs_you,
        # Phase 5: absolute on the demos origin (demos/urls.py)
        "demo_url": demo_urls.demo_url(build.id) if build.demo_status == DemoStatus.ready else None,
        # Phase 3
        "notify": bool(build.notify), "retry_count": build.retry_count or 0,
        "partial_demo_url": (partial_demo or {}).get("url"),
        # Phase 4
        "revision": build.revision or 1, "root_build_id": build.root_build_id or build.id,
        "parent_build_id": build.parent_build_id, "origin": build.origin,
    }


def hint_dict(entry: dict[str, Any]) -> dict[str, Any]:
    """A ``builds.hints`` entry for clients: the editor's uuid (``by``) is internal."""
    return {"hint": entry.get("hint"), "by_name": entry.get("by_name"), "at": entry.get("at"),
            "failure_kind": entry.get("failure_kind"), "failure_reason": entry.get("failure_reason")}


def phase3_detail(build: Build, partial_demo: dict[str, Any] | None,
                  settings: Settings | None = None) -> dict[str, Any]:
    """The BuildDetail fields Phase 3 adds (spec/api.md → Builds → "Phase 3 additions")."""
    settings = settings or get_settings()
    retry_count = build.retry_count or 0
    return {
        "answer_timeout_min": effective_answer_timeout_min(build.answer_timeout_min, settings),
        "answer_timeout_custom": build.answer_timeout_min is not None,
        "notify": bool(build.notify), "retry_count": retry_count,
        "max_retries": settings.max_retries,
        "can_retry": build.status == BuildStatus.failed and retry_count < settings.max_retries,
        "hints": [hint_dict(h) for h in build.hints or [] if isinstance(h, dict)],
        "partial_demo": partial_demo,
    }


def export_dict(row: Export) -> dict[str, Any]:
    """An ``exports`` row for BuildDetail (4E's ``GET …/exports/{id}`` adds ``finished_at``)."""
    return {"id": str(row.id), "status": row.status, "repo_full_name": row.repo_full_name,
            "repo_url": row.repo_url, "pushed_sha": row.pushed_sha, "error": row.error,
            "created_at": _iso(row.created_at)}


def has_bundle(build: Build, s=None) -> bool:
    """The build has code to download / iterate on (Phase 5, H2: ``builds.code.code_key`` — its
    ``repo.bundle``, else a revision's ``base.bundle``; no storage call once ``bundle_kind`` is known).
    A storage error reads as no code (logged): the detail page must still render."""
    if build.status == BuildStatus.intake:
        return False  # no worker has run yet
    try:
        return code.code_key(s, build, get_storage()) is not None
    except (StorageError, OSError):
        log.warning("bundle_check_failed", extra={"build_id": build.id}, exc_info=True)
        return False


def phase4_detail(s, build: Build, settings: Settings | None = None) -> dict[str, Any]:
    """The BuildDetail fields Phase 4 adds (spec/api.md → Builds → "Phase 4 additions").

    ``can_iterate`` covers the build-state rules of spec/agent.md §4.8 (terminal, code (``code_key``),
    the lineage's latest revision, no other revision of the lineage still running); the role and the
    tenant's Claude login are checked by ``POST /api/builds/{id}/iterate`` itself (4C/4D)."""
    settings = settings or get_settings()
    root = build.root_build_id or build.id
    rows = s.execute(select(Build, User).outerjoin(User, User.id == Build.created_by).where(
        Build.root_build_id == root, Build.tenant == build.tenant)
        .order_by(Build.revision, Build.created_at)).all()
    lineage = [{"id": b.id, "revision": b.revision, "change_request": b.change_request,
                "status": b.status, "created_at": _iso(b.created_at),
                "created_by": {"name": u.name if u else ""}} for b, u in rows]
    if not any(entry["id"] == build.id for entry in lineage):  # defensive: never an empty lineage
        lineage.append({"id": build.id, "revision": build.revision, "change_request":
                        build.change_request, "status": build.status,
                        "created_at": _iso(build.created_at), "created_by": {"name": ""}})
    latest_id = lineage[-1]["id"]
    lineage_busy = any(b.status not in TERMINAL_STATUSES for b, _ in rows if b.id != build.id)
    bundle = has_bundle(build, s)
    exports = s.execute(select(Export).where(Export.root_build_id == root)
                        .order_by(Export.created_at.desc(), Export.id.desc())
                        .limit(EXPORTS_IN_DETAIL)).scalars()
    return {
        "change_request": build.change_request,
        "lineage": lineage,
        "latest_revision_id": latest_id,
        "can_iterate": (build.status in TERMINAL_STATUSES and latest_id == build.id
                        and not lineage_busy and bundle),
        "exports": [export_dict(e) for e in exports],
        "github_available": settings.github_available,
        "download_url": f"/api/builds/{build.id}/download.zip" if bundle else None,
    }


def _user_names(s, ids) -> dict[Any, str]:
    ids = {i for i in ids if i is not None}
    if not ids:
        return {}
    return {u.id: u.name for u in s.execute(select(User).where(User.id.in_(ids))).scalars()}


def detail_dict(s, build: Build) -> dict[str, Any]:
    creator = s.get(User, build.created_by)
    cards = list(s.execute(select(QuestionCard).where(QuestionCard.build_id == build.id)
                           .order_by(QuestionCard.created_at, QuestionCard.id)).scalars())
    names = _user_names(s, [c.answered_by for c in cards])
    needs_you = any(c.status == CardStatus.pending for c in cards)
    evs = list(s.execute(select(Event).where(
        Event.build_id == build.id,
        Event.kind.in_([EventKind.stage.value, EventKind.status.value, EventKind.paused.value,
                        EventKind.resumed.value])).order_by(Event.seq)).scalars())
    partial_demo = partial.describe(s, build)
    out = summary_dict(build, creator, queue.queue_position(s, build), needs_you, partial_demo)
    out.update(phase3_detail(build, partial_demo))
    out.update(phase4_detail(s, build))
    out.update({
        "idea": build.idea, "brief": build.brief, "phase1_path": build.phase1_path,
        "assumptions": list(build.assumptions or []), "failure_kind": build.failure_kind,
        "failure_reason": build.failure_reason,
        "output_tail": build.output_tail if build.status == BuildStatus.failed else None,
        "result_summary": build.result_summary, "last_seq": build.last_seq,
        "cards": [card_dict(c, names) for c in cards],
        "timers": timers.compute(build, evs, utcnow()),
    })
    return out


def _load(s, user: CurrentUser, build_id: str, *, for_update: bool = False) -> Build:
    build = queue.lock_build(s, build_id) if for_update else s.get(Build, build_id)
    if build is None or build.tenant != user.tenant:
        raise AppError("not_found", "Build not found.")
    return build


# ---- list / detail (``POST /api/builds`` lives in ``code0.intake.routes`` since 3A) ----------------


@router.get("/api/builds")
def list_builds(status: str | None = None, limit: int = Query(50, ge=1, le=200),
                user: CurrentUser = Depends(require_viewer)):
    statuses: list[str] = []
    if status:
        for raw in status.split(","):
            try:
                statuses.append(BuildStatus(raw.strip()).value)
            except ValueError:
                raise AppError("validation", f"Unknown status {raw.strip()!r}.",
                               detail={"status": raw.strip()}) from None
    with session_scope() as s:
        stmt = select(Build, User).join(User, User.id == Build.created_by).where(
            Build.tenant == user.tenant)
        if statuses:
            stmt = stmt.where(Build.status.in_(statuses))
        rows = s.execute(stmt.order_by(Build.created_at.desc(), Build.id.desc()).limit(limit)).all()
        ids = [b.id for b, _ in rows]
        pending = set(s.execute(select(QuestionCard.build_id).where(
            QuestionCard.build_id.in_(ids), QuestionCard.status == CardStatus.pending.value)
        ).scalars()) if ids else set()
        positions = queue.queue_positions(s, user.tenant)
        # 5H (M7): one events query for every partial-eligible row (not one per row)
        gated = partial.gated_commits(s, [b.id for b, _ in rows if partial.partial_eligible(b)])
        return {"builds": [summary_dict(b, u, positions.get(b.id), b.id in pending,
                                        partial.describe_from(b, gated.get(b.id)))
                           for b, u in rows]}


@router.get("/api/builds/{build_id}")
def get_build(build_id: str, user: CurrentUser = Depends(require_viewer)):
    with session_scope() as s:
        return detail_dict(s, _load(s, user, build_id))


# ---- answer / cancel -------------------------------------------------------------------------------


class AnswerBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    answers: list[dict[str, Any]] | None = None
    let_code0_decide: bool = False


@router.post("/api/builds/{build_id}/questions/{card_id}/answer")
def answer(build_id: str, card_id: str, body: AnswerBody,
           user: CurrentUser = Depends(require_editor)):
    if body.let_code0_decide == (body.answers is not None):
        raise AppError("validation", "Send either answers or let_code0_decide: true.")
    with session_scope() as s:
        build = _load(s, user, build_id, for_update=True)
        card = questions.get_card(s, build.id, card_id)
        if card is None:
            raise AppError("not_found", "Question card not found.")
        card = queue.answer_card(s, build, card, answers=body.answers,
                                 let_code0_decide=body.let_code0_decide,
                                 user_id=user.user_id, user_name=user.name)
        return card_dict(card, {user.user_id: user.name} | _user_names(s, [card.answered_by]))


@router.post("/api/builds/{build_id}/cancel")
def cancel(build_id: str, user: CurrentUser = Depends(require_editor)):
    with session_scope() as s:
        build = _load(s, user, build_id, for_update=True)
        immediate = queue.request_cancel(s, build, user.name or user.email)
        s.flush()
        out = detail_dict(s, build)
    return JSONResponse(out, status_code=200 if immediate else 202)


# ---- Claude status ---------------------------------------------------------------------------------


@router.get("/api/claude/status")
def claude_status(user: CurrentUser = Depends(require_viewer)):
    with session_scope() as s:
        status = limits.read_status(s, user.tenant)
    if status.get("resets_at"):
        status["resets_at"] = _iso(datetime.fromisoformat(status["resets_at"]))
    return status


# ---- SSE timeline ----------------------------------------------------------------------------------


def _fetch_since(build_id: str, seq: int) -> list[dict[str, Any]]:
    with session_scope() as s:
        return [events.to_dict(e) | {"created_at": _iso(e.created_at)}
                for e in events.since(s, build_id, seq, limit=500)]


def _stream_state(user: CurrentUser, build_id: str, start_seq: int) -> tuple[bool, bool]:
    """(build is terminal, events newer than start_seq exist) — also enforces tenant access."""
    with session_scope() as s:
        build = _load(s, user, build_id)
        newer = bool(events.since(s, build_id, start_seq, limit=1))
        return build.status in TERMINAL_STATUSES, newer


def _sse(ev: dict[str, Any]) -> str:
    return f"id: {ev['seq']}\nevent: highlight\ndata: {json.dumps(ev, separators=(',', ':'))}\n\n"


def is_terminal_event(ev: dict[str, Any]) -> bool:
    return ev["kind"] == EventKind.status and (ev.get("detail") or {}).get("status") in {
        s.value for s in TERMINAL_STATUSES}


async def event_stream(build_id: str, start_seq: int, request: Request | None = None,
                       terminal: bool = False):
    """Replay events with seq > start_seq, then poll the DB every SSE_POLL_S for new ones.
    ``: ping`` every SSE_PING_S; ends SSE_CLOSE_AFTER_TERMINAL_S after a terminal status event.
    ``terminal`` (the build had already finished when the stream opened): close
    SSE_CLOSE_AFTER_TERMINAL_S after the backlog is replayed even if the terminal status event
    itself is at or before ``start_seq``."""
    seq = start_seq
    last_send = time.monotonic()
    close_at: float | None = None
    yield ": connected\n\n"
    while True:
        batch = await run_in_threadpool(_fetch_since, build_id, seq)
        for ev in batch:
            seq = ev["seq"]
            last_send = time.monotonic()
            if is_terminal_event(ev) and close_at is None:
                close_at = time.monotonic() + SSE_CLOSE_AFTER_TERMINAL_S
            yield _sse(ev)
        if batch and len(batch) >= 500:
            continue  # more backlog to replay
        now = time.monotonic()
        if terminal and close_at is None:
            close_at = now + SSE_CLOSE_AFTER_TERMINAL_S
        if close_at is not None and now >= close_at:
            return
        if now - last_send >= SSE_PING_S:
            last_send = now
            yield ": ping\n\n"
        if request is not None and await request.is_disconnected():
            return
        wait = SSE_POLL_S if close_at is None else max(0.0, min(SSE_POLL_S, close_at - now))
        await asyncio.sleep(wait)


def _int_or_zero(value: str | None) -> int:
    try:
        return max(0, int(value)) if value not in (None, "") else 0
    except ValueError:
        return 0


@router.get("/api/builds/{build_id}/events")
async def build_events(build_id: str, request: Request, since: str | None = None,
                       user: CurrentUser = Depends(require_viewer)):
    start_seq = max(_int_or_zero(since), _int_or_zero(request.headers.get("last-event-id")))
    terminal, newer = await run_in_threadpool(_stream_state, user, build_id, start_seq)
    if terminal and not newer:
        # Finished and fully seen: 204 tells EventSource to stop reconnecting (no endless poll).
        return Response(status_code=204)
    return StreamingResponse(event_stream(build_id, start_seq, request, terminal),
                             media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


__all__ = ["router", "start", "stop", "event_stream"]
