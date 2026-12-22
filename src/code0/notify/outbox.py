"""The notifications outbox sweep (spec/architecture.md → "Notifications", spec/agent.md §11).

``sweep(limit, budget_s)``:

1. **Enqueue.** For every build with ``notify`` and ``last_seq > notify_cursor``: lock the build row,
   read its events with ``seq > notify_cursor``, insert one ``notifications`` row per trigger
   (``needs_you`` → ``needs_you``; ``status`` with ``detail.status`` ``succeeded``/``failed`` → that kind)
   with ``INSERT … ON CONFLICT (build_id, event_seq) DO NOTHING``, advance ``notify_cursor`` to
   ``last_seq`` — one transaction per build.
2. **Send.** Repeatedly claim ONE due row (``pending``, ``next_attempt_at ≤ now``, ``FOR UPDATE SKIP
   LOCKED``) by pushing its ``next_attempt_at`` out by a lease, build the message, commit, call
   ``Notifier.send()`` with no transaction open, then record the outcome: ``sent`` / transient retry
   (``attempts`` + 1, backoff 30 s, 2 min, 8 min, 30 min; the 5th failed attempt → ``failed``) /
   ``failed`` on a permanent result. ``CODE0_NOTIFIER=none`` → ``skipped`` without sending. A row whose
   build has since switched notifications off → ``skipped`` (``notify_off``).

The lease keeps two concurrent sweeps (threads or processes) from sending the same row; the unique
``(build_id, event_seq)`` keeps them from enqueueing it twice. A crash between claim and record only
delays the row until the lease ends (Zer0 dedupes by ``dedupe_key``). Returns the number sent.
"""

from __future__ import annotations

import time
from datetime import timedelta
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from code0 import events as events_mod
from code0 import questions
from code0.config import get_settings
from code0.db.engine import session_scope
from code0.db.models import (
    Build,
    BuildKind,
    BuildStatus,
    Event,
    EventKind,
    NotificationKind,
    NotificationRow,
    NotificationStatus,
    RepoChange,
    User,
    utcnow,
)
from code0.logging import get_logger

from . import messages
from . import zer0 as zer0_mod
from .base import Notification, Notifier, SendResult, get_notifier

log = get_logger("code0.notify")

MAX_ATTEMPTS = 5
BACKOFF_S = (30, 120, 480, 1800)   # after attempts 1..4
LEASE_S = 60                       # > the notifier's whole-send cap (zer0.TOTAL_S)
MIN_SEND_S = 1.0                   # don't start another send with less budget than this left
ENQUEUE_BUILDS_MAX = 200
TERMINAL_KINDS = {BuildStatus.succeeded.value: NotificationKind.succeeded.value,
                  BuildStatus.failed.value: NotificationKind.failed.value}


def trigger_kind(kind: str, detail: dict[str, Any] | None) -> str | None:
    """The notification kind an event triggers, or None (spec/agent.md §11)."""
    if kind == EventKind.needs_you:
        return NotificationKind.needs_you.value
    if kind == EventKind.status:
        return TERMINAL_KINDS.get(str((detail or {}).get("status")))
    return None


def backoff_s(attempts: int) -> int:
    """Delay before the next try after ``attempts`` failed tries (1-based)."""
    return BACKOFF_S[min(max(attempts, 1), len(BACKOFF_S)) - 1]


# ---- 1. enqueue -------------------------------------------------------------------------------------


def _enqueue_build(s: Session, build_id: str) -> int:
    build = s.execute(select(Build).where(Build.id == build_id).with_for_update()
                      .execution_options(populate_existing=True)).scalar_one_or_none()
    if build is None or not build.notify or build.last_seq <= build.notify_cursor:
        return 0
    sub = s.execute(select(User.sub).where(User.id == build.created_by)).scalar_one_or_none()
    rows = s.execute(
        select(Event.seq, Event.kind, Event.detail)
        .where(Event.build_id == build.id, Event.seq > build.notify_cursor, Event.seq <= build.last_seq,
               Event.kind.in_([EventKind.needs_you.value, EventKind.status.value]))
        .order_by(Event.seq)
    ).all()
    added = 0
    now = utcnow()
    for seq, kind, detail in rows:
        nkind = trigger_kind(kind, detail)
        if nkind is None or sub is None:
            continue
        result = s.execute(
            pg_insert(NotificationRow).values(
                build_id=build.id, event_seq=seq, tenant=build.tenant, recipient_sub=sub, kind=nkind,
                status=NotificationStatus.pending.value, attempts=0, next_attempt_at=now,
                created_at=now,
            ).on_conflict_do_nothing(index_elements=["build_id", "event_seq"])
            .returning(NotificationRow.id)
        )
        # count RETURNING rows: psycopg reports ``rowcount == -1`` for this one-row insert
        added += len(result.all())
    build.notify_cursor = build.last_seq
    return added


