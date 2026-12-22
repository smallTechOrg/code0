"""Slice 1D routes — builds API, SSE timeline, answers, cancel, Claude status (spec/api.md).

``POST /api/builds`` is served by ``code0.intake.routes`` (spec/api.md lists it as slice "1C (3A, 4C)");
it serialises its 201 body with ``detail_dict`` from here. Phase 3 (3A) adds the BuildSummary /
BuildDetail fields ``notify``, ``retry_count``, ``partial_demo_url`` / ``answer_timeout_min``,
``answer_timeout_custom``, ``max_retries``, ``can_retry``, ``hints``, ``partial_demo``. Phase 4 (4A)
adds BuildSummary ``revision``, ``root_build_id``, ``parent_build_id``, ``origin`` and BuildDetail
``change_request``, ``lineage``, ``latest_revision_id``, ``can_iterate``, ``exports``,
``github_available`` (R3: ``access.available_hint`` of the session user), ``download_url`` (``phase4_detail``).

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
import threading
import time
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, FastAPI, Query, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from code0 import events, questions
from code0.timefmt import iso
from code0.auth import scope
from code0.auth.routes import require_editor, require_viewer
from code0.auth.sessions import CurrentUser
from code0.claude import limits, policy
from code0.claude.policy import get_policy
from code0.config import Settings, effective_answer_timeout_min, get_settings
from code0.db.engine import session_scope
from code0.db.models import (
    ROLE_ORDER,
    TERMINAL_STATUSES,
    Build,
    BuildKind,
    BuildStatus,
    CardStatus,
    DemoStatus,
    Event,
    EventKind,
    Export,
    QuestionCard,
    RepoChange,
    Role,
    User,
    WebSession,
    utcnow,
)
from code0.demos import partial
from code0.demos import urls as demo_urls
from code0.errors import AppError
from code0.github import access
from code0.logging import get_logger
from code0.repo import service as repo_service
from code0.storage import StorageError, get_storage

from . import code, internal_routes, queue, timers
from .runner import get_runner

log = get_logger("code0.builds")

router = APIRouter()
router.include_router(internal_routes.router)

SSE_POLL_S = 1.0
SSE_PING_S = 15.0
SSE_CLOSE_AFTER_TERMINAL_S = 5.0
SSE_MAX_LIFETIME_S = 600.0   # M5: every stream ends after 10 min; EventSource reconnects and re-authorizes
SSE_RECHECK_S = 60.0         # L9: the session / role / tenant is re-checked this often inside a stream
EXCERPT_MAX = 120
EXPORTS_IN_DETAIL = 5  # BuildDetail.exports: this lineage's newest exports


# ---- lifespan --------------------------------------------------------------------------------------


async def start(app: FastAPI) -> None:
    dispatcher = queue.Dispatcher(get_runner())
    app.state.dispatcher = dispatcher
    if get_settings().in_process_loops:    # R1-S: production = request-driven only (no loop, no boot recover)
        await dispatcher.start()


async def stop(app: FastAPI) -> None:
    dispatcher = getattr(app.state, "dispatcher", None)
    if dispatcher is not None:
        await dispatcher.stop()


# ---- serialisation ---------------------------------------------------------------------------------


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
        "deadline_at": iso(card.deadline_at), "created_at": iso(card.created_at),
        "answered_at": iso(card.answered_at), "error": card.error,
    }


def repo_state(build: Build, rc: RepoChange) -> str:
    """The visible state of a repo change, derived and never stored (spec/api.md → ``RepoChange.state``)."""
    status = build.status
    if status == BuildStatus.awaiting_approval:
        return "awaiting_approval"
    if status == BuildStatus.publishing:
        return "publishing"
    if status == BuildStatus.succeeded:
        return "pr_open"
    if status in (BuildStatus.failed, BuildStatus.cancelled):
        return status
    if rc.next_session == "plan":
        return "planning"
    return "testing" if build.stage == "repo_test" else "working"


def _repo_summary(build: Build, rc: RepoChange) -> dict[str, Any]:
    """``BuildSummary.repo``: ``{full_name, state}`` plus ``pr: {number, url, draft}`` once a pull request exists
    (the builds list links to it without loading every detail)."""
    out: dict[str, Any] = {"full_name": rc.repo_full_name, "state": repo_state(build, rc)}
    if rc.pr_number is not None:
        out["pr"] = {"number": rc.pr_number, "url": rc.pr_url, "draft": bool(rc.pr_draft)}
    return out


def summary_dict(build: Build, creator: User | None, position: int | None,
                 needs_you: bool, partial_demo: dict[str, Any] | None = None,
                 repo: RepoChange | None = None) -> dict[str, Any]:
    is_change = build.kind == BuildKind.repo_change.value
    return {
        "id": build.id, "title": build.title, "idea_excerpt": _excerpt(build.idea),
        "status": build.status, "stage": build.stage, "scope": build.scope,
        "created_by": {"name": creator.name if creator else "", "email": creator.email if creator else ""},
        "created_at": iso(build.created_at), "queued_at": iso(build.queued_at),
        "started_at": iso(build.started_at), "finished_at": iso(build.finished_at),
        "paused_seconds": build.paused_seconds or 0, "paused_until": iso(build.paused_until),
        "queue_position": position, "needs_you": needs_you,
        # Phase 5: absolute on the demos origin (demos/urls.py)
        "demo_url": (demo_urls.demo_url(build.id)
                     if build.demo_status == DemoStatus.ready and not is_change else None),
        # Phase 3
        "notify": bool(build.notify), "retry_count": build.retry_count or 0,
        "partial_demo_url": (partial_demo or {}).get("url"),
        # Phase 4
        "revision": build.revision or 1, "root_build_id": build.root_build_id or build.id,
        "parent_build_id": build.parent_build_id, "origin": build.origin,
        # Round 2 R3
        "kind": build.kind or BuildKind.mvp.value,
        "repo": _repo_summary(build, repo) if is_change and repo is not None else None,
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
            "created_at": iso(row.created_at)}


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


def _github_hint(s, user_id: Any, settings: Settings) -> bool:
    if user_id is None:
        return False
    user = s.get(User, user_id)
    return user is not None and access.get_access(settings).available_hint(s, user)


def phase4_detail(s, build: Build, settings: Settings | None = None,
                  user_id: Any = None) -> dict[str, Any]:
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
                "status": b.status, "created_at": iso(b.created_at),
                "created_by": {"name": u.name if u else ""}} for b, u in rows]
    if not any(entry["id"] == build.id for entry in lineage):  # defensive: never an empty lineage
        lineage.append({"id": build.id, "revision": build.revision, "change_request":
                        build.change_request, "status": build.status,
                        "created_at": iso(build.created_at), "created_by": {"name": ""}})
    latest_id = lineage[-1]["id"]
    lineage_busy = any(b.status not in TERMINAL_STATUSES for b, _ in rows if b.id != build.id)
    # a repo change has no download and no iterate: its code is in the pull request (spec/api.md → R3)
    bundle = has_bundle(build, s) and build.kind != BuildKind.repo_change.value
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
        # R3: the session user can borrow GitHub through Zer0 (no network; False without a user)
        "github_available": _github_hint(s, user_id, settings),
        "download_url": f"/api/builds/{build.id}/download.zip" if bundle else None,
    }


def _user_names(s, ids) -> dict[Any, str]:
    ids = {i for i in ids if i is not None}
    if not ids:
        return {}
    return {u.id: u.name for u in s.execute(select(User).where(User.id.in_(ids))).scalars()}


def detail_dict(s, build: Build, user: CurrentUser | None = None) -> dict[str, Any]:
    creator = s.get(User, build.created_by)
    cards = list(s.execute(select(QuestionCard).where(QuestionCard.build_id == build.id)
                           .order_by(QuestionCard.created_at, QuestionCard.id)).scalars())
    names = _user_names(s, [c.answered_by for c in cards])
    needs_you = (any(c.status == CardStatus.pending for c in cards)
                 or build.status == BuildStatus.awaiting_approval)
    rc = s.get(RepoChange, build.id) if build.kind == BuildKind.repo_change.value else None
    evs = list(s.execute(select(Event).where(
        Event.build_id == build.id,
        Event.kind.in_([EventKind.stage.value, EventKind.status.value, EventKind.paused.value,
                        EventKind.resumed.value])).order_by(Event.seq)).scalars())
    partial_demo = partial.describe(s, build)
    out = summary_dict(build, creator, queue.queue_position(s, build), needs_you, partial_demo, rc)
    out.update(phase3_detail(build, partial_demo))
    out.update(phase4_detail(s, build, user_id=user.user_id if user is not None else None))
    out.update({
        "idea": build.idea, "brief": build.brief, "phase1_path": build.phase1_path,
        "assumptions": list(build.assumptions or []), "failure_kind": build.failure_kind,
        "failure_reason": build.failure_reason,
        "output_tail": build.output_tail if build.status == BuildStatus.failed else None,
        "result_summary": build.result_summary, "last_seq": build.last_seq,
        "cards": [card_dict(c, names) for c in cards],
        "timers": timers.compute(build, evs, utcnow()),
        # Round 2 R3: the repo change's own object (repo.service.describe; None for an mvp build)
        "repo_change": repo_service.describe(s, build, user) if rc is not None else None,
    })
    return out


def _load(s, user: CurrentUser, build_id: str, *, for_update: bool = False) -> Build:
    return scope.load_build(s, user.tenant, build_id, for_update=for_update)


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
        change_ids = [b.id for b, _ in rows if b.kind == BuildKind.repo_change.value]
        changes = {rc.build_id: rc for rc in s.execute(select(RepoChange).where(
            RepoChange.build_id.in_(change_ids))).scalars()} if change_ids else {}
        pending |= {b.id for b, _ in rows if b.status == BuildStatus.awaiting_approval}
        positions = queue.queue_positions(s, get_policy().pools(s, {user.tenant})[user.tenant])
        # 5H (M7): one events query for every partial-eligible row (not one per row)
        gated = partial.gated_commits(s, [b.id for b, _ in rows if partial.partial_eligible(b)])
        return {"builds": [summary_dict(b, u, positions.get(b.id), b.id in pending,
                                        partial.describe_from(b, gated.get(b.id)), changes.get(b.id))
                           for b, u in rows]}


@router.get("/api/builds/{build_id}")
def get_build(build_id: str, user: CurrentUser = Depends(require_viewer)):
    with session_scope() as s:
        return detail_dict(s, _load(s, user, build_id), user)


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
        out = card_dict(card, {user.user_id: user.name} | _user_names(s, [card.answered_by]))
        is_intake = card.source == "intake" and build.status == BuildStatus.intake
    if is_intake:   # R1-S: run that build's next round now, not on the next tick
        from code0.intake.loop import submit

        submit(build_id)
    return out


@router.post("/api/builds/{build_id}/cancel")
def cancel(build_id: str, user: CurrentUser = Depends(require_editor)):
    with session_scope() as s:
        build = _load(s, user, build_id, for_update=True)
        immediate = queue.request_cancel(s, build, user.name or user.email)
        s.flush()
        out = detail_dict(s, build, user)
    return JSONResponse(out, status_code=200 if immediate else 202)


# ---- Claude status ---------------------------------------------------------------------------------


@router.get("/api/claude/status")
def claude_status(user: CurrentUser = Depends(require_viewer)):
    with session_scope() as s:
        summary = policy.describe(user.tenant, session=s)
        if summary.source == "none":
            return {"state": "ok", "resets_at": None, "message": "", "login": "none", "shared": False}
        pool = get_policy().pools(s, {user.tenant})[user.tenant]
        status = limits.read_pool_status(s, pool)
    status["login"], status["shared"] = summary.source, summary.shared
    if status.get("resets_at"):
        status["resets_at"] = iso(datetime.fromisoformat(status["resets_at"]))
    return status


# ---- SSE timeline ----------------------------------------------------------------------------------


def _fetch_since(build_id: str, seq: int) -> list[dict[str, Any]]:
    with session_scope() as s:
        return [events.to_dict(e) | {"created_at": iso(e.created_at)}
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


class StreamHandle:
    """One open timeline stream (M5): ``closed`` is set when the user's newer stream displaces it."""

    def __init__(self, user_id: Any):
        self.user_id = user_id
        self.closed = False


