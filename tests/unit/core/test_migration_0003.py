"""0003_away_mode (slice 3A, spec/data.md): Phase-3 columns, the notifications outbox, defaults for
existing rows, and a working downgrade (round-trip on the test database)."""

from __future__ import annotations

import uuid

import pytest
from alembic.migration import MigrationContext
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError

from code0.db.engine import get_engine, reset_engine

BUILD_COLUMNS = {"answer_timeout_min", "notify", "notify_cursor", "retry_count", "retry_pending",
                 "hints", "attempt_started_at"}


def _columns(table: str) -> dict[str, dict]:
    return {c["name"]: c for c in inspect(get_engine()).get_columns(table)}


def test_0003_away_mode_is_in_the_applied_chain():
    """Head moved on to 0004_living_projects (Phase 4, 4A); 0003 stays directly beneath it."""
    from pathlib import Path

    from alembic.script import ScriptDirectory

    root = Path(__file__).resolve().parents[3] / "src" / "code0" / "db" / "migrations"
    script = ScriptDirectory(str(root))
    assert script.get_revision("0004_living_projects").down_revision == "0003_away_mode"
    with get_engine().connect() as conn:
        assert MigrationContext.configure(conn).get_current_revision() == script.get_current_head()


def test_build_and_user_columns_types_and_server_defaults():
    from sqlalchemy.dialects.postgresql import DOUBLE_PRECISION, JSONB

    cols = _columns("builds")
    assert BUILD_COLUMNS <= set(cols)
    assert isinstance(cols["answer_timeout_min"]["type"], DOUBLE_PRECISION)
    assert cols["answer_timeout_min"]["nullable"] and cols["attempt_started_at"]["nullable"]
    assert isinstance(cols["hints"]["type"], JSONB)
    for name, default in (("notify", "false"), ("notify_cursor", "0"), ("retry_count", "0"),
                          ("retry_pending", "false"), ("hints", "'[]'::jsonb")):
        assert cols[name]["nullable"] is False, name
        assert default in str(cols[name]["default"]), (name, cols[name]["default"])
    user = _columns("users")["notify_default"]
    assert user["nullable"] is False and "false" in str(user["default"])


def test_notifications_table_unique_key_and_index():
    insp = inspect(get_engine())
    cols = _columns("notifications")
    assert set(cols) == {"id", "build_id", "event_seq", "tenant", "recipient_sub", "kind", "status",
                         "attempts", "next_attempt_at", "last_error", "created_at", "sent_at"}
    assert "pending" in str(cols["status"]["default"]) and "0" in str(cols["attempts"]["default"])
    assert cols["last_error"]["nullable"] and cols["sent_at"]["nullable"]
    uniques = {tuple(u["column_names"]) for u in insp.get_unique_constraints("notifications")}
    assert ("build_id", "event_seq") in uniques
    indexes = {tuple(i["column_names"]) for i in insp.get_indexes("notifications")}
    assert ("status", "next_attempt_at") in indexes
    [fk] = insp.get_foreign_keys("notifications")
    assert fk["referred_table"] == "builds" and fk["options"].get("ondelete") == "CASCADE"


def test_one_notification_per_build_event(make_build):
    """The outbox's idempotency: a second row for the same (build_id, event_seq) is refused."""
    b = make_build()
    insert = text("INSERT INTO notifications (id, build_id, event_seq, tenant, recipient_sub, kind, "
                  "next_attempt_at, created_at) VALUES (:id, :b, 3, 'smalltech', 'dev:a@b', "
                  "'needs_you', now(), now())")
    with get_engine().begin() as conn:
        conn.execute(insert, {"id": uuid.uuid4(), "b": b.id})
        row = conn.execute(text("SELECT status, attempts FROM notifications")).one()
        assert tuple(row) == ("pending", 0)
    with pytest.raises(IntegrityError), get_engine().begin() as conn:
        conn.execute(insert, {"id": uuid.uuid4(), "b": b.id})


def test_orm_defaults_for_a_new_build(make_build, make_user):
    b = make_build()
    assert (b.answer_timeout_min, b.notify, b.notify_cursor, b.retry_count, b.retry_pending,
            b.hints, b.attempt_started_at) == (None, False, 0, 0, False, [], None)
    assert make_user(email="z@smalltech.in").notify_default is False


def _alembic(action: str, target: str) -> None:
    """Run alembic against the test database (the same config tests/conftest.py upgrades with)."""
    import os
    from pathlib import Path

    from alembic import command
    from alembic.config import Config

    root = Path(__file__).resolve().parents[3]
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "src" / "code0" / "db" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", os.environ["CODE0_TEST_DATABASE_URL"].replace("%", "%%"))
    getattr(command, action)(cfg, target)


def test_downgrade_round_trip_keeps_existing_rows_with_defaults(make_build):
    """0003 → 0002 drops exactly the Phase-3 schema; upgrading again gives existing rows the
    defaults (no data loss in the Phase-2 columns)."""
    b = make_build(idea="a build from before phase 3")
    reset_engine()  # no pooled connection may hold a lock while DDL runs
    try:
        _alembic("downgrade", "0002_resume_attempts")
        reset_engine()
        assert not BUILD_COLUMNS & set(_columns("builds"))
        assert "notify_default" not in _columns("users")
        assert "notifications" not in inspect(get_engine()).get_table_names()
        reset_engine()
    finally:
        _alembic("upgrade", "head")
        reset_engine()
    with get_engine().connect() as conn:
        row = conn.execute(text(
            "SELECT idea, answer_timeout_min, notify, notify_cursor, retry_count, retry_pending, "
            "hints, attempt_started_at FROM builds WHERE id = :id"), {"id": b.id}).one()
        assert tuple(row) == ("a build from before phase 3", None, False, 0, 0, False, [], None)
        assert conn.execute(text("SELECT bool_and(notify_default = false) FROM users")).scalar()
