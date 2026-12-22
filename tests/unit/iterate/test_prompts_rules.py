"""``prompts/_rules.md`` extraction (slice 4D, spec/agent.md §4.8): ``build.md`` renders byte-identical
to before the extraction (golden file rendered from the pre-4D template), and ``iterate.md`` carries the
same rules block."""

from __future__ import annotations

from pathlib import Path

import pytest

from code0 import prompts

GOLDEN = Path(__file__).resolve().parent / "golden" / "build_rendered.txt"
VALUES = dict(build_id="b_golden0001", scope="phase1", title="Golden todo list",
              brief="A todo list: add, list, complete.", phase1_path="add a todo and see it listed",
              assumptions="single user; no login",
              scope_rule="Then STOP: end the session after Phase 1 is committed and its gate is green.")
BLOCKS = ("BINDING STACK (record as the user's stack preference)", "SERVED UNDER A BASE PATH (mandatory)",
          "RUN MANIFEST (mandatory) — commit `code0.json` at the repo root:")


def test_build_md_renders_byte_identical_to_the_golden_file():
    assert prompts.render("build", **VALUES).encode("utf-8") == GOLDEN.read_bytes()


def test_build_worker_prompt_still_matches_golden(settings):
    """The worker's own renderer (harness line + build.md) over the same values."""
    from types import SimpleNamespace

    from code0.worker.session import render_build_prompt

    b = SimpleNamespace(id=VALUES["build_id"], scope="phase1", title=VALUES["title"],
                        brief=VALUES["brief"], idea=None, phase1_path=VALUES["phase1_path"],
                        assumptions=["single user", "no login"])
    first, body = render_build_prompt(b, settings).split("\n", 1)
    assert first.startswith("/zero-shot-harness:zero-shot-build")
    assert body == GOLDEN.read_text(encoding="utf-8")


def test_the_rules_live_only_in_rules_md():
    build = prompts.load("build")
    rules = prompts.load("_rules")
    assert "{{rules}}" in build
    for block in BLOCKS:
        assert block not in build
        assert rules.count(block) == 1
    assert "{{build_id}}" in rules                      # rendered with the including template's values


def test_iterate_md_carries_the_same_rules_rendered_for_its_build():
    rendered_rules = prompts.render_text(prompts.rules_text(), {"build_id": "b_child00001"})
    out = prompts.render("iterate", build_id="b_child00001", revision=2, parent_id="b_parent0001",
                         title="T", change_request="add a footer", history="(none)", brief="B")
    assert rendered_rules in out
    assert "/apps/b_child00001/" in out and "{{" not in out
    assert out.index(BLOCKS[0]) < out.index("(The app is now served at /apps/b_child00001/")


def test_explicit_rules_value_wins_and_values_are_not_re_rendered():
    out = prompts.render("build", **{**VALUES, "rules": "RULES-X",
                                     "brief": "literally {{rules}} and {{build_id}}"})
    assert "RULES-X" in out and BLOCKS[0] not in out
    assert "literally {{rules}} and {{build_id}}" in out


def test_templates_without_rules_are_untouched():
    assert prompts.with_rules("no rules here {{x}}") == "no rules here {{x}}"


def test_missing_variable_inside_the_rules_still_raises():
    values = dict(VALUES)
    values.pop("build_id")
    with pytest.raises(prompts.MissingPromptVariable):
        prompts.render("build", **values)
