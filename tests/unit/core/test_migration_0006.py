"""0006_multi_tenant (R2-A, spec/data.md): ``builds.claude_pool`` + index, ``claude_pool_status`` with its
state check, the two backfills, expand-only, a working downgrade. Runs the migration on the test DB
(downgrade to 0005, seed, upgrade) and restores head afterwards."""

from __future__ import annotations

import os
from datetime import timedelta
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError

from code0.db.engine import get_engine, reset_engine
from code0.db.models import utcnow

ROOT = Path(__file__).resolve().parents[3]


def _alembic(action: str, target: str) -> None:
    from alembic import command
    from alembic.config import Config

    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "src" / "code0" / "db" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", os.environ["CODE0_TEST_DATABASE_URL"].replace("%", "%%"))
    getattr(command, action)(cfg, target)


def _build(conn, build_id: str, user_id, status: str) -> None:
    conn.execute(text(
        "INSERT INTO builds (id, tenant, created_by, idea, scope, skip_intake, intake_round, status, "
        "cancel_requested, paused_seconds, demo_status, last_seq, created_at, updated_at, root_build_id, "
        "revision, origin) VALUES (:id, 'smalltech', :u, 'x', 'phase1', false, 0, :s, false, 0, 'none', 0, "
        "now(), now(), :id, 1, 'web')"), {"id": build_id, "u": user_id, "s": status})


def _seed_0005(user_id, limits: list[tuple[str, str, object, str]]) -> None:
    with get_engine().begin() as conn:
        _build(conn, "b_aaaaaaaaaa", user_id, "running")
        _build(conn, "b_bbbbbbbbbb", user_id, "queued")
        _build(conn, "b_cccccccccc", user_id, "paused")
        _build(conn, "b_dddddddddd", user_id, "succeeded")
        for tenant, state, resets_at, message in limits:
            conn.execute(text("INSERT INTO claude_status (tenant, state, resets_at, message, updated_at) "
                              "VALUES (:t, :s, :r, :m, now())"),
                         {"t": tenant, "s": state, "r": resets_at, "m": message})


@pytest.fixture
def at_0005(make_user):
    user = make_user(email="mig6@smalltech.in")
    reset_engine()
    _alembic("downgrade", "0005_hardening")
    reset_engine()
    try:
        yield user
    finally:
        reset_engine()
        _alembic("upgrade", "head")
        reset_engine()


def _pools() -> dict[str, str | None]:
    with get_engine().connect() as conn:
        return dict(conn.execute(text("SELECT id, claude_pool FROM builds ORDER BY id")).all())


def test_upgrade_backfills_slot_holders_and_a_live_limit(at_0005):
    soon = utcnow() + timedelta(hours=2)
    _seed_0005(at_0005.id, [("smalltech", "limited", soon, "Usage limit hit, resumes ~14:30"),
                            ("other", "ok", None, "")])
    _alembic("upgrade", "head")
    reset_engine()
    assert _pools() == {"b_aaaaaaaaaa": "owner", "b_bbbbbbbbbb": None, "b_cccccccccc": "owner",
                        "b_dddddddddd": None}
    with get_engine().connect() as conn:
        rows = conn.execute(text("SELECT pool, state, resets_at, message FROM claude_pool_status")).all()
        assert [tuple(r) for r in rows] == [("owner", "limited", soon, "Usage limit hit, resumes ~14:30")]
        assert conn.execute(text("SELECT count(*) FROM claude_status")).scalar() == 2   # not dropped
        assert MigrationContext.configure(conn).get_current_revision() == "0006_multi_tenant"


def test_an_expired_or_ok_limit_is_not_copied(at_0005):
    _seed_0005(at_0005.id, [("smalltech", "limited", utcnow() - timedelta(hours=1), "old"),
                            ("other", "near_limit", None, "no time"),
                            ("third", "ok", utcnow() + timedelta(hours=3), "")])
    _alembic("upgrade", "head")
    reset_engine()
    with get_engine().connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM claude_pool_status")).scalar() == 0
        assert conn.execute(text("SELECT count(*) FROM claude_status")).scalar() == 3


def test_the_latest_live_limit_wins_when_several_tenants_have_one(at_0005):
    now = utcnow()
    _seed_0005(at_0005.id, [("a", "limited", now + timedelta(hours=1), "sooner"),
                            ("b", "limited", now + timedelta(hours=4), "later")])
    _alembic("upgrade", "head")
    reset_engine()
    with get_engine().connect() as conn:
        assert [tuple(r) for r in conn.execute(text("SELECT pool, message FROM claude_pool_status"))] == [
            ("owner", "later")]


def test_downgrade_then_upgrade_again_succeeds(at_0005):
    """Downgrade then upgrade again succeeds (the table is gone and recreated)."""
    _seed_0005(at_0005.id, [])
    _alembic("upgrade", "head")
    _alembic("downgrade", "0005_hardening")
    _alembic("upgrade", "head")
    reset_engine()
    assert _pools()["b_aaaaaaaaaa"] == "owner"


def test_schema_at_head():
    insp = inspect(get_engine())
    cols = {c["name"]: c for c in insp.get_columns("builds")}
    assert cols["claude_pool"]["nullable"] is True and cols["claude_pool"]["default"] is None
    idx = {i["name"]: i for i in insp.get_indexes("builds")}
    assert idx["ix_builds_claude_pool_status"]["column_names"] == ["claude_pool", "status"]
    pcols = {c["name"]: c for c in insp.get_columns("claude_pool_status")}
    assert set(pcols) == {"pool", "state", "resets_at", "message", "updated_at"}
    assert [c["name"] for c in insp.get_columns("claude_pool_status") if not c["nullable"]] == [
        "pool", "state", "message", "updated_at"]
    assert insp.get_pk_constraint("claude_pool_status")["constrained_columns"] == ["pool"]
    [check] = insp.get_check_constraints("claude_pool_status")
    assert check["name"] == "ck_claude_pool_status_state"
    assert "claude_status" in insp.get_table_names()


def test_defaults_and_the_state_check():
    with get_engine().begin() as conn:
        conn.execute(text("INSERT INTO claude_pool_status (pool) VALUES ('tenant:acme')"))
        row = conn.execute(text("SELECT state, message, resets_at, updated_at IS NOT NULL "
                                "FROM claude_pool_status")).one()
    assert tuple(row) == ("ok", "", None, True)
    with pytest.raises(IntegrityError), get_engine().begin() as conn:
        conn.execute(text("INSERT INTO claude_pool_status (pool, state) VALUES ('owner', 'bogus')"))


def test_downgrade_removes_the_column_index_and_table(at_0005):
    insp = inspect(get_engine())
    assert "claude_pool" not in {c["name"] for c in insp.get_columns("builds")}
    assert "ix_builds_claude_pool_status" not in {i["name"] for i in insp.get_indexes("builds")}
    assert "claude_pool_status" not in insp.get_table_names()
    assert "claude_status" in insp.get_table_names()


def test_the_orm_model_matches_the_migration(make_build):
    from code0.db.engine import session_scope
    from code0.db.models import Build, ClaudePoolStatus

    b = make_build(claude_pool="tenant:acme")
    with session_scope() as s:
        s.add(ClaudePoolStatus(pool="owner", state="limited", message="m", resets_at=utcnow()))
    with session_scope() as s:
        assert s.get(Build, b.id).claude_pool == "tenant:acme"
        assert s.get(ClaudePoolStatus, "owner").state == "limited"