_streams: list[StreamHandle] = []          # oldest first, this process only
_streams_lock = threading.Lock()


def open_stream_count() -> int:
    with _streams_lock:
        return len(_streams)


def register_stream(user: CurrentUser) -> StreamHandle:
    """M5: at most ``sse_max`` per process (else 503 ``unavailable``, ``Retry-After: 30``) and
    ``sse_per_user`` per user — a newer stream closes that user's oldest."""
    settings = get_settings()
    with _streams_lock:
        if len(_streams) >= settings.sse_max:
            raise AppError("unavailable", "Live updates are busy right now. They will reconnect shortly.",
                           headers={"Retry-After": "30"})
        mine = [h for h in _streams if h.user_id == user.user_id]
        for old in mine[:max(0, len(mine) - settings.sse_per_user + 1)]:
            old.closed = True
            _streams.remove(old)
        handle = StreamHandle(user.user_id)
        _streams.append(handle)
        return handle


def unregister_stream(handle: StreamHandle) -> None:
    with _streams_lock:
        if handle in _streams:
            _streams.remove(handle)


def _still_authorized(user: CurrentUser, build_id: str) -> bool:
    """L9: the session row is re-loaded by its hash; expired/deleted session, role below viewer, or
    the build no longer in the user's tenant → False."""
    with session_scope() as s:
        ws = s.get(WebSession, user.session_hash)
        if ws is None or ws.expires_at <= utcnow() or ROLE_ORDER[Role(ws.role)] < ROLE_ORDER[Role.viewer]:
            return False
        return scope.tenant_build_or_none(s, user.tenant, build_id) is not None


