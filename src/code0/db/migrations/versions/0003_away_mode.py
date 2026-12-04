"""0003_away_mode — Phase 3 (slice 3A, spec/data.md): away mode + recovery.

- ``users.notify_default`` — the person's last "Notify me in Slack" choice;
- ``builds``: ``answer_timeout_min`` (per-build needs-you timeout), ``notify``, ``notify_cursor``,
  ``retry_count``, ``retry_pending``, ``hints``, ``attempt_started_at``;
- ``notifications`` — the outbox (unique ``(build_id, event_seq)``, index ``(status, next_attempt_at)``).

Every new non-null column has a server default so existing rows upgrade in place.

Revision ID: 0003_away_mode
Revises: 0002_resume_attempts
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0003_away_mode"
down_revision: Union[str, None] = "0002_resume_attempts"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_BUILD_COLUMNS = ("answer_timeout_min", "notify", "notify_cursor", "retry_count", "retry_pending",
                  "hints", "attempt_started_at")


def upgrade() -> None:
    op.add_column("users", sa.Column("notify_default", sa.Boolean(), nullable=False,
                                     server_default=sa.text("false")))

    op.add_column("builds", sa.Column("answer_timeout_min", sa.Double(), nullable=True))
    op.add_column("builds", sa.Column("notify", sa.Boolean(), nullable=False,
                                      server_default=sa.text("false")))
    op.add_column("builds", sa.Column("notify_cursor", sa.Integer(), nullable=False,
                                      server_default=sa.text("0")))
    op.add_column("builds", sa.Column("retry_count", sa.Integer(), nullable=False,
                                      server_default=sa.text("0")))
    op.add_column("builds", sa.Column("retry_pending", sa.Boolean(), nullable=False,
                                      server_default=sa.text("false")))
    op.add_column("builds", sa.Column("hints", postgresql.JSONB(astext_type=sa.Text()),
                                      nullable=False, server_default=sa.text("'[]'::jsonb")))
    op.add_column("builds", sa.Column("attempt_started_at", sa.DateTime(timezone=True),
                                      nullable=True))

    op.create_table(
        "notifications",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("build_id", sa.Text(), nullable=False),
        sa.Column("event_seq", sa.Integer(), nullable=False),
        sa.Column("tenant", sa.Text(), nullable=False),
        sa.Column("recipient_sub", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'pending'")),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["build_id"], ["builds.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("build_id", "event_seq", name="uq_notifications_build_id_event_seq"),
    )
    op.create_index("ix_notifications_status_next_attempt_at", "notifications",
                    ["status", "next_attempt_at"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_notifications_status_next_attempt_at", table_name="notifications")
    op.drop_table("notifications")
    for column in reversed(_BUILD_COLUMNS):
        op.drop_column("builds", column)
    op.drop_column("users", "notify_default")
