"""0008_code_asks — Round 2 R4 (slice R4-D, spec/data.md): expand-only.

The R3 image keeps working on this schema while ``migrate`` runs before the service deploy.

- table ``code_asks`` (one code question asked through Zer0) with ``ck_code_asks_status``, its FK to ``users``
  (``ON DELETE CASCADE``) and indexes ``ix_code_asks_tenant_created``, ``ix_code_asks_status_created`` and
  ``ix_code_asks_reuse``.
No change to any existing table or value (a question is not a build). No backfill, no rename, no drop.

``downgrade()`` drops the table with its indexes (the snapshots under ``asks/`` stay in storage until the hourly
prune of an R4 image or a person removes them — acceptable for a scratch downgrade).

Revision ID: 0008_code_asks
Revises: 0007_repo_changes
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0008_code_asks"
down_revision: Union[str, None] = "0007_repo_changes"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "code_asks",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("tenant", sa.Text(), nullable=False),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("repo_full_name", sa.Text(), nullable=False),
        sa.Column("repo_id", sa.BigInteger(), nullable=False),
        sa.Column("repo_url", sa.Text(), nullable=False),
        sa.Column("base_branch", sa.Text(), nullable=False),
        sa.Column("base_sha", sa.Text(), nullable=False),
        sa.Column("question", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("claude_pool", sa.Text(), nullable=False),
        sa.Column("claim_hash", sa.Text(), nullable=True),
        sa.Column("claim_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("token_hash", sa.Text(), nullable=True),
        sa.Column("runner_ref", sa.Text(), nullable=True),
        sa.Column("answer", sa.Text(), nullable=True),
        sa.Column("files", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("failure_kind", sa.Text(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("status IN ('queued', 'running', 'answered', 'failed')", name="ck_code_asks_status"),
    )
    op.create_index("ix_code_asks_tenant_created", "code_asks", ["tenant", "created_at"], unique=False)
    op.create_index("ix_code_asks_status_created", "code_asks", ["status", "created_at"], unique=False)
    op.create_index("ix_code_asks_reuse", "code_asks", ["tenant", "repo_id", "base_sha"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_code_asks_reuse", table_name="code_asks")
    op.drop_index("ix_code_asks_status_created", table_name="code_asks")
    op.drop_index("ix_code_asks_tenant_created", table_name="code_asks")
    op.drop_table("code_asks")
