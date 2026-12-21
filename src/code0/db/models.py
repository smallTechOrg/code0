"""ORM models for every table (spec/data.md; Phase 3 fields from ``0003_away_mode``, Phase 4 fields and
tables from ``0004_living_projects``, Phase 5 fields from ``0005_hardening``) + shared enums.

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
    CheckConstraint,
    DateTime,
    Double,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    Text,
    UniqueConstraint,
    event,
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
    retry = "retry"  # Phase 3: "Retry 1 — hint from <name>", detail {attempt, hint_excerpt}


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


class NotificationKind(StrEnum):
    """Phase 3 outbox kinds (spec/agent.md §11)."""

    needs_you = "needs_you"
    succeeded = "succeeded"
    failed = "failed"


class NotificationStatus(StrEnum):
    pending = "pending"
    sent = "sent"
    failed = "failed"
    skipped = "skipped"


class Origin(StrEnum):
    """Phase 4: who started a build."""

    web = "web"
    mcp = "mcp"   # started by Zer0 for a Slack user (the MCP surface)


class ExportStatus(StrEnum):
    pending = "pending"
    running = "running"
    done = "done"
    failed = "failed"


ACTIVE_EXPORT_STATUSES = frozenset({ExportStatus.pending, ExportStatus.running})


class BundleKind(StrEnum):
    """(0005) which stored bundle is a build's code (spec/data.md → builds.bundle_kind)."""
    repo = "repo"    # its own builds/<id>/repo.bundle
    base = "base"    # a revision with no commit of its own yet: its base.bundle
    none = "none"    # a terminal build without code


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
    # (0003) the person's last "Notify me in Slack" choice; pre-ticks the idea form
    notify_default: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False,
                                                 server_default=text("false"))


class WebSession(Base):
    __tablename__ = "web_sessions"
    # Phase 5 (0005): the hourly pruning deletes expired rows
    __table_args__ = (Index("ix_web_sessions_expires_at", "expires_at"),)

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
    __table_args__ = (
        Index("ix_builds_tenant_status_queued_at", "tenant", "status", "queued_at"),
        # Phase 4 (0004): one row per (lineage, revision); children of a revision
        UniqueConstraint("root_build_id", "revision", name="uq_builds_root_build_id_revision"),
        Index("ix_builds_parent_build_id", "parent_build_id"),
        # Phase 5 (0005): NULL = not known yet (pre-0005 rows), resolved lazily
        CheckConstraint("bundle_kind IN ('repo', 'base', 'none')", name="ck_builds_bundle_kind"),
        # Round 2 R2 (0006): slot accounting per Claude login pool
        Index("ix_builds_claude_pool_status", "claude_pool", "status"),
    )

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
    # ---- Phase 3 (0003_away_mode) ----
    # per-build needs-you timeout in minutes (one of ANSWER_TIMEOUT_CHOICES); None = the setting
    answer_timeout_min: Mapped[float | None] = mapped_column(Double, nullable=True)
    notify: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False,
                                         server_default=text("false"))
    notify_cursor: Mapped[int] = mapped_column(Integer, nullable=False, default=0,
                                               server_default=text("0"))
    retry_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0,
                                             server_default=text("0"))
    retry_pending: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False,
                                                server_default=text("false"))
    # one entry per retry: {hint, by, by_name, at, failure_kind, failure_reason}
    hints: Mapped[list[dict[str, Any]]] = mapped_column(
        JSONB, nullable=False, default=list, server_default=text("'[]'::jsonb")
    )
    attempt_started_at: Mapped[datetime | None] = mapped_column(TZ, nullable=True)
    # ---- Phase 4 (0004_living_projects) ----
    # the revision this one changes (None for an original build)
    parent_build_id: Mapped[str | None] = mapped_column(
        Text, ForeignKey("builds.id", name="fk_builds_parent_build_id_builds"), nullable=True
    )
    # first build of the lineage; = id for an original (set by ``_default_lineage`` on insert)
    root_build_id: Mapped[str] = mapped_column(Text, nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1,
                                          server_default=text("1"))
    change_request: Mapped[str | None] = mapped_column(Text, nullable=True)
    origin: Mapped[str] = mapped_column(Text, nullable=False, default=Origin.web.value,
                                        server_default=text("'web'"))
    # B3: SHA-256 of the one-time worker claim code issued at dispatch; cleared when claimed
    claim_hash: Mapped[str | None] = mapped_column(Text, nullable=True)
    claim_expires_at: Mapped[datetime | None] = mapped_column(TZ, nullable=True)
    # ---- Round 2 R2 (0006_multi_tenant) ----
    # The Claude login pool the build was dispatched on (`owner` | `tenant:<t>`); NULL until dispatched.
    claude_pool: Mapped[str | None] = mapped_column(Text, nullable=True)

    # ---- Phase 5 (0005_hardening) ----
    # H2/M7: which stored bundle is this build's code (BundleKind); None = not known yet
    bundle_kind: Mapped[str | None] = mapped_column(Text, nullable=True)
    # M1: while an intake round runs, now + 420 s; cleared when it ends (a past lease is free)
    intake_lease_until: Mapped[datetime | None] = mapped_column(TZ, nullable=True)
    # H3: the worker exited on a usage-limit pause (status stays paused); cleared by the next claim
    parked_at: Mapped[datetime | None] = mapped_column(TZ, nullable=True)


