"""Build lifecycle + queue + dispatcher/watchdog (spec/data.md → Build lifecycle; spec/agent.md §4–5).

Queue interface (what other slices call; all take an open SQLAlchemy session and leave the commit
to the caller's ``session_scope()``):

- ``create_build(session, user, idea, scope="phase1", skip_intake=False) -> Build`` — new build in
  status ``intake`` (stage ``intake``) + its ``status`` event, then (after commit) the route runs every
  callable registered in ``ON_BUILD_CREATED`` with the build id — slice 1C registers its
  "start intake round 1 / skip-intake brief" starter there.
- ``enqueue(session, build_id) -> int`` — **intake (1C) calls this once the brief is written**:
  ``intake`` → ``queued`` (``queued_at``, stage ``queued``, ``status`` event "Queued (#n)") and returns
  the 1-based queue position. The dispatcher starts it when the tenant's slot is free.
  Raises ``AppError(conflict)`` unless the build is in ``intake`` (so a cancelled build stays cancelled).
- ``queue_position(session, build) -> int | None`` — 1-based FIFO position among the tenant's
  ``queued`` builds.
- ``set_status(session, build, status, title=None, **detail) -> Event`` — change status and write the
  ``status`` event (``detail = {status, from, …}``); every transition goes through it.
- ``finish(session, build, status, failure_kind=None, reason=None, by_name=None)`` — server-side end
  of a build (cancelled/failed): finished_at, pending cards cancelled, open pause accounted,
  ``status`` + ``failed``/``cancelled`` highlights.
- ``request_cancel(session, build, user_name) -> bool`` — True if cancelled at once (intake/queued);
  False if ``cancel_requested`` was set for the worker (running/waiting/paused).
- ``Dispatcher(runner)`` — ``recover()`` once at startup, then ``tick()`` every ``DISPATCH_INTERVAL_S``:
  persist expired usage limits as ``ok``, watchdog (cancel backstop, stale heartbeat / dead worker →
  ``interrupted``, active-time cap → ``timeout``), then dispatch one ``queued`` build per tenant whose
  slot (``running``/``waiting``/``paused``) is free and whose Claude status is not ``limited``.

Phase 4 (slice 4B, B3): dispatch issues a **one-time claim code** (``worker_ops.issue_claim``: only its
SHA-256 + a 15-min expiry are stored) and starts the runner with ``CODE0_BUILD_CLAIM``,
``CODE0_STORAGE=service`` and ``CODE0_INTERNAL_URL`` — nothing secret. The worker redeems the code at
``POST /internal/builds/<id>/claim`` for its bridge token (minted by the service, only its SHA-256 stored
in ``builds.bridge_token_hash``, prefixed ``retired:`` once the build is terminal — ``retire_token``).

**Resume after an interruption (Phase 2, spec/agent.md §4.6):** when the watchdog (or ``recover()``)
finds a build whose worker is gone (dead execution / stale heartbeat) and storage holds its checkpoint
(``state.json`` + ``repo.bundle``) and ``resume_attempts < MAX_RESUMES``, the build is not failed: it
goes back to ``queued`` (its original ``queued_at``, so it is first in the tenant's queue) with the
status highlight "Interrupted — resuming from the last checkpoint", ``resume_attempts`` + 1, pending
build cards cancelled and an open pause accounted. The next dispatch starts a new worker, which
restores the checkpoint. No checkpoint, or attempts used up → ``failed interrupted`` as before.

**Hint & retry (Phase 3, spec/agent.md §4.7):** ``retry(session, build, hint, user_id=, user_name=)``
moves a ``failed`` build back to ``queued`` (``retry_pending``, ``queued_at = now`` — the back of the
tenant's queue). The retry's dispatch sets ``attempt_started_at`` (null before any retry → ``started_at``;
kept across interruption resumes) and titles it "Retrying the build"; the watchdog's active-time cap counts from
``attempt_started_at`` (``timers.active_seconds(..., since=)``).

``Dispatcher.dispatch_next()`` is what ``POST /internal/builds/<id>/finished`` calls (the worker's
"I'm done" nudge, so the next build starts even when the service was scaled to zero).
"""

from __future__ import annotations

