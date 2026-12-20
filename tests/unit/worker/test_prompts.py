"""Build / resume / repair prompts (spec/agent.md §4.3–4.4)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from code0 import prompts
from code0.worker.session import render_build_prompt


def build(**kw):
    base = dict(id="b_abcdefghij", title="Todo list", brief="A todo list.\nWith {{braces}} kept.",
                idea="x", phase1_path="add a todo", assumptions=["single user", "no login"], scope="phase1")
    base.update(kw)
    return SimpleNamespace(**base)


def test_build_prompt_forces_the_binding_rules(settings):
    text = render_build_prompt(build(), settings)
    lines = text.splitlines()
    assert lines[0] == "/zero-shot-harness:zero-shot-build"
    assert lines[1] == "code0 BUILD — build_id b_abcdefghij, scope phase1"
    for must in ("INTAKE IS COMPLETE", "do NOT use AskUserQuestion", "mcp__code0__ask_user",
                 "FastAPI (preferred) or Flask", "SQLite only", "No external paid APIs",
                 "clearly\n  labelled stub", "/apps/b_abcdefghij/", "--root-path /apps/b_abcdefghij",
                 "SCRIPT_NAME=/apps/b_abcdefghij", "Routes are declared WITHOUT the prefix",
                 "Never hard-code absolute URLs", 'root_path "/apps/test"', "code0.json",
                 '"version": 1, "kind": "asgi" | "wsgi"', "uv.lock", "commit locally on `main`",
                 "There is NO remote", "Then STOP: end the session after Phase 1",
                 "CODE0_DONE phase=", "CODE0_BLOCKED"):
        assert must in text, must
    assert "A todo list.\nWith {{braces}} kept." in text     # brief values are not re-rendered
    assert "Assumptions already made: <user_text>single user; no login</user_text>" in text
    assert "Phase-1 core path: <user_text>add a todo" in text


def test_full_scope_continues_through_every_phase(settings):
    text = render_build_prompt(build(scope="full", assumptions=[]), settings)
    assert "scope full" in text and "continue until every roadmap phase is done" in text
    assert "Then STOP" not in text and "Assumptions already made: <user_text>(none)</user_text>" in text


def test_skillfile_mode_first_line(settings, monkeypatch, tmp_path):
    from code0.config import get_settings, reset_settings

    monkeypatch.setenv("CODE0_HARNESS_MODE", "skillfile")
    monkeypatch.setenv("CODE0_HARNESS_DIR", str(tmp_path))
    reset_settings()
    first = render_build_prompt(build(), get_settings()).splitlines()[0]
    assert first == f"Read {tmp_path}/skills/zero-shot-build/SKILL.md and act as its ROOT SESSION for the build below."


def test_resume_and_repair_prompts():
    assert prompts.render("resume_after_limit").startswith("You were paused by a Claude usage limit.")
    text = prompts.render("repair_demo", reason="code0.json is missing", log_tail="boom",
                          build_id="b_abcdefghij")
    assert text.startswith("code0 tried to start your app as a demo and it failed: code0.json is missing")
    assert "--- last log lines ---\nboom\n" in text and "/apps/b_abcdefghij/" in text
    with pytest.raises(prompts.MissingPromptVariable):
        prompts.render("repair_demo", reason="x")