async def event_stream(build_id: str, start_seq: int, request: Request | None = None,
                       terminal: bool = False, *, handle: StreamHandle | None = None,
                       user: CurrentUser | None = None):
    """Replay events with seq > start_seq, then poll the DB every SSE_POLL_S for new ones.
    ``: ping`` every SSE_PING_S; ends SSE_CLOSE_AFTER_TERMINAL_S after a terminal status event.
    ``terminal`` (the build had already finished when the stream opened): close
    SSE_CLOSE_AFTER_TERMINAL_S after the backlog is replayed even if the terminal status event
    itself is at or before ``start_seq``. Phase 5: also ends after ``SSE_MAX_LIFETIME_S``, when
    its ``handle`` is closed (a newer stream of the same user), or when the 60-s re-check of
    ``user``'s session fails."""
    seq = start_seq
    last_send = time.monotonic()
    opened = last_send
    last_check = last_send
    close_at: float | None = None
    try:
        yield ": connected\n\n"
        while True:
            if handle is not None and handle.closed:
                return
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
            if now - opened >= SSE_MAX_LIFETIME_S:
                return
            if user is not None and now - last_check >= SSE_RECHECK_S:
                last_check = now
                if not await run_in_threadpool(_still_authorized, user, build_id):
                    return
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
    finally:
        if handle is not None:
            unregister_stream(handle)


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
    handle = register_stream(user)
    return StreamingResponse(event_stream(build_id, start_seq, request, terminal, handle=handle,
                                          user=user),
                             media_type="text/event-stream",
                             background=BackgroundTask(unregister_stream, handle),
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


__all__ = ["router", "start", "stop", "event_stream"]
