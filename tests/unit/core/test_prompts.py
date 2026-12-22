import pytest

from code0 import prompts
from code0.intake.schema import MUST_BRIEF_DECIDE, TRANSCRIPT_NONE

VARS = dict(idea="a shared grocery list", transcript=TRANSCRIPT_NONE, round=1, min_rounds=3,
            max_rounds=6, must_brief=MUST_BRIEF_DECIDE)


def test_intake_prompt_renders_every_variable():
    text = prompts.render("intake", **VARS)
    assert "{{" not in text
    assert "a shared grocery list" in text and "This is round 1." in text
    assert '"round":1,' in text and MUST_BRIEF_DECIDE in text
    assert "NEVER ask about programming language" in text


def test_missing_variable_raises():
    with pytest.raises(prompts.MissingPromptVariable):
        prompts.render("intake", idea="x")


def test_unknown_prompt_raises():
    with pytest.raises(FileNotFoundError):
        prompts.load("nope")
