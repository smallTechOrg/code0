"""0007_repo_changes (R3-B, spec/data.md): ``builds.kind`` + ``ck_builds_kind``, ``repo_changes`` and
``zer0_delegations`` with their FKs and indexes, expand-only, a downgrade that deletes repo-change builds
first. Runs on the test DB (downgrade to 0006, seed, upgrade) and restores head afterwards."""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from alembic.migration import MigrationContext
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError

from code0.db.engine import get_engine, reset_engine

ROOT = Path(__file__).resolve().parents[3]
VERSIONS = ROOT / "src" / "code0" / "db" / "migrations" / "versions"


def _alembic(action: str, target: str) -> None:
    from alembic import command
    from alembic.config import Config

    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "src" / "code0" / "db" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", os.environ["CODE0_TEST_DATABASE_URL"].replace("%", "%%"))
    getattr(command, action)(cfg, target)


def _build(conn, build_id: str, user_id, status: str = "queued", kind: str | None = None) -> None:
    cols = ("id, tenant, created_by, idea, scope, skip_intake, intake_round, status, cancel_requested, "
            "paused_seconds, demo_status, last_seq, created_at, updated_at, root_build_id, revision, origin")
    vals = (":id, 'smalltech', :u, 'x', 'phase1', false, 0, :s, false, 0, 'none', 0, now(), now(), :id, "
            "1, 'web'")
    if kind is not None:
        cols, vals = cols + ", kind", vals + ", :k"
    conn.execute(text(f"INSERT INTO builds ({cols}) VALUES ({vals})"),
                 {"id": build_id, "u": user_id, "s": status, "k": kind})


def _repo_change(conn, build_id: str, tenant: str = "smalltech") -> None:
    conn.execute(text(
        "INSERT INTO repo_changes (build_id, tenant, repo_full_name, repo_id, repo_url, base_branch, "
        "base_sha, branch, request, shots_key) VALUES (:b, :t, 'acme/web', 42, 'https://github.com/acme/web', "
        "'main', :sha, :br, 'make the header blue', 'k')"),
        {"b": build_id, "t": tenant, "sha": "a" * 40, "br": f"code0/{build_id}"})


@pytest.fixture
def at_0006(make_user):
    user = make_user(email="mig7@smalltech.in")
    reset_engine()
    _alembic("downgrade", "0006_multi_tenant")
    reset_engine()
    try:
        yield user
    finally:
        reset_engine()
        _alembic("upgrade", "head")
        reset_engine()


def _names(kind: str) -> set[str]:
    insp = inspect(get_engine())
    return set(getattr(insp, kind)())


def test_0007_is_on_top_of_0006_and_beneath_head():
    """Head moved on to 0008_code_asks (Round 2 R4-D); 0007 stays directly on 0006."""
    from alembic.script import ScriptDirectory

    script = ScriptDirectory(str(ROOT / "src" / "code0" / "db" / "migrations"))
    assert script.get_current_head() == "0008_code_asks"
    assert script.get_revision("0008_code_asks").down_revision == "0007_repo_changes"
    assert script.get_revision("0007_repo_changes").down_revision == "0006_multi_tenant"
    with get_engine().connect() as conn:
        assert MigrationContext.configure(conn).get_current_revision() == "0008_code_asks"


def test_upgrade_gives_old_rows_kind_mvp_and_defaults_new_ones(at_0006):
    with get_engine().begin() as conn:
        _build(conn, "b_aaaaaaaaaa", at_0006.id, "running")
        assert "kind" not in {c["name"] for c in inspect(conn).get_columns("builds")}
    _alembic("upgrade", "head")
    reset_engine()
    with get_engine().begin() as conn:
        assert conn.execute(text("SELECT kind FROM builds WHERE id = 'b_aaaaaaaaaa'")).scalar() == "mvp"
        _build(conn, "b_bbbbbbbbbb", at_0006.id)       # an R2 insert that omits kind
        assert conn.execute(text("SELECT kind FROM builds WHERE id = 'b_bbbbbbbbbb'")).scalar() == "mvp"
        _build(conn, "b_cccccccccc", at_0006.id, kind="repo_change")
        assert conn.execute(text("SELECT kind FROM builds WHERE id = 'b_cccccccccc'")).scalar() == "repo_change"
    col = {c["name"]: c for c in inspect(get_engine()).get_columns("builds")}["kind"]
    assert col["nullable"] is False and "mvp" in str(col["default"])


def test_kind_check_constraint(at_0006):
    _alembic("upgrade", "head")
    reset_engine()
    with pytest.raises(IntegrityError), get_engine().begin() as conn:
        _build(conn, "b_dddddddddd", at_0006.id, kind="x")
    names = {c["name"] for c in inspect(get_engine()).get_check_constraints("builds")}
    assert "ck_builds_kind" in names


