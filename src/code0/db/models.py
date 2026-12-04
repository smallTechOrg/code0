"""ORM models for every Phase-1 table (spec/data.md) + the shared enums.

Enums are ``StrEnum``s stored as plain text columns. Time comes only from ``utcnow()``
(monkeypatchable).
"""

from __future__ import annotations

import base64
import os
import uuid
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    return datetime.now(UTC)


def new_build_id() -> str:
    """``b_`` + 10 lowercase base32 chars."""
    return "b_" + base64.b32encode(os.urandom(10)).decode("ascii").lower()[:10]


class Role(StrEnum):
    viewer = "viewer"
    editor = "editor"
    admin = "admin"


ROLE_ORDER = {Role.viewer: 0, Role.editor: 1, Role.admin: 2}


class BuildStatus(StrEnum):
    intake = "intake"
    queued = "queued"
    running = "running"
    waiting = "waiting"
    paused = "paused"
    succeeded = "succeeded"
    failed = "failed"
    cancelled = "cancelled"


TERMINAL_STATUSES = frozenset({BuildStatus.succeeded, BuildStatus.failed, BuildStatus.cancelled})
SLOT_STATUSES = frozenset({BuildStatus.running, BuildStatus.waiting, BuildStatus.paused})


class Scope(StrEnum):
    phase1 = "phase1"
    full = "full"


class CardSource(StrEnum):
    intake = "intake"
    build = "build"


class CardStatus(StrEnum):
    pending = "pending"
    answered = "answered"
    assumed = "assumed"
    error = "error"
    cancelled = "cancelled"


class EventKind(StrEnum):
    stage = "stage"
    status = "status"
    progress = "progress"
    subagent = "subagent"
    gate_pass = "gate_pass"
    gate_fail = "gate_fail"
    commit = "commit"
    note = "note"
    intake_round = "intake_round"
    brief_ready = "brief_ready"
    needs_you = "needs_you"
    answered = "answered"
    assumed = "assumed"
    paused = "paused"
    resumed = "resumed"
    demo_ready = "demo_ready"
    failed = "failed"
    done = "done"
    cancelled = "cancelled"


class Stage(StrEnum):
    intake = "intake"
    queued = "queued"
    build_started = "build_started"
    spec = "spec"
    scaffold = "scaffold"
    phase = "phase"
    gate = "gate"
    verify = "verify"
    done = "done"


class ClaudeState(StrEnum):
    ok = "ok"
    near_limit = "near_limit"
    limited = "limited"


class DemoStatus(StrEnum):
    none = "none"
    ready = "ready"


class FailureKind(StrEnum):
    cli_missing = "cli_missing"
    auth = "auth"
    usage_limit_stuck = "usage_limit_stuck"
    transient_exhausted = "transient_exhausted"
    max_turns = "max_turns"
    execution_error = "execution_error"
    agent_blocked = "agent_blocked"
    no_manifest = "no_manifest"
    demo_boot_failed = "demo_boot_failed"
    timeout = "timeout"
    crashed = "crashed"
    interrupted = "interrupted"
    storage_error = "storage_error"
    internal = "internal"


TZ = DateTime(timezone=True)


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    __table_args__ = (UniqueConstraint("tenant", "sub", name="uq_users_tenant_sub"),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    tenant: Mapped[str] = mapped_column(Text, nullable=False)
    sub: Mapped[str] = mapped_column(Text, nullable=False)
    email: Mapped[str] = mapped_column(Text, nullable=False, default="")
    name: Mapped[str] = mapped_column(Text, nullable=False, default="")
    picture: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, default=utcnow)
    last_login_at: Mapped[datetime] = mapped_column(TZ, nullable=False, default=utcnow)


class WebSession(Base):
    __tablename__ = "web_sessions"

    id_hash: Mapped[str] = mapped_column(Text, primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    role: Mapped[str] = mapped_column(Text, nullable=False)
    csrf_token: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, default=utcnow)
    expires_at: Mapped[datetime] = mapped_column(TZ, nullable=False)


