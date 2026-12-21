"""Build lifecycle: the allowed edges and the one function that changes ``builds.status``
(spec/data.md → "Build lifecycle → allowed edges"; spec/architecture.md → "Build state machine (M8)").

Phase 5 (slice 5F, M8 + the M10 ``queue.py`` split). ``ALLOWED`` is the edge table; ``transition`` is
the only writer of ``builds.status``: an edge not in the table returns ``False`` and writes nothing
(callers that answer HTTP turn that into their existing 409 / ``applied: false``). Every applied
transition writes a ``status`` event (``detail = {status, from, …}``). Parking (a usage-limit pause
whose worker exited, H3) is a field change inside ``paused`` — ``parked_at`` — not an edge.

Also here (moved from ``builds/queue.py``, which is now a re-export facade): build creation, the
queue (``enqueue``, positions), the server-side end of a build (``finish``), cancel requests, hint &
retry, row locking and the bridge-token helpers. All functions take an open SQLAlchemy session and
leave the commit to the caller's ``session_scope()``.

- ``create_build(session, user, idea, scope="phase1", skip_intake=False) -> Build`` — new build in
  status ``intake`` (stage ``intake``) + its ``status`` event, then (after commit) the route runs every
  callable registered in ``ON_BUILD_CREATED`` with the build id.
- ``enqueue(session, build_id) -> int`` — ``intake`` → ``queued`` (called by intake once the brief is
  written); ``AppError(conflict)`` unless the build is in ``intake``.
- ``finish(session, build, status, …) -> bool`` — server-side end (``cancelled`` / ``failed``):
  ``finished_at``, pending cards cancelled, open pause accounted, ``status`` + ``failed`` /
  ``cancelled`` highlights. ``False`` (nothing written) when the edge is not allowed.
- ``request_cancel(session, build, user_name) -> bool`` — True if cancelled at once (``intake`` /
  ``queued`` / a parked ``paused`` build with no worker); False if ``cancel_requested`` was set for the
  worker.
- ``retry(session, build, hint, …)`` — ``failed`` ──retry(hint)──► ``queued`` (spec/agent.md §4.7).
"""

from __future__ import annotations

from datetime import UTC
from typing import Any, Callable

from sqlalchemy import func, select, tuple_
from sqlalchemy.orm import Session

from code0 import events, questions
from code0.tokens import hash_token
from code0.config import get_settings
from code0.db.models import (
    TERMINAL_STATUSES,
    Build,
    BuildKind,
    BuildStatus,
    Event,
    EventKind,
    FailureKind,
    Scope,
    Stage,
    utcnow,
)
from code0.errors import AppError
from code0.logging import get_logger
from code0.usertext import HINT_MAX, HINT_MIN, USER_TAG_RE, clean_hint, strip_user_tags  # noqa: F401

from . import timers

log = get_logger("code0.queue")

S = BuildStatus

# spec/data.md → "Build lifecycle → allowed edges (Phase 5, M8)". ``paused → paused`` is not an edge.
ALLOWED: dict[BuildStatus, frozenset[BuildStatus]] = {
    S.intake: frozenset({S.queued, S.cancelled, S.failed}),
    S.queued: frozenset({S.running, S.cancelled, S.failed}),
    S.running: frozenset({S.waiting, S.paused, S.queued, S.succeeded, S.failed, S.cancelled,
                          S.awaiting_approval, S.publishing}),
    S.waiting: frozenset({S.running, S.paused, S.queued, S.succeeded, S.failed, S.cancelled,
                          S.publishing}),
    S.paused: frozenset({S.running, S.queued, S.failed, S.cancelled}),
    S.failed: frozenset({S.queued}),
    S.succeeded: frozenset(),
    S.cancelled: frozenset(),
    # Round 2 R3 (repo changes only; see ``R3_EDGES`` / ``_kind_allows``)
    S.awaiting_approval: frozenset({S.queued, S.cancelled, S.failed}),
    S.publishing: frozenset({S.succeeded, S.failed, S.cancelled}),
}

# The edges Round 2 R3 added: only a ``repo_change`` build may take them.
R3_EDGES: frozenset[tuple[BuildStatus, BuildStatus]] = frozenset({
    (S.running, S.awaiting_approval), (S.running, S.publishing), (S.waiting, S.publishing),
    *((S.awaiting_approval, t) for t in ALLOWED[S.awaiting_approval]),
    *((S.publishing, t) for t in ALLOWED[S.publishing]),
})
# A repo change succeeds only by publishing.
REPO_CHANGE_REFUSED: frozenset[tuple[BuildStatus, BuildStatus]] = frozenset({
    (S.running, S.succeeded), (S.waiting, S.succeeded)})

