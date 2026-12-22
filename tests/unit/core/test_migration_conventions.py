"""Migrations are expand-only from ``0005`` on (slice 5A, M9; spec/architecture.md → Conventions →
"Migrations (expand/contract)").

``migrate`` runs before the service deploy while the previous revision keeps serving, and a rollback
runs the previous image on the new schema. So in a revision's ``upgrade()``:
- ``op.add_column`` of a column with ``nullable=False`` (or ``primary_key=True``) must carry
  ``server_default``;
- ``op.drop_column`` / ``op.drop_table`` / ``op.rename_table`` / ``op.alter_column(..., nullable=False)``
  / ``op.alter_column(..., new_column_name=…)`` and raw ``op.execute`` SQL that drops, renames or sets
  ``NOT NULL`` are **contract** steps: allowed only in a revision whose module docstring says
  ``CONTRACT: <the release it follows>``.
``downgrade()`` is not checked (it undoes the expand by design).

The checker is a static AST read of the revision file, so it is tested here against synthetic
revisions as well as against every real revision ≥ 0005.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

VERSIONS = Path(__file__).resolve().parents[3] / "src" / "code0" / "db" / "migrations" / "versions"
FIRST_EXPAND_ONLY = 5
_CONTRACT_DOC = re.compile(r"\bCONTRACT:[ \t]*\S")   # the release it follows, on the same line
_CONTRACT_SQL = re.compile(r"\b(DROP\s+(COLUMN|TABLE)|SET\s+NOT\s+NULL|"
                           r"DROP\s+DEFAULT|RENAME\b|ALTER\s+COLUMN\s+\S+\s+(SET\s+DATA\s+)?TYPE)",
                           re.IGNORECASE)


def _kw(call: ast.Call, name: str) -> ast.expr | None:
    return next((k.value for k in call.keywords if k.arg == name), None)


def _is_true(node: ast.expr | None) -> bool:
    return isinstance(node, ast.Constant) and node.value is True


def _is_false(node: ast.expr | None) -> bool:
    return isinstance(node, ast.Constant) and node.value is False


def _op_name(call: ast.Call) -> str | None:
    """``op.<name>(…)`` → ``name``."""
    func = call.func
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id == "op":
        return func.attr
    return None


def _column_calls(call: ast.Call) -> list[ast.Call]:
    return [a for a in ast.walk(call) if isinstance(a, ast.Call) and isinstance(a.func, (ast.Attribute, ast.Name))
            and (a.func.attr if isinstance(a.func, ast.Attribute) else a.func.id) == "Column"]


def _sql_text(node: ast.expr) -> str:
    return " ".join(n.value for n in ast.walk(node) if isinstance(n, ast.Constant)
                    and isinstance(n.value, str))


def check_revision_source(source: str, name: str = "<revision>") -> list[str]:
    """Every expand/contract violation of one revision file (empty list = it is expand-only, or a
    declared contract step)."""
    tree = ast.parse(source)
    contract = bool(_CONTRACT_DOC.search(ast.get_docstring(tree) or ""))
    upgrade = next((n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "upgrade"), None)
    if upgrade is None:
        return []
    problems: list[str] = []
    for call in (n for n in ast.walk(upgrade) if isinstance(n, ast.Call)):
        op_name = _op_name(call)
        if op_name == "add_column":
            for col in _column_calls(call):
                not_null = _is_false(_kw(col, "nullable")) or _is_true(_kw(col, "primary_key"))
                if not_null and _kw(col, "server_default") is None:
                    problems.append(f"{name}:{call.lineno}: add_column of a NOT NULL column without "
                                    "server_default")
        elif contract:
            continue
        elif op_name in ("drop_column", "drop_table", "rename_table"):
            problems.append(f"{name}:{call.lineno}: op.{op_name} is a contract step (docstring needs "
                            "'CONTRACT: <release>')")
        elif op_name == "alter_column":
            if _is_false(_kw(call, "nullable")):
                problems.append(f"{name}:{call.lineno}: alter_column(nullable=False) is a contract step")
            if _kw(call, "new_column_name") is not None:
                problems.append(f"{name}:{call.lineno}: renaming a column is a contract step")
        elif op_name == "execute" and call.args and _CONTRACT_SQL.search(_sql_text(call.args[0])):
            problems.append(f"{name}:{call.lineno}: raw SQL that drops/renames/sets NOT NULL is a "
                            "contract step")
    return problems


def _expand_only_revisions() -> list[Path]:
    files = []
    for path in sorted(VERSIONS.glob("[0-9][0-9][0-9][0-9]_*.py")):
        if int(path.name[:4]) >= FIRST_EXPAND_ONLY:
            files.append(path)
    return files


# ---- the real revisions ------------------------------------------------------------------------


def test_0005_is_checked():
    assert "0005_hardening.py" in {p.name for p in _expand_only_revisions()}


def test_0006_is_checked():
    assert "0006_multi_tenant.py" in {p.name for p in _expand_only_revisions()}
    assert check_revision_source((VERSIONS / "0006_multi_tenant.py").read_text(),
                                 "0006_multi_tenant.py") == []


def test_0007_is_checked():
    assert "0007_repo_changes.py" in {p.name for p in _expand_only_revisions()}
    assert check_revision_source((VERSIONS / "0007_repo_changes.py").read_text(),
                                 "0007_repo_changes.py") == []


def test_0008_is_checked():
    assert "0008_code_asks.py" in {p.name for p in _expand_only_revisions()}
    assert check_revision_source((VERSIONS / "0008_code_asks.py").read_text(),
                                 "0008_code_asks.py") == []


@pytest.mark.parametrize("path", _expand_only_revisions(), ids=lambda p: p.name)
def test_every_revision_from_0005_is_expand_only(path):
    assert check_revision_source(path.read_text(), path.name) == []


def test_0004_would_have_been_refused():
    """Sanity: 0004 (pre-convention) does what the rule forbids — SET NOT NULL in the same release."""
    problems = check_revision_source((VERSIONS / "0004_living_projects.py").read_text())
    assert any("alter_column(nullable=False)" in p for p in problems)


# ---- synthetic revisions -----------------------------------------------------------------------

HEADER = '"""{doc}\n\nRevision ID: 0099_x\n"""\nimport sqlalchemy as sa\nfrom alembic import op\n\n'


def _rev(body: str, doc: str = "0099_x — synthetic") -> str:
    lines = "\n".join("    " + ln for ln in body.strip().splitlines())
    return HEADER.format(doc=doc) + f"def upgrade() -> None:\n{lines}\n\n\ndef downgrade() -> None:\n" \
        "    op.drop_column('builds', 'x')\n"


def test_not_null_column_without_server_default_fails():
    src = _rev("op.add_column('builds', sa.Column('x', sa.Text(), nullable=False))")
    [problem] = check_revision_source(src, "0099_x.py")
    assert "0099_x.py" in problem and "server_default" in problem


def test_primary_key_column_without_server_default_fails():
    src = _rev("op.add_column('t', sa.Column('x', sa.Integer(), primary_key=True))")
    assert check_revision_source(src)


def test_not_null_column_with_server_default_passes():
    src = _rev("op.add_column('builds', sa.Column('x', sa.Integer(), nullable=False, "
               "server_default=sa.text('0')))")
    assert check_revision_source(src) == []


def test_nullable_columns_indexes_tables_and_triggers_pass():
    src = _rev("""
