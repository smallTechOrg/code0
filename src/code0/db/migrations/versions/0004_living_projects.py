"""0004_living_projects — Phase 4 (slice 4A, spec/data.md): living projects.

- ``builds``: revisions (``parent_build_id``, ``root_build_id``, ``revision``, ``change_request``),
  ``origin`` (``web`` | ``mcp``) and the B3 worker claim (``claim_hash``, ``claim_expires_at``);
  unique ``(root_build_id, revision)``, index ``(parent_build_id)``. Existing rows are backfilled as
  originals: ``root_build_id = id``, ``revision = 1``, ``origin = 'web'``;
- ``events.idem`` — the worker's idempotency key, partial unique index ``(build_id, idem)`` where
  ``idem`` is not null;
- ``tenant_settings`` — per-tenant Claude login;
- ``exports`` — GitHub exports (at most one ``pending``/``running`` export per lineage: partial
  unique index on ``root_build_id``).

Revision ID: 0004_living_projects
Revises: 0003_away_mode
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0004_living_projects"
down_revision: Union[str, None] = "0003_away_mode"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_BUILD_COLUMNS = ("parent_build_id", "root_build_id", "revision", "change_request", "origin",
                  "claim_hash", "claim_expires_at")


def upgrade() -> None:
    op.add_column("builds", sa.Column("parent_build_id", sa.Text(), nullable=True))
    # Added nullable, backfilled, then made NOT NULL (an original is its own lineage root).
    op.add_column("builds", sa.Column("root_build_id", sa.Text(), nullable=True))
    op.add_column("builds", sa.Column("revision", sa.Integer(), nullable=False,
                                      server_default=sa.text("1")))
    op.add_column("builds", sa.Column("change_request", sa.Text(), nullable=True))
    op.add_column("builds", sa.Column("origin", sa.Text(), nullable=False,
                                      server_default=sa.text("'web'")))
    op.add_column("builds", sa.Column("claim_hash", sa.Text(), nullable=True))
    op.add_column("builds", sa.Column("claim_expires_at", sa.DateTime(timezone=True), nullable=True))
    op.execute("UPDATE builds SET root_build_id = id, revision = 1, origin = 'web' "
               "WHERE root_build_id IS NULL")
    op.alter_column("builds", "root_build_id", existing_type=sa.Text(), nullable=False)
    op.create_foreign_key("fk_builds_parent_build_id_builds", "builds", "builds",
                          ["parent_build_id"], ["id"])
    op.create_unique_constraint("uq_builds_root_build_id_revision", "builds",
                                ["root_build_id", "revision"])
    op.create_index("ix_builds_parent_build_id", "builds", ["parent_build_id"], unique=False)

    op.add_column("events", sa.Column("idem", sa.Text(), nullable=True))
    op.create_index("ux_events_build_id_idem", "events", ["build_id", "idem"], unique=True,
                    postgresql_where=sa.text("idem IS NOT NULL"))

    op.create_table(
        "tenant_settings",
        sa.Column("tenant", sa.Text(), nullable=False),
        sa.Column("claude_token_ciphertext", sa.LargeBinary(), nullable=True),
        sa.Column("claude_token_set", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("claude_token_updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("claude_token_updated_by", sa.UUID(), nullable=True),
        sa.Column("check_ok", sa.Boolean(), nullable=True),
        sa.Column("check_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("check_message", sa.Text(), nullable=True),
        sa.ForeignKeyConstraint(["claude_token_updated_by"], ["users.id"]),
        sa.PrimaryKeyConstraint("tenant"),
    )

    op.create_table(
        "exports",
        sa.Column("id", sa.UUID(), nullable=False),
        sa.Column("build_id", sa.Text(), nullable=False),
        sa.Column("root_build_id", sa.Text(), nullable=False),
        sa.Column("repo_full_name", sa.Text(), nullable=True),
        sa.Column("repo_url", sa.Text(), nullable=True),
        sa.Column("pushed_sha", sa.Text(), nullable=True),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'pending'")),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_by", sa.UUID(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["build_id"], ["builds.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"]),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_exports_root_build_id_created_at", "exports",
                    ["root_build_id", "created_at"], unique=False)
    op.create_index("ux_exports_root_build_id_active", "exports", ["root_build_id"], unique=True,
                    postgresql_where=sa.text("status IN ('pending', 'running')"))


def downgrade() -> None:
    op.drop_index("ux_exports_root_build_id_active", table_name="exports")
    op.drop_index("ix_exports_root_build_id_created_at", table_name="exports")
    op.drop_table("exports")
    op.drop_table("tenant_settings")
    op.drop_index("ux_events_build_id_idem", table_name="events")
    op.drop_column("events", "idem")
    op.drop_index("ix_builds_parent_build_id", table_name="builds")
    op.drop_constraint("uq_builds_root_build_id_revision", "builds", type_="unique")
    op.drop_constraint("fk_builds_parent_build_id_builds", "builds", type_="foreignkey")
    for column in reversed(_BUILD_COLUMNS):
        op.drop_column("builds", column)