IDEA_MIN, IDEA_MAX = 10, 4000
# HINT_MIN, HINT_MAX, clean_hint: code0.usertext (shared with the DB-free worker; re-exported here)
HINT_EXCERPT_MAX = 80
RETRY_TITLE = "Retrying with your hint"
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
    BuildStatus.awaiting_approval: "Waiting for plan approval",
    BuildStatus.publishing: "Opening the pull request",
}

# Sentences for the failure kinds the server itself sets (spec/agent.md §8; the worker owns the rest).
SERVER_FAILURES = {
    FailureKind.interrupted: "The build machine stopped while working.",
    FailureKind.internal: "code0 hit an internal error.",
    FailureKind.usage_limit_stuck: "Claude's usage limit kept this build paused for more than a day.",
    FailureKind.plan_invalid: "code0 couldn't write a usable plan for this change.",
    FailureKind.no_changes: "code0 finished without changing anything.",
    FailureKind.publish_refused: "code0 refused to publish this change.",
}


def timeout_sentence(hours: float) -> str:
    n = f"{hours:g}"
    return f"The build took longer than the {n}-hour limit."


# ---- the state machine (M8) ------------------------------------------------------------------------


def _as_status(value: BuildStatus | str | None) -> BuildStatus | None:
    try:
        return BuildStatus(value) if value is not None else None
    except ValueError:
        return None


def allowed(frm: BuildStatus | str | None, to: BuildStatus | str | None) -> bool:
    """True when ``frm → to`` is an edge of ``ALLOWED`` (unknown statuses → False)."""
    a, b = _as_status(frm), _as_status(to)
    return a is not None and b is not None and b in ALLOWED[a]


REPO_CHANGE_REFUSALS = {
    "retry": "Hint & retry isn't available for repo changes yet — start a new change.",
    "iterate": "Repo changes can't be iterated — start a new change on the repo.",
    "export": "This is a change to an existing repo — its code is in the pull request.",
    "download": "Repo changes have no download — the code is on GitHub.",
}


def refuse_repo_change(build: Build, action: str) -> None:
    """409 ``conflict`` (``detail.reason = "repo_change"``) when ``build`` is a repo change and ``action``
    (``retry`` / ``iterate`` / ``export`` / ``download``) has no meaning for it (spec/api.md → R3)."""
    if build.kind == BuildKind.repo_change.value:
        raise AppError("conflict", REPO_CHANGE_REFUSALS[action], detail={"reason": "repo_change"})


def _kind_allows(frm: BuildStatus | str | None, to: BuildStatus | str | None, kind: str | None) -> bool:
    """The kind rules on top of ``ALLOWED``: the R3 edges are for ``repo_change`` builds only, and a repo
    change never goes ``running``/``waiting`` → ``succeeded``."""
    a, b = _as_status(frm), _as_status(to)
    if a is None or b is None:
        return False
    if kind == BuildKind.repo_change.value:
        return (a, b) not in REPO_CHANGE_REFUSED
    return (a, b) not in R3_EDGES


def edge_ok(build: Build, to: BuildStatus | str | None) -> bool:
    """``allowed`` plus the build's kind rules (``build.kind`` None = a not-yet-flushed ``mvp``)."""
    return allowed(build.status, to) and _kind_allows(build.status, to, build.kind or BuildKind.mvp.value)


def _set_status(session: Session, build: Build, status: BuildStatus | str, title: str | None = None,
                **detail: Any) -> Event:
    """Write the status + its ``status`` event, unchecked. Private: ``transition`` is the only caller
    in the service besides the checked ``set_status`` alias below."""
    status = BuildStatus(status)
    old = build.status
    build.status = status.value
    if status == BuildStatus.queued:
        build.claude_pool = None   # R2-D: the next dispatch picks the pool again
    elif status in (BuildStatus.awaiting_approval, BuildStatus.publishing):
        # R3: no worker holds the build any more; the slot is freed by the status itself and
        # ``claude_pool`` stays (the change session resumes on the same login pool).
        retire_token(build)
        if status == BuildStatus.publishing:
            questions.cancel_pending(session, build.id)
    build.updated_at = utcnow()
    return events.append(session, build.id, EventKind.status, title or STATUS_TITLES[status],
                         {"status": status.value, "from": old, **detail})


