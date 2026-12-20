"""0005_hardening — Phase 5 (slice 5A, spec/data.md): expand-only.

The first revision under the expand/contract convention (spec/architecture.md → Conventions →
"Migrations"): the Phase 4 image keeps working on this schema while ``migrate`` runs before the service
deploy, and a rollback can run it again.

- ``builds.bundle_kind`` text, nullable, no default, check ``IN ('repo','base','none')`` (H2/M7);
- ``builds.intake_lease_until`` timestamptz, nullable (M1);
- ``builds.parked_at`` timestamptz, nullable (H3);
- index ``ix_web_sessions_expires_at`` (hourly pruning, M4);
- function + trigger ``builds_root_default``: an insert that omits ``root_build_id`` (a Phase 3 image)
  gets ``root_build_id = id`` again (M9).
No data backfill: a NULL ``bundle_kind`` is resolved lazily.

Revision ID: 0005_hardening
Revises: 0004_living_projects
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0005_hardening"
down_revision: Union[str, None] = "0004_living_projects"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_BUILD_COLUMNS = ("bundle_kind", "intake_lease_until", "parked_at")
BUNDLE_KIND_CHECK = "bundle_kind IN ('repo', 'base', 'none')"

# plpgsql, Postgres 14-compatible (EXECUTE FUNCTION: PG 11+). NOT NULL is checked after BEFORE-row
# triggers, so the default lands before the column's constraint is enforced.
_CREATE_FUNCTION = """
CREATE OR REPLACE FUNCTION builds_root_default() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    NEW.root_build_id := COALESCE(NEW.root_build_id, NEW.id);
    RETURN NEW;
END
$$
"""
_CREATE_TRIGGER = ("CREATE TRIGGER builds_root_default BEFORE INSERT ON builds "
                   "FOR EACH ROW EXECUTE FUNCTION builds_root_default()")


def upgrade() -> None:
    op.add_column("builds", sa.Column("bundle_kind", sa.Text(), nullable=True))
    op.add_column("builds", sa.Column("intake_lease_until", sa.DateTime(timezone=True), nullable=True))
    op.add_column("builds", sa.Column("parked_at", sa.DateTime(timezone=True), nullable=True))
    op.create_check_constraint("ck_builds_bundle_kind", "builds", BUNDLE_KIND_CHECK)
    op.create_index("ix_web_sessions_expires_at", "web_sessions", ["expires_at"], unique=False)
    op.execute(_CREATE_FUNCTION)
    op.execute(_CREATE_TRIGGER)


def downgrade() -> None:
    op.execute("DROP TRIGGER IF EXISTS builds_root_default ON builds")
    op.execute("DROP FUNCTION IF EXISTS builds_root_default()")
    op.drop_index("ix_web_sessions_expires_at", table_name="web_sessions")
    op.drop_constraint("ck_builds_bundle_kind", "builds", type_="check")
    for column in reversed(_BUILD_COLUMNS):
        op.drop_column("builds", column)