def enqueue_new(deadline: float | None = None) -> int:
    """Phase 1 of the sweep; returns the number of new outbox rows. Stops early (the next sweep
    picks the rest up) once the monotonic ``deadline`` has passed."""
    with session_scope() as s:
        ids = list(s.execute(
            select(Build.id).where(Build.notify.is_(True), Build.last_seq > Build.notify_cursor)
            .order_by(Build.updated_at).limit(ENQUEUE_BUILDS_MAX)
        ).scalars())
    added = 0
    for build_id in ids:
        if deadline is not None and time.monotonic() >= deadline:
            break
        with session_scope() as s:
            added += _enqueue_build(s, build_id)
    return added


def enqueue_build(build_id: str) -> int:
    """Enqueue one build's new rows (the ``/finished`` fast path)."""
    with session_scope() as s:
        return _enqueue_build(s, build_id)


# ---- 2. send ----------------------------------------------------------------------------------------


def compose(s: Session, row: NotificationRow, build: Build) -> Notification:
    """The message for ``row`` from current build facts (spec/agent.md §11)."""
    public = get_settings().public_url
    url = messages.build_url(public, build.id)
    demo_url: str | None = None
    deadline = None
    action: dict[str, Any] | None = None
    if row.kind == NotificationKind.needs_you:
        event = s.get(Event, (build.id, row.event_seq))
        detail = (event.detail if event else None) or {}
        if detail.get("plan") is True:   # R3: a repo change's plan waits for approval — no deadline
            change = s.get(RepoChange, build.id)
            plan = change.plan if change is not None and isinstance(change.plan, dict) else {}
            # the event's own recorded facts (the plan may have been revised since); old events fall back to the plan
            summary = detail["summary"] if isinstance(detail.get("summary"), str) else str(plan.get("summary") or "")
            files = detail["files"] if isinstance(detail.get("files"), int) else len(plan.get("files") or [])
            version = int(detail.get("plan_version") or (change.plan_version if change else 0) or 0)
            current = change is not None and int(change.plan_version or 0) == version
            paths = [(str(f.get("path") or ""), str(f.get("change") or "")) for f in (plan.get("files") or [])
                     if isinstance(f, dict)] if current else []
            risks = [str(r) for r in (plan.get("risks") or []) if isinstance(r, str)] if current else []
            title, text = messages.plan_ready(
                build.title, summary, version=version, files=files, build_id=build.id, paths=paths,
                test_command=(plan.get("test_command") if current and isinstance(plan.get("test_command"), str)
                              else None), risks=risks)
            # Zer0 shows this as an Approve button in the thread; the click runs code0's own tool as the clicker,
            # so code0 still checks the editor role and that this plan version is the current one.
            action = {"tool": "approve_repo_change", "label": "Approve plan",
                      "args": {"change_id": build.id, "plan_version": version}} if version else None
        elif detail.get("publish") is True:   # R4-B: the approver's GitHub access ran out before publishing
            change = s.get(RepoChange, build.id)
            result = change.result if change is not None and isinstance(change.result, dict) else {}
            tests = result.get("tests") if isinstance(result.get("tests"), dict) else {}
            title, text = messages.publish_needed(build.title, str(tests.get("status") or "none"), build.id)
        else:
            card = questions.get_card(s, build.id, detail.get("card_id") or "")
            context = card.context if card else None
            asked = [str(q.get("text", "")) for q in (card.questions if card else []) or []]
            deadline = card.deadline_at if card else None
            title, text = messages.needs_you(build.title, context, asked)
    elif row.kind == NotificationKind.succeeded and build.kind == BuildKind.repo_change.value:
        change = s.get(RepoChange, build.id)      # R3-G: the pull request, never a demo
        title, text = messages.pr_opened(build.title, change.pr_url if change else None,
                                         bool(change.pr_draft) if change else False)
    elif row.kind == NotificationKind.succeeded:
        from code0.builds import timers

        demo_url = messages.demo_url(public, build.id)
        total = timers.compute(build, events_mod.since(s, build.id, 0))["total_s"]
        title, text = messages.succeeded(build.title, total, demo_url)
    else:
        from code0.demos import partial

        try:
            described = partial.describe(s, build)
        except Exception:  # noqa: BLE001 — a missing partial demo never blocks the notification
            described = None
        if described and described.get("url"):
            demo_url = messages.absolute(public, str(described["url"]))
        title, text = messages.failed(build.title, build.failure_reason, demo_url)
    return Notification(tenant=row.tenant, recipient_sub=row.recipient_sub, kind=row.kind,
                        build_id=build.id, event_seq=row.event_seq, title=title, text=text, url=url,
                        demo_url=demo_url, deadline_at=deadline, action=action)