op.add_column('builds', sa.Column('x', sa.Text(), nullable=True))
op.add_column('builds', sa.Column('y', sa.Text()))
op.create_index('ix_y', 'builds', ['y'])
op.create_table('t', sa.Column('id', sa.Integer(), primary_key=True), sa.Column('n', sa.Text(), nullable=False))
op.execute("CREATE OR REPLACE FUNCTION f() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RETURN NEW; END $$")
""")
    assert check_revision_source(src) == []


@pytest.mark.parametrize("body, expect", [
    ("op.drop_column('builds', 'x')", "drop_column"),
    ("op.drop_table('t')", "drop_table"),
    ("op.rename_table('t', 'u')", "rename_table"),
    ("op.alter_column('builds', 'x', existing_type=sa.Text(), nullable=False)", "nullable=False"),
    ("op.alter_column('builds', 'x', new_column_name='y')", "renaming"),
    ("op.execute('ALTER TABLE builds ALTER COLUMN x SET NOT NULL')", "raw SQL"),
    ("op.execute('ALTER TABLE builds DROP COLUMN x')", "raw SQL"),
])
def test_contract_steps_need_a_contract_docstring(body, expect):
    problems = check_revision_source(_rev(body))
    assert len(problems) == 1 and expect in problems[0]
    declared = _rev(body, doc="0099_x — CONTRACT: follows release 0.6 (every image writes x)")
    assert check_revision_source(declared) == []


def test_contract_docstring_does_not_excuse_a_not_null_add():
    src = _rev("op.add_column('builds', sa.Column('x', sa.Text(), nullable=False))",
               doc="0099_x\n\nCONTRACT: follows 0.6")
    assert check_revision_source(src)


def test_contract_needs_the_release_it_follows():
    src = _rev("op.drop_column('builds', 'x')", doc="0099_x\n\nCONTRACT:")
    assert check_revision_source(src)


def test_downgrade_is_not_checked():
    src = _rev("op.add_column('builds', sa.Column('x', sa.Text(), nullable=True))")
    assert "drop_column" in src and check_revision_source(src) == []


def test_conventions_run_on_a_synthetic_file_in_the_versions_layout(tmp_path):
    """The file-level check the real revisions go through, on a written-out bad revision."""
    bad = tmp_path / "0099_bad.py"
    bad.write_text(_rev("op.add_column('builds', sa.Column('x', sa.Text(), nullable=False))"))
    assert check_revision_source(bad.read_text(), bad.name)
    good = tmp_path / "0005_hardening.py"
    good.write_text((VERSIONS / "0005_hardening.py").read_text())
    assert check_revision_source(good.read_text(), good.name) == []
