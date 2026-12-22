"""0008_code_asks (R4-D, spec/data.md): ``code_asks`` with ``ck_code_asks_status``, its FK and indexes,
expand-only; the downgrade drops it and the upgrade works again. Runs on the test DB (downgrade to 0007,
upgrade) and restores head afterwards."""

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


def _ask(conn, ask_id: str, user_id, status: str = "queued") -> None:
    conn.execute(text(
        "INSERT INTO code_asks (id, tenant, user_id, repo_full_name, repo_id, repo_url, base_branch, base_sha, "
        "question, status, claude_pool) VALUES (:id, 'acme', :u, 'acme-org/greeter', 7, "
        "'https://github.com/acme-org/greeter', 'main', :sha, 'What does it do?', :s, 'owner')"),
        {"id": ask_id, "u": user_id, "sha": "a" * 40, "s": status})


@pytest.fixture
def at_0007():
    reset_engine()
    _alembic("downgrade", "0007_repo_changes")
    reset_engine()
    try:
        yield
    finally:
        reset_engine()
        _alembic("upgrade", "head")
        reset_engine()


def test_head_is_0008_on_top_of_0007():
    from alembic.script import ScriptDirectory

    script = ScriptDirectory(str(ROOT / "src" / "code0" / "db" / "migrations"))
    assert script.get_current_head() == "0008_code_asks"
    assert script.get_revision("0008_code_asks").down_revision == "0007_repo_changes"
    with get_engine().connect() as conn:
        assert MigrationContext.configure(conn).get_current_revision() == "0008_code_asks"


def test_upgrade_creates_the_table_with_its_constraint_fk_and_indexes():
    insp = inspect(get_engine())
    assert "code_asks" in insp.get_table_names()
    cols = {c["name"]: c for c in insp.get_columns("code_asks")}
    for name in ("id", "tenant", "user_id", "repo_full_name", "repo_id", "repo_url", "base_branch", "base_sha",
                 "question", "status", "claude_pool", "files", "created_at"):
        assert cols[name]["nullable"] is False, name
    for name in ("claim_hash", "claim_expires_at", "token_hash", "runner_ref", "answer", "failure_kind", "error",
                 "started_at", "finished_at"):
        assert cols[name]["nullable"] is True, name
    assert {c["name"] for c in insp.get_check_constraints("code_asks")} == {"ck_code_asks_status"}
    [fk] = insp.get_foreign_keys("code_asks")
    assert (fk["constrained_columns"], fk["referred_table"], fk["options"].get("ondelete")) == (
        ["user_id"], "users", "CASCADE")
    idx = {i["name"]: i["column_names"] for i in insp.get_indexes("code_asks")}
    assert idx == {"ix_code_asks_tenant_created": ["tenant", "created_at"],
                   "ix_code_asks_status_created": ["status", "created_at"],
                   "ix_code_asks_reuse": ["tenant", "repo_id", "base_sha"]}


def test_a_status_outside_the_check_is_refused_and_defaults_apply(make_user):
    user = make_user(email="ask8@smalltech.in")
    with get_engine().begin() as conn:
        _ask(conn, "a_aaaaaaaaaa", user.id)
        row = conn.execute(text("SELECT files, created_at IS NOT NULL FROM code_asks")).one()
    assert tuple(row) == ([], True)
    with pytest.raises(IntegrityError), get_engine().begin() as conn:
        _ask(conn, "a_bbbbbbbbbb", user.id, status="x")


def test_deleting_the_user_deletes_its_questions(make_user):
    user = make_user(email="askdel@smalltech.in")
    with get_engine().begin() as conn:
        _ask(conn, "a_cccccccccc", user.id)
        conn.execute(text("DELETE FROM users WHERE id = :u"), {"u": user.id})
        assert conn.execute(text("SELECT count(*) FROM code_asks")).scalar() == 0


def test_downgrade_drops_the_table_and_upgrade_works_again(at_0007):
    insp = inspect(get_engine())
    assert "code_asks" not in insp.get_table_names()
    _alembic("upgrade", "head")
    reset_engine()
    assert "code_asks" in inspect(get_engine()).get_table_names()
    with get_engine().connect() as conn:
        assert MigrationContext.configure(conn).get_current_revision() == "0008_code_asks"


def test_0008_is_expand_only():
    import ast

    source = (VERSIONS / "0008_code_asks.py").read_text()
    upgrade = next(n for n in ast.parse(source).body if isinstance(n, ast.FunctionDef) and n.name == "upgrade")
    ops = {c.func.attr for c in ast.walk(upgrade) if isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)
           and isinstance(c.func.value, ast.Name) and c.func.value.id == "op"}
    assert not ops & {"drop_column", "drop_table", "rename_table", "alter_column", "execute"}
    assert ops <= {"create_table", "create_index"}