import asyncio
import hashlib
import secrets
import time
import uuid
from datetime import UTC
from typing import Any, Callable

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from code0 import events, questions
from code0.claude import limits
from code0.config import get_settings
from code0.db.engine import session_scope
from code0.db.models import (
    TERMINAL_STATUSES,
    SLOT_STATUSES,
    Build,
    BuildStatus,
    CardSource,
    CardStatus,
    ClaudeState,
    ClaudeStatus,
    Event,
    EventKind,
    FailureKind,
    QuestionCard,
    Scope,
    Stage,
    utcnow,
)
from code0.errors import AppError
from code0.logging import get_logger
from code0.usertext import HINT_MAX, HINT_MIN, USER_TAG_RE, clean_hint, strip_user_tags

from . import timers
from .runner import BuildRunner, RunnerError

log = get_logger("code0.queue")

DISPATCH_INTERVAL_S = 2.0
MAX_RESUMES = 2             # resume-from-checkpoint attempts per build (spec/agent.md §4.6)
RESUME_TITLE = "Interrupted — resuming from the last checkpoint"
HEARTBEAT_STALE_S = 180.0   # spec/agent.md §8 `interrupted`: heartbeat older than 3 min
CANCEL_GRACE_S = 15.0       # worker's own cancel path (agent.md §4: ≤2 s poll + 5 s CLI grace)
                            # must finish first; module-level so tests monkeypatch it down

IDEA_MIN, IDEA_MAX = 10, 4000
# HINT_MIN, HINT_MAX, clean_hint: code0.usertext (shared with the DB-free worker; re-exported here)
HINT_EXCERPT_MAX = 80
RETRY_TITLE = "Retrying with your hint"
RETRY_DISPATCH_TITLE = "Retrying the build"
_USER_TAG_RE = USER_TAG_RE              # shared with intake (code0/usertext.py)
HINT_RAW_MAX = 4 * HINT_MAX              # raw hint size rejected before any cleaning (ReDoS / lock-time bound)

ON_BUILD_CREATED: list[Callable[[str], Any]] = []

STATUS_TITLES = {
    BuildStatus.intake: "Asking a few questions about the idea",
    BuildStatus.queued: "Queued",
    BuildStatus.running: "Building",
    BuildStatus.waiting: "Waiting for your answer",
    BuildStatus.paused: "Paused",
    BuildStatus.succeeded: "Build finished",
    BuildStatus.failed: "Build failed",
    BuildStatus.cancelled: "Build cancelled",
}

# Sentences for the failure kinds the server itself sets (spec/agent.md §8; the worker owns the rest).
SERVER_FAILURES = {
    FailureKind.interrupted: "The build machine stopped while working.",
    FailureKind.internal: "code0 hit an internal error.",
}


def timeout_sentence(hours: float) -> str:
    n = f"{hours:g}"
    return f"The build took longer than the {n}-hour limit."


# ---- tokens --------------------------------------------------------------------------------------


def new_bridge_token() -> str:
    return secrets.token_urlsafe(32)  # 32 random bytes


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


RETIRED_PREFIX = "retired:"


def retire_token(build: Build) -> None:
    """At a terminal transition: the bridge token stops working for the ask bridge (the stored value
    no longer equals any token's hash) but stays verifiable for the worker's one
    ``POST /internal/builds/<id>/finished`` nudge (spec/api.md → Internal)."""
    h = build.bridge_token_hash
    build.bridge_token_hash = RETIRED_PREFIX + h if h and not h.startswith(RETIRED_PREFIX) else h


# ---- lifecycle helpers -----------------------------------------------------------------------------


