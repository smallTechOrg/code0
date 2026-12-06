"""Highlight event log (spec/data.md → events).

Design reused from the old ``ontheroad/sessions/store.py``: ``seq`` is assigned in ONE locked append
— here a Postgres row lock on the build (``SELECT … FOR UPDATE``) in the same transaction that bumps
``builds.last_seq`` — so writers in different processes never collide and seq has no gaps.

``event=highlight`` is logged when the appending transaction commits (session hooks below), so the
log only ever shows highlights that exist; a rolled-back append (or savepoint) logs nothing.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import event as sa_event
from sqlalchemy import select
from sqlalchemy.orm import Session, SessionTransaction

from code0.db.models import Build, Event, EventKind, utcnow
from code0.logging import get_logger

log = get_logger("code0.events")

TITLE_MAX = 120
_PENDING_LOGS = "code0.pending_highlight_logs"  # session.info key: [(transaction, log fields)]


class UnknownBuild(LookupError):
    pass


def clip_title(title: str, limit: int = TITLE_MAX) -> str:
    title = " ".join(str(title).split())
    return title if len(title) <= limit else title[: limit - 1].rstrip() + "…"


def append(session: Session, build_id: str, kind: str | EventKind, title: str,
           detail: dict[str, Any] | None = None) -> Event:
    """Append one highlight; returns the flushed Event (caller's transaction commits)."""
    kind = EventKind(kind)  # ValueError on an unknown kind
    # populate_existing: the caller's session may already hold this Build (identity map, and the
    # factory uses expire_on_commit=False) with a last_seq another writer has since moved past.
    build = session.execute(
        select(Build).where(Build.id == build_id).with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if build is None:
        raise UnknownBuild(build_id)
    now = utcnow()
    seq = build.last_seq + 1
    event = Event(build_id=build_id, seq=seq, kind=kind.value, title=clip_title(title),
                  detail=dict(detail or {}), created_at=now)
    session.add(event)
    build.last_seq = seq
    build.updated_at = now
    session.flush()
    _log_on_commit(session, {"build_id": build_id, "seq": seq, "kind": kind.value,
                             "title": event.title})
    return event


def since(session: Session, build_id: str, seq: int = 0, limit: int | None = None) -> list[Event]:
    """Events with ``seq > seq`` in order."""
    stmt = select(Event).where(Event.build_id == build_id, Event.seq > seq).order_by(Event.seq)
    if limit is not None:
        stmt = stmt.limit(limit)
    return list(session.execute(stmt).scalars())


def to_dict(event: Event) -> dict[str, Any]:
    return {
        "seq": event.seq,
        "kind": event.kind,
        "title": event.title,
        "detail": event.detail or {},
        "created_at": event.created_at.isoformat(),
    }


# ---- event=highlight, logged on commit only -----------------------------------------------------


def _log_on_commit(session: Session, fields: dict[str, Any]) -> None:
    transaction = session.get_nested_transaction() or session.get_transaction()
    session.info.setdefault(_PENDING_LOGS, []).append((transaction, fields))


def _inside(transaction: SessionTransaction | None, ancestor: SessionTransaction) -> bool:
    while transaction is not None:
        if transaction is ancestor:
            return True
        transaction = transaction.parent
    return False


@sa_event.listens_for(Session, "after_commit")
def _log_committed_highlights(session: Session) -> None:
    if session.get_nested_transaction() is not None:
        return  # a savepoint was released: durable only once the outermost transaction commits
    for _, fields in session.info.pop(_PENDING_LOGS, ()):
        log.info("highlight", extra=fields)


@sa_event.listens_for(Session, "after_soft_rollback")
def _forget_rolled_back_highlights(session: Session, previous_transaction: SessionTransaction) -> None:
    pending = session.info.get(_PENDING_LOGS)
    if pending:
        session.info[_PENDING_LOGS] = [(t, f) for t, f in pending
                                       if not _inside(t, previous_transaction)]


@sa_event.listens_for(Session, "after_transaction_end")
def _forget_unlogged_highlights(session: Session, transaction: SessionTransaction) -> None:
    if transaction.parent is None:  # outermost transaction over (committed, rolled back or closed)
        session.info.pop(_PENDING_LOGS, None)
