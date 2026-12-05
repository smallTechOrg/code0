"""0002_resume_attempts — builds.resume_attempts (Phase 2 slice 2C, spec/data.md).

How many times the dispatcher re-queued the build to resume from its checkpoint after an
interruption (max ``queue.MAX_RESUMES``).

Revision ID: 0002_resume_attempts
Revises: 0001_initial
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0002_resume_attempts"
down_revision: Union[str, None] = "0001_initial"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("builds", sa.Column("resume_attempts", sa.Integer(), nullable=False,
                                      server_default=sa.text("0")))


def downgrade() -> None:
    op.drop_column("builds", "resume_attempts")