@event.listens_for(Build, "before_insert")
def _default_lineage(mapper, connection, target: Build) -> None:
    """An original build is its own lineage root: ``root_build_id = id`` unless the caller (an
    iterate revision) set it. The id default is applied here first so both are known."""
    if target.id is None:
        target.id = new_build_id()
    if target.root_build_id is None:
        target.root_build_id = target.id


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
    __table_args__ = (
        # (0004) a retried worker POST never appends twice
        Index("ux_events_build_id_idem", "build_id", "idem", unique=True,
              postgresql_where=text("idem IS NOT NULL")),
    )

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
    # (0004) worker-chosen idempotency key ``<execution>:<n>``
    idem: Mapped[str | None] = mapped_column(Text, nullable=True)


class ClaudeStatus(Base):
    __tablename__ = "claude_status"

    tenant: Mapped[str] = mapped_column(Text, primary_key=True)
    state: Mapped[str] = mapped_column(Text, nullable=False, default=ClaudeState.ok.value)
    resets_at: Mapped[datetime | None] = mapped_column(TZ, nullable=True)
    message: Mapped[str] = mapped_column(Text, nullable=False, default="")
    updated_at: Mapped[datetime] = mapped_column(TZ, nullable=False, default=utcnow)


class ClaudePoolStatus(Base):
    """Usage-limit state per Claude login pool (0006; spec/data.md → claude_pool_status). Replaces the
    tenant-keyed ``claude_status`` (kept, no longer written)."""

    __tablename__ = "claude_pool_status"
    __table_args__ = (
        CheckConstraint("state IN ('ok', 'near_limit', 'limited')", name="ck_claude_pool_status_state"),
    )

    pool: Mapped[str] = mapped_column(Text, primary_key=True)
    state: Mapped[str] = mapped_column(Text, nullable=False, default=ClaudeState.ok.value,
                                       server_default=text("'ok'"))
    resets_at: Mapped[datetime | None] = mapped_column(TZ, nullable=True)
    message: Mapped[str] = mapped_column(Text, nullable=False, default="", server_default=text("''"))
    updated_at: Mapped[datetime] = mapped_column(TZ, nullable=False, default=utcnow,
                                                 server_default=text("now()"))


class NotificationRow(Base):
    """The notifications outbox (0003; spec/data.md). Named ``…Row`` so it never shadows the
    ``code0.notify.base.Notification`` value object the notifiers send."""

    __tablename__ = "notifications"
    __table_args__ = (
        UniqueConstraint("build_id", "event_seq", name="uq_notifications_build_id_event_seq"),
        Index("ix_notifications_status_next_attempt_at", "status", "next_attempt_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    build_id: Mapped[str] = mapped_column(
        Text, ForeignKey("builds.id", ondelete="CASCADE"), nullable=False
    )
    event_seq: Mapped[int] = mapped_column(Integer, nullable=False)
    tenant: Mapped[str] = mapped_column(Text, nullable=False)
    recipient_sub: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, default=NotificationStatus.pending.value,
                                        server_default=text("'pending'"))
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0,
                                          server_default=text("0"))
    next_attempt_at: Mapped[datetime] = mapped_column(TZ, nullable=False, default=utcnow)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, default=utcnow)
    sent_at: Mapped[datetime | None] = mapped_column(TZ, nullable=True)


class TenantSettings(Base):
    """Per-tenant Claude login (0004; spec/data.md → tenant_settings). Never holds a plaintext token:
    ``claude_token_ciphertext`` is Fernet ciphertext (``db`` store) or null (``secretmanager``)."""

    __tablename__ = "tenant_settings"

    tenant: Mapped[str] = mapped_column(Text, primary_key=True)
    claude_token_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    claude_token_set: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False,
                                                   server_default=text("false"))
    claude_token_updated_at: Mapped[datetime | None] = mapped_column(TZ, nullable=True)
    claude_token_updated_by: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id"), nullable=True
    )
    check_ok: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    check_at: Mapped[datetime | None] = mapped_column(TZ, nullable=True)
    check_message: Mapped[str | None] = mapped_column(Text, nullable=True)


class Export(Base):
    """A GitHub export of one revision (0004; spec/data.md → exports)."""

    __tablename__ = "exports"
    __table_args__ = (
        Index("ix_exports_root_build_id_created_at", "root_build_id", "created_at"),
        # at most one pending/running export per lineage
        Index("ux_exports_root_build_id_active", "root_build_id", unique=True,
              postgresql_where=text("status IN ('pending', 'running')")),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    build_id: Mapped[str] = mapped_column(
        Text, ForeignKey("builds.id", ondelete="CASCADE"), nullable=False
    )
    root_build_id: Mapped[str] = mapped_column(Text, nullable=False)
    repo_full_name: Mapped[str | None] = mapped_column(Text, nullable=True)
    repo_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    pushed_sha: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(Text, nullable=False, default=ExportStatus.pending.value,
                                        server_default=text("'pending'"))
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(TZ, nullable=False, default=utcnow)
    finished_at: Mapped[datetime | None] = mapped_column(TZ, nullable=True)


ALL_TABLES = ("users", "web_sessions", "builds", "question_cards", "events", "claude_status",
              "notifications", "tenant_settings", "exports", "claude_pool_status")