def test_tables_foreign_keys_and_indexes():
    insp = inspect(get_engine())
    assert {"repo_changes", "zer0_delegations"} <= set(insp.get_table_names())
    fks = {(tuple(f["constrained_columns"]), f["referred_table"], (f.get("options") or {}).get("ondelete"))
           for f in insp.get_foreign_keys("repo_changes")}
    assert {(("build_id",), "builds", "CASCADE"), (("approved_by",), "users", None),
            (("acting_user_id",), "users", None)} <= fks
    [dfk] = insp.get_foreign_keys("zer0_delegations")
    assert (dfk["constrained_columns"], dfk["referred_table"], dfk["options"].get("ondelete")) == (
        ["user_id"], "users", "CASCADE")
    idx = {i["name"]: i for i in insp.get_indexes("repo_changes")}
    assert idx["ix_repo_changes_tenant"]["column_names"] == ["tenant"]
    assert idx["ix_repo_changes_watch"]["column_names"] == ["next_watch_at"]
    assert idx["ix_repo_changes_publish"]["column_names"] == ["next_publish_at"]
    assert "watch_until IS NOT NULL" in idx["ix_repo_changes_watch"]["dialect_options"]["postgresql_where"]
    assert "next_publish_at IS NOT NULL" in idx["ix_repo_changes_publish"]["dialect_options"]["postgresql_where"]
    didx = {i["name"]: i for i in insp.get_indexes("zer0_delegations")}
    assert didx["ix_zer0_delegations_expires_at"]["column_names"] == ["expires_at"]
    assert {c["name"] for c in insp.get_check_constraints("repo_changes")} == {"ck_repo_changes_next_session"}


def test_repo_changes_defaults_and_session_check(make_user):
    user = make_user(email="rc@smalltech.in")
    with get_engine().begin() as conn:
        _build(conn, "b_eeeeeeeeee", user.id, kind="repo_change")
        _repo_change(conn, "b_eeeeeeeeee")
        row = conn.execute(text("SELECT next_session, plan_version, feedback, publish_attempts, created_at "
                                "IS NOT NULL FROM repo_changes")).one()
    assert tuple(row) == ("plan", 0, [], 0, True)
    with pytest.raises(IntegrityError), get_engine().begin() as conn:
        conn.execute(text("UPDATE repo_changes SET next_session = 'review'"))


def test_deleting_the_build_deletes_its_repo_change_and_the_user_its_delegation(make_user):
    user = make_user(email="del@smalltech.in")
    with get_engine().begin() as conn:
        _build(conn, "b_ffffffffff", user.id, kind="repo_change")
        _repo_change(conn, "b_ffffffffff")
        conn.execute(text("INSERT INTO zer0_delegations (user_id, tenant, ciphertext, expires_at) "
                          "VALUES (:u, 'smalltech', :c, now() + interval '1 hour')"), {"u": user.id, "c": b"x"})
        conn.execute(text("DELETE FROM builds WHERE id = 'b_ffffffffff'"))
        assert conn.execute(text("SELECT count(*) FROM repo_changes")).scalar() == 0
        conn.execute(text("DELETE FROM users WHERE id = :u"), {"u": user.id})
        assert conn.execute(text("SELECT count(*) FROM zer0_delegations")).scalar() == 0


def test_downgrade_deletes_repo_changes_removes_the_schema_and_upgrade_works_again(make_user):
    user = make_user(email="down@smalltech.in")
    with get_engine().begin() as conn:
        _build(conn, "b_gggggggggg", user.id, "running")
        _build(conn, "b_hhhhhhhhhh", user.id, "awaiting_approval", kind="repo_change")
        _repo_change(conn, "b_hhhhhhhhhh")
        conn.execute(text("INSERT INTO events (build_id, seq, kind, title, detail, created_at) "
                          "VALUES ('b_hhhhhhhhhh', 1, 'note', 't', '{}'::jsonb, now())"))
    reset_engine()
    _alembic("downgrade", "0006_multi_tenant")
    try:
        reset_engine()
        insp = inspect(get_engine())
        assert not {"repo_changes", "zer0_delegations"} & set(insp.get_table_names())
        assert "kind" not in {c["name"] for c in insp.get_columns("builds")}
        assert "ck_builds_kind" not in {c["name"] for c in insp.get_check_constraints("builds")}
        with get_engine().connect() as conn:
            assert [r[0] for r in conn.execute(text("SELECT id FROM builds ORDER BY id"))] == ["b_gggggggggg"]
            assert conn.execute(text("SELECT count(*) FROM events WHERE build_id = 'b_hhhhhhhhhh'")).scalar() == 0
    finally:
        reset_engine()
        _alembic("upgrade", "head")
        reset_engine()
    with get_engine().connect() as conn:
        assert conn.execute(text("SELECT kind FROM builds WHERE id = 'b_gggggggggg'")).scalar() == "mvp"


def test_0007_is_expand_only():
    import ast

    source = (VERSIONS / "0007_repo_changes.py").read_text()
    upgrade = next(n for n in ast.parse(source).body if isinstance(n, ast.FunctionDef) and n.name == "upgrade")
    ops = {c.func.attr for c in ast.walk(upgrade) if isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)
           and isinstance(c.func.value, ast.Name) and c.func.value.id == "op"}
    assert not ops & {"drop_column", "drop_table", "rename_table", "alter_column", "execute"}