def transition(session: Session, build: Build, to: BuildStatus | str, *, title: str | None = None,
               **detail: Any) -> bool:
    """``build.status`` → ``to`` with its ``status`` event; ``False`` (nothing written) when the edge
    is not in ``ALLOWED``."""
    if not edge_ok(build, to):
        log.info("transition_refused", extra={"build_id": build.id, "from": build.status,
                                              "to": str(to)})
        return False
    _set_status(session, build, to, title, **detail)
    return True


def set_status(session: Session, build: Build, status: BuildStatus | str, title: str | None = None,
               **detail: Any) -> Event:
    """The pre-5F name (``queue.set_status``), now checked: ``transition`` plus the written ``status``
    event; a disallowed edge raises ``AppError(conflict)`` and writes nothing."""
    if not edge_ok(build, status):
        raise AppError("conflict", "That status change is not allowed.",
                       detail={"status": build.status, "to": str(status)})
    return _set_status(session, build, status, title, **detail)


# ---- tokens --------------------------------------------------------------------------------------


RETIRED_PREFIX = "retired:"


def retire_token(build: Build) -> None:
    """At a terminal transition: the bridge token stops working for the ask bridge (the stored value
    no longer equals any token's hash) but stays verifiable for the worker's one
    ``POST /internal/builds/<id>/finished`` nudge (spec/api.md → Internal)."""
    h = build.bridge_token_hash
    build.bridge_token_hash = RETIRED_PREFIX + h if h and not h.startswith(RETIRED_PREFIX) else h


# ---- builds and the queue ----------------------------------------------------------------------------