def lock_build(session: Session, build_id: str) -> Build | None:
    return session.execute(
        select(Build).where(Build.id == build_id).with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()


def set_status(session: Session, build: Build, status: BuildStatus | str, title: str | None = None,
               **detail: Any) -> Event:
    status = BuildStatus(status)
    old = build.status
    build.status = status.value
    build.updated_at = utcnow()
    return events.append(session, build.id, EventKind.status, title or STATUS_TITLES[status],
                         {"status": status.value, "from": old, **detail})


def create_build(session: Session, user: Any, idea: str, scope: str = Scope.phase1.value,
                 skip_intake: bool = False) -> Build:
    idea = (idea or "").strip()
    if not IDEA_MIN <= len(idea) <= IDEA_MAX:
        raise AppError("validation", f"Describe the idea in {IDEA_MIN}–{IDEA_MAX} characters.",
                       detail={"field": "idea", "length": len(idea)})
    now = utcnow()
    build = Build(tenant=user.tenant, created_by=user.user_id, idea=idea, scope=Scope(scope).value,
                  skip_intake=bool(skip_intake), status=BuildStatus.intake.value,
                  stage=Stage.intake.value, created_at=now, updated_at=now)
    session.add(build)
    session.flush()
    events.append(session, build.id, EventKind.status, STATUS_TITLES[BuildStatus.intake],
                  {"status": BuildStatus.intake.value, "from": None})
    return build


def queue_positions(session: Session, tenant: str) -> dict[str, int]:
    ids = session.execute(
        select(Build.id).where(Build.tenant == tenant, Build.status == BuildStatus.queued.value)
        .order_by(Build.queued_at, Build.created_at, Build.id)
    ).scalars().all()
    return {bid: i for i, bid in enumerate(ids, start=1)}


def queue_position(session: Session, build: Build) -> int | None:
    if build.status != BuildStatus.queued:
        return None
    return queue_positions(session, build.tenant).get(build.id)


def enqueue(session: Session, build_id: str) -> int:
    """intake → queued (called by intake once the brief is written). Returns the queue position."""
    build = lock_build(session, build_id)
    if build is None:
        raise AppError("not_found", "Build not found.")
    if build.status != BuildStatus.intake:
        raise AppError("conflict", "Only a build in intake can be queued.",
                       detail={"status": build.status})
    build.queued_at = utcnow()
    build.stage = Stage.queued.value
    build.status = BuildStatus.queued.value
    session.flush()
    position = queue_position(session, build) or 1
    events.append(session, build.id, EventKind.status, f"Queued (#{position})",
                  {"status": BuildStatus.queued.value, "from": BuildStatus.intake.value,
                   "position": position})
    log.info("dispatch", extra={"build_id": build_id, "action": "queued", "position": position})
    return position


def _pause_events(session: Session, build_id: str) -> list[Event]:
    return list(session.execute(
        select(Event).where(Event.build_id == build_id,
                            Event.kind.in_([EventKind.paused.value, EventKind.resumed.value,
                                            EventKind.status.value]))
        .order_by(Event.seq)
    ).scalars())


def finish(session: Session, build: Build, status: BuildStatus | str, *,
           failure_kind: FailureKind | str | None = None, reason: str | None = None,
           by_name: str | None = None) -> None:
    """Server-side terminal transition (cancelled / failed)."""
    status = BuildStatus(status)
    now = utcnow()
    if build.status == BuildStatus.paused:
        build.paused_seconds = (build.paused_seconds or 0) + int(
            timers.open_pause_seconds(_pause_events(session, build.id), now))
        build.paused_until = None
    stage = build.stage
    build.finished_at = now
    retire_token(build)
    build.claim_hash = None          # an unredeemed claim dies with the build (Phase 4, 4B)
    build.claim_expires_at = None
    if failure_kind is not None:
        build.failure_kind = FailureKind(failure_kind).value
        build.failure_reason = reason
    questions.cancel_pending(session, build.id)
    set_status(session, build, status)
    if status == BuildStatus.failed:
        events.append(session, build.id, EventKind.failed, f"Failed: {reason or 'unknown error'}",
                      {"failure_kind": build.failure_kind, "stage": stage})
    elif status == BuildStatus.cancelled:
        title = f"Cancelled by {by_name}" if by_name else "Cancelled"
        events.append(session, build.id, EventKind.cancelled, title, {"by": by_name})
    log.info("dispatch", extra={"build_id": build.id, "action": status.value,
                                "failure_kind": build.failure_kind})


def request_cancel(session: Session, build: Build, user_name: str) -> bool:
    """True if cancelled at once; False if the worker was asked to stop (cancel_requested)."""
    if build.status in TERMINAL_STATUSES:
        raise AppError("conflict", "This build has already finished.", detail={"status": build.status})
    if build.status in (BuildStatus.intake, BuildStatus.queued):
        finish(session, build, BuildStatus.cancelled, by_name=user_name)
        return True
    if not build.cancel_requested:
        build.cancel_requested = True
        events.append(session, build.id, EventKind.note, f"Cancel requested by {user_name}",
                      {"cancel_requested_by": user_name})
    return False


def _cancel_requested_by(session: Session, build_id: str) -> str | None:
    ev = session.execute(
        select(Event).where(Event.build_id == build_id, Event.kind == EventKind.note.value,
                            Event.detail.has_key("cancel_requested_by"))
        .order_by(Event.seq.desc()).limit(1)
    ).scalar_one_or_none()
    return (ev.detail or {}).get("cancel_requested_by") if ev else None


# ---- hint & retry (Phase 3, slice 3D; spec/data.md → Build lifecycle) -------------------------------


def hint_excerpt(hint: str, limit: int = HINT_EXCERPT_MAX) -> str:
    flat = " ".join((hint or "").split())
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "…"


def retry(session: Session, build: Build, hint: str, *, user_id: Any, user_name: str,
          max_retries: int | None = None) -> Build:
    """``failed`` ──retry(hint)──► ``queued``, in the caller's transaction (``build`` locked).

    The current failure is appended to ``hints`` with the hint; ``retry_count`` + 1,
    ``retry_pending``; failure fields / ``finished_at`` cleared; ``cancel_requested`` off,
    ``resume_attempts`` 0; ``queued_at = now`` (back of the tenant's queue); ``attempt_started_at``
    cleared (the next dispatch starts the new attempt's clock); then a ``retry`` event and a
    ``status`` event "Retrying with your hint". The id, demo URL, events, timers and storage stay.
    ``demo_status`` is left alone (a failed build's partial demo keeps being served while retrying).

    Raises ``AppError`` 422 ``validation`` on the hint, 409 ``conflict`` unless the build is
    ``failed`` with retries left."""
    if isinstance(hint, str) and len(hint) > HINT_RAW_MAX:
        raise AppError("validation", f"Write a hint of {HINT_MIN}–{HINT_MAX} characters.",
                       detail={"field": "hint", "length": len(hint)})
    hint = clean_hint(hint)
    if not HINT_MIN <= len(hint) <= HINT_MAX:
        raise AppError("validation", f"Write a hint of {HINT_MIN}–{HINT_MAX} characters.",
                       detail={"field": "hint", "length": len(hint)})
    if build.status != BuildStatus.failed:
        raise AppError("conflict", "Only a failed build can be retried.",
                       detail={"status": build.status})
    limit = get_settings().max_retries if max_retries is None else max_retries
    used = build.retry_count or 0
    if used >= limit:
        raise AppError("conflict", f"This build has used its {limit} retries — start a new build",
                       detail={"retry_count": used, "max_retries": limit})
    now = utcnow()
    attempt = used + 1
    entry = {"hint": hint, "by": str(user_id) if user_id is not None else None,
             "by_name": user_name, "at": now.astimezone(UTC).isoformat(),
             "failure_kind": build.failure_kind, "failure_reason": build.failure_reason}
    build.hints = [*(h for h in build.hints or [] if isinstance(h, dict)), entry]
    build.retry_count = attempt
    build.retry_pending = True
    build.failure_kind = None
    build.failure_reason = None
    build.output_tail = None
    build.finished_at = None
    build.cancel_requested = False
    build.resume_attempts = 0
    build.queued_at = now
    build.attempt_started_at = None
    build.heartbeat_at = None
    build.paused_until = None
    # The failed attempt's (retired) bridge token dies here, as on requeue: until the next claim mints
    # a fresh one, no bridge token is valid for this build (4B audit).
    build.bridge_token_hash = None
    build.stage = Stage.queued.value
    events.append(session, build.id, EventKind.retry, f"Retry {attempt} — hint from {user_name}",
                  {"attempt": attempt, "hint_excerpt": hint_excerpt(hint)})
    set_status(session, build, BuildStatus.queued, RETRY_TITLE, reason="retry", retry=attempt)
    log.info("dispatch", extra={"build_id": build.id, "action": "retry_queued", "attempt": attempt})
    return build


# ---- question cards (build ↔ person) ---------------------------------------------------------------


def _resume_if_answered(session: Session, build: Build) -> None:
    """A build card was closed: waiting → running when no other build card is still pending."""
    if build.status != BuildStatus.waiting:
        return
    pending = session.execute(
        select(func.count()).select_from(QuestionCard).where(
            QuestionCard.build_id == build.id, QuestionCard.source == CardSource.build.value,
            QuestionCard.status == CardStatus.pending.value)
    ).scalar_one()
    if not pending:
        set_status(session, build, BuildStatus.running, "Back to building")


def record_assumed(session: Session, build: Build, card: QuestionCard, by_name: str | None) -> None:
    described = questions.describe_answers(card.questions, card.answers or [])
    build.assumptions = [*(build.assumptions or []), described]
    events.append(session, build.id, EventKind.assumed, f"Assumed: {described}",
                  {"card_id": str(card.id), "by": by_name})
    if card.source == CardSource.build:
        _resume_if_answered(session, build)


def answer_card(session: Session, build: Build, card: QuestionCard, *,
                answers: list[dict[str, Any]] | None, let_code0_decide: bool,
                user_id: uuid.UUID, user_name: str) -> QuestionCard:
    """A person answers (or lets code0 decide). 409 if not pending, 422 if answers don't fit."""
    if let_code0_decide:
        card, changed = questions.assume_defaults(session, card, user_id)
        if not changed:
            raise AppError("conflict", "This question card was already answered or closed.",
                           detail={"status": card.status})
        record_assumed(session, build, card, user_name)
        return card
    card = questions.answer(session, card, answers or [], user_id)
    described = questions.describe_answers(card.questions, card.answers or [])
    events.append(session, build.id, EventKind.answered, f"Answered by {user_name}: {described}",
                  {"card_id": str(card.id), "by": user_name})
    if card.source == CardSource.build:
        _resume_if_answered(session, build)
    return card


def open_build_question(session: Session, build: Build, data: questions.AskUserInput) -> QuestionCard:
    """The ask bridge posted an ``ask_user`` call: card + ``waiting`` + ``needs_you``."""
    if build.status != BuildStatus.running:
        raise AppError("conflict", "The build is not running.", detail={"status": build.status})
    card = questions.create_card(session, build.id, CardSource.build,
                                 questions.questions_from_ask_user(data),
                                 context=data.context or None)
    set_status(session, build, BuildStatus.waiting, card_id=str(card.id))
    about = data.context or data.questions[0].question
    events.append(session, build.id, EventKind.needs_you, f"The build needs you: {about}",
                  {"card_id": str(card.id), "deadline_at": card.deadline_at.astimezone(UTC).isoformat()})
    return card


# ---- dispatcher + watchdog --------------------------------------------------------------------------


class Dispatcher:
    """One build at a time per tenant; worker watchdog; recovery after a server restart."""

    def __init__(self, runner: BuildRunner, storage: Any = None):
        self.runner = runner
        self._storage = storage
        self._cancel_seen: dict[str, float] = {}
        self._task: asyncio.Task | None = None
        self._stopping: asyncio.Event | None = None  # created in start() (inside the loop)

    @property
    def storage(self):
        if self._storage is None:
            from code0.storage import get_storage

            self._storage = get_storage()
        return self._storage

    # -- loop -----------------------------------------------------------------------------------
    async def start(self) -> None:
        self._stopping = asyncio.Event()
        await asyncio.to_thread(self.recover)
        self._task = asyncio.create_task(self._loop(), name="code0-dispatcher")

    async def stop(self) -> None:
        if self._stopping is not None:
            self._stopping.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=15)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._task.cancel()
            self._task = None

    async def _loop(self) -> None:
        assert self._stopping is not None
        while not self._stopping.is_set():
            try:
                await asyncio.to_thread(self.tick)
            except Exception:  # noqa: BLE001 — the loop must survive a bad tick
                log.error("dispatch_tick_failed", exc_info=True)
            try:
                await asyncio.wait_for(self._stopping.wait(), timeout=DISPATCH_INTERVAL_S)
            except asyncio.TimeoutError:
                pass

    def tick(self) -> list[str]:
        self.reset_expired_limits()
        self.watchdog()
        return self.dispatch()

    # -- recovery -------------------------------------------------------------------------------
    def recover(self) -> list[str]:
        """At startup: builds holding a slot whose worker is gone → resumed from their checkpoint
        (re-queued) when possible, else failed ``interrupted``. Returns the ids it acted on.

        A worker that survived the restart (own process group) keeps its build; the heartbeat
        watchdog still covers it.
        """
        with session_scope() as s:
            rows = s.execute(select(Build.id, Build.runner_ref).where(
                Build.status.in_([st.value for st in SLOT_STATUSES]))).all()
        failed = []
        for bid, ref in rows:
            if ref is None or not self.runner.is_alive(ref):
                if self._interrupted(bid):
                    failed.append(bid)
        if failed:
            log.info("dispatch", extra={"action": "recovered", "interrupted": failed})
        return failed

    # -- watchdog -------------------------------------------------------------------------------
    def reset_expired_limits(self) -> None:
        now = utcnow()
        with session_scope() as s:
            s.execute(update(ClaudeStatus).where(
                ClaudeStatus.state != ClaudeState.ok.value, ClaudeStatus.resets_at.is_not(None),
                ClaudeStatus.resets_at <= now,
            ).values(state=ClaudeState.ok.value, resets_at=None, message="", updated_at=now))

    def watchdog(self) -> None:
        now = utcnow()
        settings = get_settings()
        with session_scope() as s:
            builds = list(s.execute(select(Build).where(
                Build.status.in_([st.value for st in SLOT_STATUSES]))).scalars())
            # per-attempt cap: counts from the current attempt's dispatch (hint & retry, Phase 3)
            active = {b.id: timers.active_seconds(b, _pause_events(s, b.id), now,
                                                  since=b.attempt_started_at)
                      for b in builds}
            for b in builds:
                s.expunge(b)
        seen_ids = set()
        for b in builds:
            seen_ids.add(b.id)
            if b.cancel_requested:
                first = self._cancel_seen.setdefault(b.id, time.monotonic())
                if time.monotonic() - first >= CANCEL_GRACE_S:
                    if b.runner_ref:
                        self.runner.stop(b.runner_ref)
                    with session_scope() as s:
                        build = lock_build(s, b.id)
                        if build is not None and build.status in SLOT_STATUSES:
                            finish(s, build, BuildStatus.cancelled,
                                   by_name=_cancel_requested_by(s, b.id))
                continue
            beat = b.heartbeat_at or b.started_at
            if beat is not None and (now - beat).total_seconds() > HEARTBEAT_STALE_S:
                if b.runner_ref:
                    self.runner.stop(b.runner_ref)
                self._interrupted(b.id)
                continue
            if b.runner_ref and not self.runner.is_alive(b.runner_ref):
                self._interrupted(b.id)
                continue
            if active[b.id] > settings.build_max_hours * 3600:
                self._stop_and_fail(b, FailureKind.timeout, timeout_sentence(settings.build_max_hours))
        for bid in list(self._cancel_seen):
            if bid not in seen_ids:
                del self._cancel_seen[bid]

    def _stop_and_fail(self, b: Build, kind: FailureKind, reason: str) -> None:
        if b.runner_ref:
            self.runner.stop(b.runner_ref)
        self._fail_if_active(b.id, kind, reason)

    def _can_resume(self, build_id: str) -> bool:
        from code0.worker.checkpoint import has_checkpoint

        try:
            return has_checkpoint(self.storage, build_id)
        except OSError:  # StorageError included: can't see the checkpoint → don't loop on it
            log.warning("checkpoint_lookup_failed", extra={"build_id": build_id}, exc_info=True)
            return False

    def _interrupted(self, build_id: str) -> bool:
        """The worker is gone: re-queue to resume from the checkpoint, or fail ``interrupted``."""
        with session_scope() as s:
            build = s.get(Build, build_id)
            attempts = build.resume_attempts if build is not None else 0
        if (attempts or 0) < MAX_RESUMES and self._can_resume(build_id):
            if self._requeue_for_resume(build_id):
                return True
        return self._fail_if_active(build_id, FailureKind.interrupted,
                                    SERVER_FAILURES[FailureKind.interrupted])

    def _requeue_for_resume(self, build_id: str) -> bool:
        with session_scope() as s:
            build = lock_build(s, build_id)
            if build is None or build.status not in SLOT_STATUSES \
                    or (build.resume_attempts or 0) >= MAX_RESUMES:
                return False
            now = utcnow()
            if build.status == BuildStatus.paused:
                build.paused_seconds = (build.paused_seconds or 0) + int(
                    timers.open_pause_seconds(_pause_events(s, build.id), now))
                build.paused_until = None
            build.resume_attempts = (build.resume_attempts or 0) + 1
            build.queued_at = build.queued_at or now
            build.heartbeat_at = None
            build.claim_hash = None          # the next dispatch issues a fresh claim (4B)
            build.claim_expires_at = None
            # …and the lingering execution's bridge token dies with it (a zombie can't write).
            build.bridge_token_hash = None
            questions.cancel_pending(s, build.id)
            set_status(s, build, BuildStatus.queued, RESUME_TITLE, reason="interrupted",
                       resume_attempt=build.resume_attempts)
            attempt = build.resume_attempts
        log.info("dispatch", extra={"build_id": build_id, "action": "resume_queued",
                                    "attempt": attempt})
        return True

    def _fail_if_active(self, build_id: str, kind: FailureKind, reason: str) -> bool:
        with session_scope() as s:
            build = lock_build(s, build_id)
            if build is None or build.status not in SLOT_STATUSES:
                return False
            finish(s, build, BuildStatus.failed, failure_kind=kind, reason=reason)
            return True

    # -- dispatch -------------------------------------------------------------------------------
    def dispatch_next(self) -> list[str]:
        """A worker finished: start the next queued build(s) now (safe alongside the tick loop —
        ``dispatch_tenant`` serialises per tenant with an advisory lock)."""
        self.reset_expired_limits()
        return self.dispatch()

    def dispatch(self) -> list[str]:
        with session_scope() as s:
            tenants = s.execute(select(Build.tenant).where(
                Build.status == BuildStatus.queued.value).distinct()).scalars().all()
        started = []
        for tenant in tenants:
            bid = self.dispatch_tenant(tenant)
            if bid:
                started.append(bid)
        return started

    def dispatch_tenant(self, tenant: str) -> str | None:
        from .worker_ops import issue_claim

        with session_scope() as s:
            # One dispatcher at a time per tenant, across processes.
            s.execute(select(func.pg_advisory_xact_lock(func.hashtext(f"code0.dispatch:{tenant}"))))
            busy = s.execute(select(Build.id).where(
                Build.tenant == tenant, Build.status.in_([st.value for st in SLOT_STATUSES])
            ).limit(1)).first()
            if busy:
                return None
            if limits.read_status(s, tenant)["state"] == ClaudeState.limited:
                return None
            build = s.execute(
                select(Build).where(Build.tenant == tenant, Build.status == BuildStatus.queued.value)
                .order_by(Build.queued_at, Build.created_at, Build.id).limit(1)
                .with_for_update(skip_locked=True)
            ).scalar_one_or_none()
            if build is None:
                return None
            now = utcnow()
            # The token is minted at the claim; until then no bridge token is valid for this build.
            build.bridge_token_hash = None
            claim = issue_claim(build, now)
            build.started_at = build.started_at or now
            build.heartbeat_at = now
            build.runner_ref = None
            resuming = (build.resume_attempts or 0) > 0
            if build.retry_pending:
                # A retry's attempt starts at its dispatch (``retry`` cleared the field; a re-dispatch
                # of the same attempt keeps it). Before any retry it stays null → the cap counts from
                # ``started_at`` (= the first dispatch).
                build.attempt_started_at = build.attempt_started_at or now
                title = RETRY_DISPATCH_TITLE
            else:
                title = "Resuming the build" if resuming else "Build starting"
            set_status(s, build, BuildStatus.running, title)
            build_id = build.id
        env = {"CODE0_BUILD_CLAIM": claim, "CODE0_STORAGE": "service",
               "CODE0_INTERNAL_URL": get_settings().effective_internal_url}
        try:
            ref = self.runner.start(build_id, env)
        except (RunnerError, OSError) as e:
            log.error("dispatch_failed", extra={"build_id": build_id, "error": str(e)})
            self._fail_if_active(build_id, FailureKind.internal, SERVER_FAILURES[FailureKind.internal])
            return None
        # Record the execution right away (the claim is redeemed only for an unset or matching
        # runner_ref — builds/worker_ops.claim).
        with session_scope() as s:
            s.execute(update(Build).where(Build.id == build_id, Build.runner_ref.is_(None))
                      .values(runner_ref=ref))
        log.info("dispatch", extra={"build_id": build_id, "action": "started", "runner_ref": ref})
        return build_id
