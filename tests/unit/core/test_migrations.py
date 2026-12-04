"""The migration chain is applied to head and matches the ORM models exactly (no drift).
Phase-3 specifics (0003_away_mode) are in test_migration_0003.py."""

from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import inspect

from code0.db.engine import get_engine
from code0.db.models import ALL_TABLES, Base


def test_0002_resume_attempts_is_in_the_applied_chain():
    from pathlib import Path

    from alembic.script import ScriptDirectory

    root = Path(__file__).resolve().parents[3] / "src" / "code0" / "db" / "migrations"
    revisions = [r.revision for r in ScriptDirectory(str(root)).walk_revisions()]  # head first
    assert "0002_resume_attempts" in revisions
    with get_engine().connect() as conn:
        assert MigrationContext.configure(conn).get_current_revision() == revisions[0]


def test_resume_attempts_defaults_to_zero_server_side():
    insp = inspect(get_engine())
    col = next(c for c in insp.get_columns("builds") if c["name"] == "resume_attempts")
    assert col["nullable"] is False and "0" in str(col["default"])


def test_all_phase1_tables_exist():
    names = set(inspect(get_engine()).get_table_names())
    assert set(ALL_TABLES) <= names


def test_build_id_columns_are_text_as_in_spec_data():
    from sqlalchemy import Text

    insp = inspect(get_engine())
    for table, column in (("builds", "id"), ("question_cards", "build_id"), ("events", "build_id")):
        col_type = next(c["type"] for c in insp.get_columns(table) if c["name"] == column)
        assert isinstance(col_type, Text), f"{table}.{column} is {col_type}, spec/data.md says text"


def test_new_build_id_format():
    import re

    from code0.db.models import new_build_id

    assert all(re.fullmatch(r"b_[a-z2-7]{10}", new_build_id()) for _ in range(50))


def test_models_match_migration():
    with get_engine().connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn, opts={"compare_type": True}),
                                Base.metadata)
    assert diff == []
