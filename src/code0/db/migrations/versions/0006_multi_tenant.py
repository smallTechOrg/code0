"""0006_multi_tenant — Round 2 R2 (slice R2-A, spec/data.md): expand-only.

The R1 image keeps working on this schema while ``migrate`` runs before the service deploy.

- ``builds.claude_pool`` text, nullable, no default (the Claude login pool the build was dispatched on);
  index ``ix_builds_claude_pool_status`` on ``(claude_pool, status)``;
- table ``claude_pool_status`` (one row per Claude login pool) with check ``ck_claude_pool_status_state``;
- backfill: slot holders (``running`` / ``waiting`` / ``paused``) ran on the owner login (before R2 only the
  owner tenant could build), and a live usage limit in ``claude_status`` carries over to the ``owner`` pool
  (an expired or ``ok`` row is not copied).
``claude_status`` is NOT dropped or renamed (a later contract migration does that).

Revision ID: 0006_multi_tenant
Revises: 0005_hardening
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0006_multi_tenant"
down_revision: Union[str, None] = "0005_hardening"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

STATE_CHECK = "state IN ('ok', 'near_limit', 'limited')"


def upgrade() -> None:
    op.add_column("builds", sa.Column("claude_pool", sa.Text(), nullable=True))
    op.create_index("ix_builds_claude_pool_status", "builds", ["claude_pool", "status"], unique=False)
    op.create_table(
        "claude_pool_status",
        sa.Column("pool", sa.Text(), primary_key=True),
        sa.Column("state", sa.Text(), nullable=False, server_default=sa.text("'ok'")),
        sa.Column("resets_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("message", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.CheckConstraint(STATE_CHECK, name="ck_claude_pool_status_state"),
    )
    op.execute("UPDATE builds SET claude_pool = 'owner' "
               "WHERE status IN ('running', 'waiting', 'paused') AND claude_pool IS NULL")
    op.execute("INSERT INTO claude_pool_status (pool, state, resets_at, message, updated_at) "
               "SELECT 'owner', state, resets_at, message, updated_at FROM claude_status "
               "WHERE state <> 'ok' AND resets_at > now() ORDER BY resets_at DESC LIMIT 1 "
               "ON CONFLICT (pool) DO NOTHING")


def downgrade() -> None:
    op.drop_index("ix_builds_claude_pool_status", table_name="builds")
    op.drop_column("builds", "claude_pool")
    op.drop_table("claude_pool_status")