def _claim(notifier: Notifier, build_id: str | None = None
           ) -> tuple[Any, Notification | None, str | None] | None:
    """Claim one due row (of ``build_id`` only, if given). → ``(row_id, notification, None)`` to
    send, ``(row_id, None, status)`` when it was closed without sending, or None when nothing is due."""
    with session_scope() as s:
        now = utcnow()
        stmt = select(NotificationRow).where(
            NotificationRow.status == NotificationStatus.pending.value,
            NotificationRow.next_attempt_at <= now)
        if build_id is not None:
            stmt = stmt.where(NotificationRow.build_id == build_id)
        row = s.execute(
            stmt.order_by(NotificationRow.next_attempt_at, NotificationRow.created_at)
            .limit(1).with_for_update(skip_locked=True)
        ).scalar_one_or_none()
        if row is None:
            return None
        build = s.get(Build, row.build_id)
        if notifier.name == "none" or build is None or not build.notify:
            row.status = NotificationStatus.skipped.value
            row.last_error = "notifier_none" if notifier.name == "none" else "notify_off"
            _log_outcome(row, notifier.name, NotificationStatus.skipped.value, row.last_error)
            return row.id, None, row.status
        try:
            with s.begin_nested():   # a failed SQL statement inside compose must not poison s
                notification = compose(s, row, build)
        except Exception as exc:  # noqa: BLE001 — one bad row never blocks the others
            row.status = NotificationStatus.failed.value
            row.last_error = "compose_error"
            log.warning("notify_compose_error", extra={
                "build_id": row.build_id, "event_seq": row.event_seq, "kind": row.kind,
                "error_type": type(exc).__name__})
            _log_outcome(row, notifier.name, row.status, row.last_error)
            return row.id, None, row.status
        row.next_attempt_at = now + timedelta(seconds=LEASE_S)  # lease while we send
        return row.id, notification, None


def _record(row_id: Any, notifier: Notifier, result: SendResult) -> str:
    with session_scope() as s:
        row = s.get(NotificationRow, row_id, with_for_update=True)
        if row is None or row.status != NotificationStatus.pending.value:
            return "gone"
        now = utcnow()
        row.attempts = (row.attempts or 0) + 1
        if result.ok:
            row.status = NotificationStatus.sent.value
            row.sent_at = now
            row.last_error = None
        elif result.permanent or row.attempts >= MAX_ATTEMPTS:
            row.status = NotificationStatus.failed.value
            row.last_error = (result.reason or "error")[:60]
        else:
            row.next_attempt_at = now + timedelta(seconds=backoff_s(row.attempts))
            row.last_error = (result.reason or "error")[:60]
        status = row.status if row.status != NotificationStatus.pending.value else "retry"
        if not (result.ok and getattr(notifier, "logs_itself", False)):
            _log_outcome(row, notifier.name, status, row.last_error)
        return row.status


def _log_outcome(row: NotificationRow, notifier: str, status: str, reason: str | None) -> None:
    log.info("notify", extra={"notifier": notifier, "status": status, "kind": row.kind,
                              "build_id": row.build_id, "event_seq": row.event_seq,
                              "tenant": row.tenant, "attempts": row.attempts, "reason": reason})


def _send(notifier: Notifier, n: Notification, left_s: float) -> SendResult:
    if getattr(notifier, "accepts_max_s", False):
        return notifier.send(n, max_s=left_s)  # type: ignore[call-arg]
    return notifier.send(n)


def send_due(limit: int = 50, budget_s: float = 10.0, notifier: Notifier | None = None, *,
             build_id: str | None = None, deadline: float | None = None) -> int:
    """Phase 2 of the sweep; returns the number sent. ``build_id`` → only that build's rows;
    ``deadline`` (monotonic) overrides ``budget_s``."""
    notifier = notifier or get_notifier()
    deadline = deadline if deadline is not None else time.monotonic() + budget_s
    sent = handled = 0
    while handled < limit:
        left = deadline - time.monotonic()
        if left <= 0 or (handled and left < MIN_SEND_S):
            break
        claimed = _claim(notifier, build_id)
        if claimed is None:
            break
        handled += 1
        row_id, notification, closed = claimed
        if notification is None:
            continue
        result = _send(notifier, notification, max(0.0, deadline - time.monotonic()))
        if _record(row_id, notifier, result) == NotificationStatus.sent.value:
            sent += 1
    return sent


def sweep(limit: int = 50, budget_s: float = 10.0, build_id: str | None = None) -> int:
    """Enqueue new outbox rows, then send due ones within ``budget_s``; returns the sent count.

    ``build_id`` (optional, the ``/finished`` caller): that build's rows are enqueued and sent first,
    then the remaining budget goes to everyone else's."""
    deadline = time.monotonic() + budget_s
    sent = 0
    if build_id is not None:
        enqueue_build(build_id)
        sent += send_due(limit=limit, notifier=None, build_id=build_id, deadline=deadline)
        if time.monotonic() >= deadline:
            return sent
    enqueue_new(deadline=deadline)
    return sent + send_due(limit=limit, deadline=deadline)


RETENTION = timedelta(days=90)
_PRUNABLE = (NotificationStatus.sent.value, NotificationStatus.skipped.value,
             NotificationStatus.failed.value)


def prune(now=None) -> int:
    """Phase 5 (L6; spec/data.md → Retention): delete ``sent`` / ``skipped`` / ``failed`` rows created
    more than 90 days ago; ``pending`` rows are always kept. Run hourly by the tick. Returns the count."""
    cutoff = (now or utcnow()) - RETENTION
    with session_scope() as s:
        return s.execute(delete(NotificationRow).where(
            NotificationRow.status.in_(_PRUNABLE), NotificationRow.created_at < cutoff)).rowcount or 0


assert zer0_mod.TOTAL_S < LEASE_S, "a send must end before its outbox lease does"
