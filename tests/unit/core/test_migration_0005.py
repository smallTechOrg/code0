"""0005_hardening (slice 5A, spec/data.md): three nullable, default-free build columns, the
``bundle_kind`` check, the ``web_sessions.expires_at`` index, and the ``builds_root_default`` trigger
that lets a Phase-3-shaped insert (no ``root_build_id``) work again (M9); a working downgrade."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from sqlalchemy import DateTime, Text, inspect, text
from sqlalchemy.exc import IntegrityError

from code0.db.engine import get_engine, reset_engine

NEW_COLUMNS = ("bundle_kind", "intake_lease_until", "parked_at")
ROOT = Path(__file__).resolve().parents[3]


def _columns(table: str) -> dict[str, dict]:
    return {c["name"]: c for c in inspect(get_engine()).get_columns(table)}


def _alembic(action: str, target: str) -> None:
    from alembic import command
    from alembic.config import Config

    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "src" / "code0" / "db" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", os.environ["CODE0_TEST_DATABASE_URL"].replace("%", "%%"))
    getattr(command, action)(cfg, target)


def _phase3_insert(conn, build_id: str, user_id, status: str = "succeeded") -> None:
    """The INSERT a Phase 3 image issues: it knows nothing about root_build_id/revision/origin."""
    conn.execute(text(
        "INSERT INTO builds (id, tenant, created_by, idea, scope, skip_intake, intake_round, status, "
        "cancel_requested, paused_seconds, demo_status, last_seq, created_at, updated_at) "
        "VALUES (:id, 'smalltech', :u, 'an idea from an old image', 'phase1', false, 0, :s, false, 0, "
        "'none', 0, now(), now())"), {"id": build_id, "u": user_id, "s": status})


def _trigger_names(conn) -> set[str]:
    return set(conn.execute(text(
        "SELECT tgname FROM pg_trigger WHERE tgrelid = 'builds'::regclass AND NOT tgisinternal"
    )).scalars())


def _function_exists(conn) -> bool:
    return conn.execute(text(
        "SELECT count(*) FROM pg_proc WHERE proname = 'builds_root_default'")).scalar() == 1


# ---- schema ------------------------------------------------------------------------------------


def test_0005_hardening_is_directly_on_0004():
    """Head moved on to 0007_repo_changes (Round 2 R3-B); 0005 stays directly on 0004 and beneath it."""
    from alembic.script import ScriptDirectory

    script = ScriptDirectory(str(ROOT / "src" / "code0" / "db" / "migrations"))
    assert script.get_revision("0005_hardening").down_revision == "0004_living_projects"
    assert script.get_revision("0006_multi_tenant").down_revision == "0005_hardening"
    assert script.get_revision("0007_repo_changes").down_revision == "0006_multi_tenant"
    with get_engine().connect() as conn:
        assert MigrationContext.configure(conn).get_current_revision() == script.get_current_head()


def test_new_columns_are_nullable_without_a_default():
    cols = _columns("builds")
    for name in NEW_COLUMNS:
        assert cols[name]["nullable"] is True, name
        assert cols[name]["default"] is None, name
    assert isinstance(cols["bundle_kind"]["type"], Text)
    for name in ("intake_lease_until", "parked_at"):
        assert isinstance(cols[name]["type"], DateTime) and cols[name]["type"].timezone is True, name


def test_bundle_kind_check_constraint_exists():
    checks = {c["name"]: c["sqltext"] for c in inspect(get_engine()).get_check_constraints("builds")}
    assert "ck_builds_bundle_kind" in checks
    for kind in ("repo", "base", "none"):
        assert kind in checks["ck_builds_bundle_kind"]


def test_web_sessions_expires_at_index():
    [idx] = [i for i in inspect(get_engine()).get_indexes("web_sessions")
             if i["name"] == "ix_web_sessions_expires_at"]
    assert idx["column_names"] == ["expires_at"] and not idx["unique"]


def test_trigger_and_function_are_installed():
    with get_engine().connect() as conn:
        assert "builds_root_default" in _trigger_names(conn)
        assert _function_exists(conn)


# ---- behaviour ---------------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["repo", "base", "none", None])
def test_bundle_kind_accepts_the_three_values_and_null(make_build, kind):
    b = make_build()
    with get_engine().begin() as conn:
        conn.execute(text("UPDATE builds SET bundle_kind = :k WHERE id = :id"), {"k": kind, "id": b.id})
        assert conn.execute(text("SELECT bundle_kind FROM builds WHERE id = :id"),
                            {"id": b.id}).scalar() == kind


@pytest.mark.parametrize("bad", ["x", "", "REPO", "repo.bundle"])
def test_bundle_kind_check_refuses_anything_else(make_build, bad):
    b = make_build()
    with pytest.raises(IntegrityError, match="ck_builds_bundle_kind"), get_engine().begin() as conn:
        conn.execute(text("UPDATE builds SET bundle_kind = :k WHERE id = :id"), {"k": bad, "id": b.id})


def test_orm_build_has_the_new_fields_unset(make_build):
    b = make_build()
    assert (b.bundle_kind, b.intake_lease_until, b.parked_at) == (None, None, None)


def test_orm_refuses_an_unknown_bundle_kind(make_build):
    from code0.db.engine import session_scope
    from code0.db.models import Build, BundleKind

    assert {k.value for k in BundleKind} == {"repo", "base", "none"}
    b = make_build()
    with pytest.raises(IntegrityError), session_scope() as db:
        db.get(Build, b.id).bundle_kind = "x"


def test_phase3_shaped_insert_gets_root_build_id_equal_to_id(make_user):
    user = make_user(email="old-image@smalltech.in")
    with get_engine().begin() as conn:
        _phase3_insert(conn, "b_cccccccccc", user.id)
        row = conn.execute(text("SELECT root_build_id, revision, origin, bundle_kind, parked_at, "
                                "intake_lease_until FROM builds WHERE id = 'b_cccccccccc'")).one()
    assert tuple(row) == ("b_cccccccccc", 1, "web", None, None, None)


def test_phase4_shaped_insert_keeps_its_root_build_id(make_build):
    root = make_build(status="succeeded")
    child = make_build(status="queued", parent_build_id=root.id, root_build_id=root.id, revision=2)
    assert child.root_build_id == root.id != child.id
    with get_engine().begin() as conn:
        conn.execute(text(
            "INSERT INTO builds (id, tenant, created_by, idea, scope, skip_intake, intake_round, status, "
            "cancel_requested, paused_seconds, demo_status, last_seq, created_at, updated_at, "
            "parent_build_id, root_build_id, revision) "
            "SELECT 'b_dddddddddd', tenant, created_by, 'v3', scope, false, 0, 'queued', false, 0, "
            "'none', 0, now(), now(), :p, :r, 3 FROM builds WHERE id = :p"),
            {"p": child.id, "r": root.id})
        got = conn.execute(text("SELECT root_build_id FROM builds WHERE id = 'b_dddddddddd'")).scalar()
    assert got == root.id
    assert make_build().root_build_id is not None   # the ORM path still sets it itself


# ---- downgrade round trip ----------------------------------------------------------------------


def test_downgrade_drops_everything_and_upgrade_restores_it(make_user):
    """0005 → 0004 removes exactly the Phase-5 schema (a Phase 3 insert fails again without the
    trigger); rows written under 0004 come back up with the new columns NULL."""
    user = make_user(email="round-trip@smalltech.in")
    reset_engine()  # no pooled connection may hold a lock while DDL runs
    try:
        _alembic("downgrade", "0004_living_projects")
        reset_engine()
        assert not set(NEW_COLUMNS) & set(_columns("builds"))
        insp = inspect(get_engine())
        assert "ck_builds_bundle_kind" not in {c["name"] for c in insp.get_check_constraints("builds")}
        assert "ix_web_sessions_expires_at" not in {i["name"] for i in insp.get_indexes("web_sessions")}
        with get_engine().connect() as conn:
            assert "builds_root_default" not in _trigger_names(conn)
            assert not _function_exists(conn)
        with pytest.raises(IntegrityError), get_engine().begin() as conn:
            _phase3_insert(conn, "b_eeeeeeeeee", user.id)   # 0004 alone: root_build_id NOT NULL
        with get_engine().begin() as conn:
            conn.execute(text(
                "INSERT INTO builds (id, tenant, created_by, idea, scope, skip_intake, intake_round, "
                "status, cancel_requested, paused_seconds, demo_status, last_seq, created_at, "
                "updated_at, root_build_id) VALUES ('b_ffffffffff', 'smalltech', :u, 'x', 'phase1', "
                "false, 0, 'failed', false, 0, 'none', 0, now(), now(), 'b_ffffffffff')"),
                {"u": user.id})
        reset_engine()
    finally:
        _alembic("upgrade", "head")
        reset_engine()
    with get_engine().connect() as conn:
        row = conn.execute(text("SELECT root_build_id, bundle_kind, intake_lease_until, parked_at "
                                "FROM builds WHERE id = 'b_ffffffffff'")).one()
        assert tuple(row) == ("b_ffffffffff", None, None, None)
        assert MigrationContext.configure(conn).get_current_revision() == "0007_repo_changes"
        assert "builds_root_default" in _trigger_names(conn)
