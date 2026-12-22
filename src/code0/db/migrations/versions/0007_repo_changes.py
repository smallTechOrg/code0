"""0007_repo_changes — Round 2 R3 (slice R3-B, spec/data.md): expand-only.

The R2 image keeps working on this schema while ``migrate`` runs before the service deploy.

- ``builds.kind`` text, not null, server default ``'mvp'`` (every existing row reads ``mvp``); check
  constraint ``ck_builds_kind`` (``kind IN ('mvp','repo_change')``);
- table ``repo_changes`` (one row per repo-change build) with ``ck_repo_changes_next_session``, its FKs and
  indexes (``ix_repo_changes_tenant``, partial ``ix_repo_changes_watch`` / ``ix_repo_changes_publish``);
- table ``zer0_delegations`` (one Zer0 delegation per person) with ``ix_zer0_delegations_expires_at``.
The two new build statuses (``awaiting_approval``, ``publishing``) need no DDL (``builds.status`` is plain
text). No backfill, no rename, no drop.

``downgrade()`` first deletes repo-change builds (their events, cards, notifications and exports go with
them), so the R2 image never meets an unknown status, then drops the tables and the column.

Revision ID: 0007_repo_changes
Revises: 0006_multi_tenant
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0007_repo_changes"
down_revision: Union[str, None] = "0006_multi_tenant"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("builds", sa.Column("kind", sa.Text(), nullable=False, server_default=sa.text("'mvp'")))
    op.create_check_constraint("ck_builds_kind", "builds", "kind IN ('mvp', 'repo_change')")

    op.create_table(
        "repo_changes",
        sa.Column("build_id", sa.Text(), sa.ForeignKey("builds.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("tenant", sa.Text(), nullable=False),
        sa.Column("repo_full_name", sa.Text(), nullable=False),
        sa.Column("repo_id", sa.BigInteger(), nullable=False),
        sa.Column("repo_url", sa.Text(), nullable=False),
        sa.Column("base_branch", sa.Text(), nullable=False),
        sa.Column("base_sha", sa.Text(), nullable=False),
        sa.Column("branch", sa.Text(), nullable=False),
        sa.Column("request", sa.Text(), nullable=False),
        sa.Column("next_session", sa.Text(), nullable=False, server_default=sa.text("'plan'")),
        sa.Column("plan", postgresql.JSONB(), nullable=True),
        sa.Column("plan_version", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("plan_mock_key", sa.Text(), nullable=True),
        sa.Column("plan_note", sa.Text(), nullable=True),
        sa.Column("detected_test", postgresql.JSONB(), nullable=True),
        sa.Column("feedback", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("approved_by", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("approved_plan_version", sa.Integer(), nullable=True),
        sa.Column("acting_user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("result", postgresql.JSONB(), nullable=True),
        sa.Column("pushed_sha", sa.Text(), nullable=True),
        sa.Column("pr_number", sa.Integer(), nullable=True),
        sa.Column("pr_url", sa.Text(), nullable=True),
        sa.Column("pr_draft", sa.Boolean(), nullable=True),
        sa.Column("ci", postgresql.JSONB(), nullable=True),
        sa.Column("preview_url", sa.Text(), nullable=True),
        sa.Column("watch_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("next_watch_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("watch_note", sa.Text(), nullable=True),
        sa.Column("publish_attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("next_publish_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("publish_error", sa.Text(), nullable=True),
        sa.Column("shots_key", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        sa.CheckConstraint("next_session IN ('plan', 'change')", name="ck_repo_changes_next_session"),
    )
    op.create_index("ix_repo_changes_tenant", "repo_changes", ["tenant"], unique=False)
    op.create_index("ix_repo_changes_watch", "repo_changes", ["next_watch_at"], unique=False,
                    postgresql_where=sa.text("watch_until IS NOT NULL"))
    op.create_index("ix_repo_changes_publish", "repo_changes", ["next_publish_at"], unique=False,
                    postgresql_where=sa.text("next_publish_at IS NOT NULL"))

    op.create_table(
        "zer0_delegations",
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"),
                  primary_key=True),
        sa.Column("tenant", sa.Text(), nullable=False),
        sa.Column("ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
    )
    op.create_index("ix_zer0_delegations_expires_at", "zer0_delegations", ["expires_at"], unique=False)


def downgrade() -> None:
    # repo-change builds cannot exist on the R2 schema: delete them (and what hangs off them) first
    ids = "SELECT id FROM builds WHERE kind = 'repo_change'"
    for table in ("notifications", "question_cards", "events", "exports"):
        op.execute(f"DELETE FROM {table} WHERE build_id IN ({ids})")
    op.execute("DELETE FROM repo_changes WHERE build_id IN (" + ids + ")")
    op.execute("DELETE FROM builds WHERE kind = 'repo_change'")
    op.drop_index("ix_zer0_delegations_expires_at", table_name="zer0_delegations")
    op.drop_table("zer0_delegations")
    op.drop_index("ix_repo_changes_publish", table_name="repo_changes")
    op.drop_index("ix_repo_changes_watch", table_name="repo_changes")
    op.drop_index("ix_repo_changes_tenant", table_name="repo_changes")
    op.drop_table("repo_changes")
    op.drop_constraint("ck_builds_kind", "builds", type_="check")
    op.drop_column("builds", "kind")
