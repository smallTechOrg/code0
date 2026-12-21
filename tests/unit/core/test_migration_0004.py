"""0004_living_projects (slice 4A, spec/data.md): revision/lineage/origin/claim columns on builds,
``events.idem`` with its partial unique index, ``tenant_settings``, ``exports``; the backfill of
existing builds; a working downgrade (round-trip on the test database)."""

from __future__ import annotations

import os
import uuid
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError

from code0.db.engine import get_engine, reset_engine

BUILD_COLUMNS = {"parent_build_id", "root_build_id", "revision", "change_request", "origin",
                 "claim_hash", "claim_expires_at"}


def _columns(table: str) -> dict[str, dict]:
    return {c["name"]: c for c in inspect(get_engine()).get_columns(table)}


def _alembic(action: str, target: str) -> None:
    from alembic import command
    from alembic.config import Config

    root = Path(__file__).resolve().parents[3]
    cfg = Config(str(root / "alembic.ini"))
    cfg.set_main_option("script_location", str(root / "src" / "code0" / "db" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", os.environ["CODE0_TEST_DATABASE_URL"].replace("%", "%%"))
    getattr(command, action)(cfg, target)


def _event(conn, build_id: str, seq: int, idem: str | None) -> None:
    conn.execute(text("INSERT INTO events (build_id, seq, kind, title, detail, created_at, idem) "
                      "VALUES (:b, :s, 'note', 't', '{}'::jsonb, now(), :i)"),
                 {"b": build_id, "s": seq, "i": idem})


# ---- schema ------------------------------------------------------------------------------------


def test_0004_is_directly_beneath_head():
    """Head moved on to 0005_hardening (Phase 5, 5A); 0004 stays directly beneath it."""
    from alembic.script import ScriptDirectory

    root = Path(__file__).resolve().parents[3] / "src" / "code0" / "db" / "migrations"
    script = ScriptDirectory(str(root))
    assert script.get_revision("0005_hardening").down_revision == "0004_living_projects"
    with get_engine().connect() as conn:
        assert MigrationContext.configure(conn).get_current_revision() == script.get_current_head()


def test_build_columns_types_nullability_and_defaults():
    from sqlalchemy import DateTime, Integer, Text

    cols = _columns("builds")
    assert BUILD_COLUMNS <= set(cols)
    for name in ("parent_build_id", "change_request", "claim_hash", "claim_expires_at"):
        assert cols[name]["nullable"] is True, name
    for name in ("root_build_id", "revision", "origin"):
        assert cols[name]["nullable"] is False, name
    assert isinstance(cols["root_build_id"]["type"], Text)
    assert isinstance(cols["revision"]["type"], Integer) and "1" in str(cols["revision"]["default"])
    assert "web" in str(cols["origin"]["default"])
    assert isinstance(cols["claim_expires_at"]["type"], DateTime)
    assert cols["claim_expires_at"]["type"].timezone is True


def test_build_lineage_constraints():
    insp = inspect(get_engine())
    uniques = {tuple(u["column_names"]) for u in insp.get_unique_constraints("builds")}
    assert ("root_build_id", "revision") in uniques
    indexes = {tuple(i["column_names"]) for i in insp.get_indexes("builds")}
    assert ("parent_build_id",) in indexes
    fks = [fk for fk in insp.get_foreign_keys("builds") if fk["constrained_columns"] == ["parent_build_id"]]
    assert len(fks) == 1 and fks[0]["referred_table"] == "builds"


def test_events_idem_partial_unique_index():
    insp = inspect(get_engine())
    assert _columns("events")["idem"]["nullable"] is True
    [idx] = [i for i in insp.get_indexes("events") if i["name"] == "ux_events_build_id_idem"]
    assert idx["unique"] is True and idx["column_names"] == ["build_id", "idem"]
    where = idx.get("dialect_options", {}).get("postgresql_where", "")
    assert "idem IS NOT NULL" in str(where)


def test_tenant_settings_and_exports_tables():
    insp = inspect(get_engine())
    ts = _columns("tenant_settings")
    assert set(ts) == {"tenant", "claude_token_ciphertext", "claude_token_set",
                       "claude_token_updated_at", "claude_token_updated_by", "check_ok", "check_at",
                       "check_message"}
    from sqlalchemy import LargeBinary

    assert isinstance(ts["claude_token_ciphertext"]["type"], LargeBinary)
    assert ts["claude_token_set"]["nullable"] is False and "false" in str(ts["claude_token_set"]["default"])
    assert insp.get_pk_constraint("tenant_settings")["constrained_columns"] == ["tenant"]

    ex = _columns("exports")
    assert set(ex) == {"id", "build_id", "root_build_id", "repo_full_name", "repo_url", "pushed_sha",
                       "status", "error", "created_by", "created_at", "finished_at"}
    assert "pending" in str(ex["status"]["default"])
    [active] = [i for i in insp.get_indexes("exports") if i["name"] == "ux_exports_root_build_id_active"]
    assert active["unique"] is True and active["column_names"] == ["root_build_id"]
    fk = next(f for f in insp.get_foreign_keys("exports") if f["constrained_columns"] == ["build_id"])
    assert fk["referred_table"] == "builds" and fk["options"].get("ondelete") == "CASCADE"


# ---- behaviour ---------------------------------------------------------------------------------


def test_repeated_idem_is_refused_but_nulls_are_not(make_build):
    b = make_build()
    with get_engine().begin() as conn:
        _event(conn, b.id, 1, "local:1:1")
        _event(conn, b.id, 2, None)
        _event(conn, b.id, 3, None)          # many null idem rows are fine (server-written events)
    with pytest.raises(IntegrityError), get_engine().begin() as conn:
        _event(conn, b.id, 4, "local:1:1")   # the same worker key twice → refused
    other = make_build()
    with get_engine().begin() as conn:
        _event(conn, other.id, 1, "local:1:1")  # the key is per build


def test_one_row_per_lineage_revision(make_build):
    root = make_build(status="succeeded")
    make_build(status="queued", parent_build_id=root.id, root_build_id=root.id, revision=2)
    with pytest.raises(IntegrityError):
        make_build(status="queued", parent_build_id=root.id, root_build_id=root.id, revision=2)


def test_one_active_export_per_lineage(make_build, make_user):
    b = make_build(status="succeeded")
    user = make_user(email="exp@smalltech.in")
    insert = text("INSERT INTO exports (id, build_id, root_build_id, status, created_by, created_at) "
                  "VALUES (:id, :b, :r, :s, :u, now())")
    with get_engine().begin() as conn:
        conn.execute(insert, {"id": uuid.uuid4(), "b": b.id, "r": b.id, "s": "done", "u": user.id})
        conn.execute(insert, {"id": uuid.uuid4(), "b": b.id, "r": b.id, "s": "failed", "u": user.id})
        conn.execute(insert, {"id": uuid.uuid4(), "b": b.id, "r": b.id, "s": "pending", "u": user.id})
    with pytest.raises(IntegrityError), get_engine().begin() as conn:
        conn.execute(insert, {"id": uuid.uuid4(), "b": b.id, "r": b.id, "s": "running", "u": user.id})


def test_orm_defaults_for_a_new_build(make_build):
    b = make_build()
    assert (b.root_build_id, b.revision, b.parent_build_id, b.change_request, b.origin,
            b.claim_hash, b.claim_expires_at) == (b.id, 1, None, None, "web", None, None)


def test_orm_keeps_an_explicit_lineage(make_build):
    root = make_build(status="succeeded")
    child = make_build(status="queued", parent_build_id=root.id, root_build_id=root.id, revision=2,
                       change_request="add a footer", origin="mcp")
    assert (child.root_build_id, child.revision, child.parent_build_id, child.origin) == (
        root.id, 2, root.id, "mcp")
    assert child.id != root.id


# ---- backfill + downgrade round trip -------------------------------------------------------------


def test_backfill_and_downgrade_round_trip(make_user):
    """0004 → 0003 drops exactly the Phase-4 schema; rows written under 0003 get root_build_id = id,
    revision = 1, origin = 'web' on the way back up; head again matches the models."""
    user = make_user(email="old@smalltech.in")
    reset_engine()  # no pooled connection may hold a lock while DDL runs
    try:
        _alembic("downgrade", "0003_away_mode")
        reset_engine()
        assert not BUILD_COLUMNS & set(_columns("builds"))
        assert "idem" not in _columns("events")
        names = set(inspect(get_engine()).get_table_names())
        assert not {"tenant_settings", "exports"} & names
        with get_engine().begin() as conn:
            for bid, status in (("b_aaaaaaaaaa", "succeeded"), ("b_bbbbbbbbbb", "failed")):
                conn.execute(text(
                    "INSERT INTO builds (id, tenant, created_by, idea, scope, skip_intake, "
                    "intake_round, status, cancel_requested, paused_seconds, demo_status, last_seq, "
                    "created_at, updated_at) VALUES (:id, 'smalltech', :u, 'a build from phase 3', "
                    "'phase1', false, 0, :s, false, 0, 'none', 0, now(), now())"),
                    {"id": bid, "u": user.id, "s": status})
        reset_engine()
    finally:
        _alembic("upgrade", "head")
        reset_engine()
    with get_engine().connect() as conn:
        rows = conn.execute(text(
            "SELECT id, root_build_id, revision, origin, parent_build_id, change_request, claim_hash "
            "FROM builds ORDER BY id")).all()
    assert [tuple(r) for r in rows] == [
        ("b_aaaaaaaaaa", "b_aaaaaaaaaa", 1, "web", None, None, None),
        ("b_bbbbbbbbbb", "b_bbbbbbbbbb", 1, "web", None, None, None),
    ]
    with get_engine().connect() as conn:
        assert MigrationContext.configure(conn).get_current_revision() == "0007_repo_changes"