class Build(Base):
    __tablename__ = "builds"
    __table_args__ = (Index("ix_builds_tenant_status_queued_at", "tenant", "status", "queued_at"),)

    id: Mapped[str] = mapped_column(Text, primary_key=True, default=new_build_id)
    tenant: Mapped[str] = mapped_column(Text, nullable=False)
    created_by: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id"), nullable=False
    )
    idea: Mapped[str] = mapped_column(Text, nullable=False)
    scope: Mapped[str] = mapped_column(Text, nullable=False, default=Scope.phase1.value)
    skip_intake: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    intake_round: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    title: Mapped[str | None] = mapped_column(Text, nullable=True)
    brief: Mapped[str | None] = mapped_column(Text, nullable=True)
    phase1_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    assumptions: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    status: Mapped[str] = mapped_column(Text, nullable=False, default=BuildStatus.intake.value)
    stage: Mapped[str | None] = mapped_column(Text, nullable=True)
    claude_session_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    runner_ref: Mapped[str | None] = mapped_column(Text, nullable=True)
    bridge_token_hash: Mapped[str | None] = mapped_column(Text, nullable=True)
    cancel_requested: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    heartbeat_at: Mapped[datetime | None] = mapped_column(TZ, nullable=True)
    paused_until: Mapped[datetime | None] = mapped_column(TZ, nullable=True)
    paused_seconds: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    resume_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0,
                                                 server_default=text("0"))
    failure_kind: Mapped[str | None] = mapped_column(Text, nullable=True)
    failure_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    output_tail: Mapped[str | None] = mapped_column(Text, nullable=True)
    result_summary: Mapped[str | None] = mapped_column(Text, nullable=True)
    demo_status: Mapped[str] = mapped_column(Text, nullable=False, default=DemoStatus.none.value)
    last_seq: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, default=utcnow)
    queued_at: Mapped[datetime | None] = mapped_column(TZ, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(TZ, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(TZ, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(TZ, nullable=False, default=utcnow, onupdate=utcnow)


class QuestionCard(Base):
    __tablename__ = "question_cards"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    build_id: Mapped[str] = mapped_column(
        Text, ForeignKey("builds.id", ondelete="CASCADE"), nullable=False, index=True
    )
    source: Mapped[str] = mapped_column(Text, nullable=False)
    round: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ack: Mapped[str | None] = mapped_column(Text, nullable=True)
    context: Mapped[str | None] = mapped_column(Text, nullable=True)
    questions: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False, default=list)
    status: Mapped[str] = mapped_column(Text, nullable=False, default=CardStatus.pending.value)
    answers: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONB, nullable=True)
    answered_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id"), nullable=True
    )
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    deadline_at: Mapped[datetime] = mapped_column(TZ, nullable=False)
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, default=utcnow)
    answered_at: Mapped[datetime | None] = mapped_column(TZ, nullable=True)
    consumed_at: Mapped[datetime | None] = mapped_column(TZ, nullable=True)


class Event(Base):
    __tablename__ = "events"

    build_id: Mapped[str] = mapped_column(
        Text, ForeignKey("builds.id", ondelete="CASCADE"), primary_key=True
    )
    seq: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    detail: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, default=dict, server_default=text("'{}'::jsonb")
    )
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, default=utcnow)


class ClaudeStatus(Base):
    __tablename__ = "claude_status"

    tenant: Mapped[str] = mapped_column(Text, primary_key=True)
    state: Mapped[str] = mapped_column(Text, nullable=False, default=ClaudeState.ok.value)
    resets_at: Mapped[datetime | None] = mapped_column(TZ, nullable=True)
    message: Mapped[str] = mapped_column(Text, nullable=False, default="")
    updated_at: Mapped[datetime] = mapped_column(TZ, nullable=False, default=utcnow)


ALL_TABLES = ("users", "web_sessions", "builds", "question_cards", "events", "claude_status")