def lock_build(session: Session, build_id: str) -> Build | None:
    return session.execute(
        select(Build).where(Build.id == build_id).with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()


def is_parked(build: Build) -> bool:
    """A usage-limit pause whose worker exited (H3): ``paused`` with ``parked_at`` set."""
    return build.status == BuildStatus.paused and build.parked_at is not None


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


def _queued_in_pool(session: Session, pool: str, *extra: Any) -> list[Any]:
    """Queued builds ``(id, tenant)`` in FIFO order whose tenant's NEW work runs on ``pool``."""
    from code0.claude.policy import get_policy

    rows = session.execute(
        select(Build.id, Build.tenant).where(Build.status == BuildStatus.queued.value, *extra)
        .order_by(Build.queued_at, Build.created_at, Build.id)).all()
    if not rows:
        return []
    mapping = get_policy().pools(session, {t for _, t in rows})
    return [r for r in rows if mapping.get(r.tenant) == pool]


def queue_positions(session: Session, pool: str) -> dict[str, int]:
    """1-based place of each queued build among the queued builds of its login pool (R2-D: on the shared
    owner pool that includes other teams' builds — a number only)."""
    return {r.id: i for i, r in enumerate(_queued_in_pool(session, pool), start=1)}


def build_pool(session: Session, build: Build) -> str:
    """The pool a NEW start of this build's tenant runs on (``policy.pools``)."""
    from code0.claude.policy import get_policy

    return get_policy().pools(session, {build.tenant})[build.tenant]


def queue_position(session: Session, build: Build) -> int | None:
    if build.status != BuildStatus.queued:
        return None
    return queue_positions(session, build_pool(session, build)).get(build.id)


def enqueue(session: Session, build_id: str) -> int:
    """intake → queued (called by intake once the brief is written). Returns the queue position."""
    build = lock_build(session, build_id)
    if build is None:
        raise AppError("not_found", "Build not found.")
    if build.status != BuildStatus.intake:
        raise AppError("conflict", "Only a build in intake can be queued.",
                       detail={"status": build.status})
    now = utcnow()
    # 1-based position among the queued builds of its login pool once this one joins (queue_positions' order)
    ahead = _queued_in_pool(
        session, build_pool(session, build), Build.id != build.id,
        tuple_(Build.queued_at, Build.created_at, Build.id) < tuple_(now, build.created_at, build.id))
    position = len(ahead) + 1
    build.queued_at = now
    build.stage = Stage.queued.value
    transition(session, build, BuildStatus.queued, title=f"Queued (#{position})", position=position)
    log.info("dispatch", extra={"build_id": build_id, "action": "queued", "position": position,
                                "pool": build_pool(session, build)})
    return position


def pause_events(session: Session, build_id: str) -> list[Event]:
    return list(session.execute(
        select(Event).where(Event.build_id == build_id,
                            Event.kind.in_([EventKind.paused.value, EventKind.resumed.value,
                                            EventKind.status.value]))
        .order_by(Event.seq)
    ).scalars())


_pause_events = pause_events   # the pre-5F name


def account_open_pause(session: Session, build: Build, now=None) -> None:
    """A ``paused`` build leaving its pause: the open pause → ``paused_seconds``, ``paused_until`` off."""
    if build.status != BuildStatus.paused:
        return
    now = now or utcnow()
    build.paused_seconds = (build.paused_seconds or 0) + int(
        timers.open_pause_seconds(pause_events(session, build.id), now))
    build.paused_until = None


def finish(session: Session, build: Build, status: BuildStatus | str, *,
           failure_kind: FailureKind | str | None = None, reason: str | None = None,
           by_name: str | None = None) -> bool:
    """Server-side terminal transition (cancelled / failed). ``False`` (nothing written) when the
    build's status has no edge to ``status``."""
    status = BuildStatus(status)
    if not edge_ok(build, status):
        log.info("transition_refused", extra={"build_id": build.id, "from": build.status,
                                              "to": status.value})
        return False
    now = utcnow()
    account_open_pause(session, build, now)
    stage = build.stage
    build.finished_at = now
    retire_token(build)
    build.claim_hash = None          # an unredeemed claim dies with the build (Phase 4, 4B)
    build.claim_expires_at = None
    build.parked_at = None           # a parked build ends without a worker (H3)
    if failure_kind is not None:
        build.failure_kind = FailureKind(failure_kind).value
        build.failure_reason = reason
    questions.cancel_pending(session, build.id)
    transition(session, build, status)
    if status == BuildStatus.failed:
        events.append(session, build.id, EventKind.failed, f"Failed: {reason or 'unknown error'}",
                      {"failure_kind": build.failure_kind, "stage": stage})
    elif status == BuildStatus.cancelled:
        title = f"Cancelled by {by_name}" if by_name else "Cancelled"
        events.append(session, build.id, EventKind.cancelled, title, {"by": by_name})
    log.info("dispatch", extra={"build_id": build.id, "action": status.value,
                                "failure_kind": build.failure_kind})
    return True


def request_cancel(session: Session, build: Build, user_name: str) -> bool:
    """True if cancelled at once; False if the worker was asked to stop (cancel_requested)."""
    if build.status in TERMINAL_STATUSES:
        raise AppError("conflict", "This build has already finished.", detail={"status": build.status})
    if (build.status in (BuildStatus.intake, BuildStatus.queued, BuildStatus.awaiting_approval,
                         BuildStatus.publishing) or is_parked(build)):
        # no worker to stop (R3: awaiting_approval / publishing have none either) (H3: a parked build's worker has exited)
        finish(session, build, BuildStatus.cancelled, by_name=user_name)
        return True
    if not build.cancel_requested:
        build.cancel_requested = True
        events.append(session, build.id, EventKind.note, f"Cancel requested by {user_name}",
                      {"cancel_requested_by": user_name})
    return False


def cancel_requested_by(session: Session, build_id: str) -> str | None:
    ev = session.execute(
        select(Event).where(Event.build_id == build_id, Event.kind == EventKind.note.value,
                            Event.detail.has_key("cancel_requested_by"))
        .order_by(Event.seq.desc()).limit(1)
    ).scalar_one_or_none()
    return (ev.detail or {}).get("cancel_requested_by") if ev else None


_cancel_requested_by = cancel_requested_by   # the pre-5F name


# ---- hint & retry (Phase 3, slice 3D; spec/data.md → Build lifecycle) -------------------------------


def hint_excerpt(hint: str, limit: int = HINT_EXCERPT_MAX) -> str:
    flat = " ".join((hint or "").split())
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "…"


def retry(session: Session, build: Build, hint: str, *, user_id: Any, user_name: str,
          max_retries: int | None = None) -> Build:
    """``failed`` ──retry(hint)──► ``queued``, in the caller's transaction (``build`` locked).

    The current failure is appended to ``hints`` with the hint; ``retry_count`` + 1,
    ``retry_pending``; failure fields / ``finished_at`` cleared; ``cancel_requested`` off,
    ``resume_attempts`` 0; ``queued_at = now`` (back of its login pool's queue); ``attempt_started_at``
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
    build.parked_at = None
    # The failed attempt's (retired) bridge token dies here, as on requeue: until the next claim mints
    # a fresh one, no bridge token is valid for this build (4B audit).
    build.bridge_token_hash = None
    build.stage = Stage.queued.value
    events.append(session, build.id, EventKind.retry, f"Retry {attempt} — hint from {user_name}",
                  {"attempt": attempt, "hint_excerpt": hint_excerpt(hint)})
    transition(session, build, BuildStatus.queued, title=RETRY_TITLE, reason="retry", retry=attempt)
    log.info("dispatch", extra={"build_id": build.id, "action": "retry_queued", "attempt": attempt})
    return build
