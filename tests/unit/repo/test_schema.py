"""``code0.repo.schema`` (R3-B; spec/agent.md §4.11): RepoPlan rules, TestRun / RepoResult, ``extract_plan`` and
``extract_summary``. Pure — no DB."""

from __future__ import annotations

import copy
import json

import pytest
from pydantic import ValidationError

from code0.repo.schema import (PlanFile, PlanPage, RepoPlan, RepoResult, ShotPair, TestRun, extract_plan,
                               extract_summary)

PLAN = {
    "summary": "Make the header blue on every page",
    "approach": "Change the header colour token in the theme and update the one snapshot that pins it.",
    "files": [{"path": "src/theme.css", "change": "modify", "why": "the header colour lives here"}],
    "risks": ["The brand guide may want a different blue"],
    "questions": [],
    "test_command": "npm ci && npm test",
    "test_reason": "package.json scripts.test",
    "ui_change": False,
    "pages": [],
    "app_command": None,
    "mock_html": None,
}


def plan(**over):
    d = copy.deepcopy(PLAN)
    d.update(over)
    return d


def test_the_spec_example_is_accepted():
    p = RepoPlan.model_validate(PLAN)
    assert p.files[0] == PlanFile(path="src/theme.css", change="modify", why="the header colour lives here")
    assert p.test_command == "npm ci && npm test" and p.app_command is None


def test_a_ui_plan_with_pages_and_a_mock_is_accepted():
    p = RepoPlan.model_validate(plan(ui_change=True, mock_html="<html></html>", app_command="npm start",
                                     pages=[{"path": "/", "label": "Home"}]))
    assert p.pages == [PlanPage(path="/", label="Home")]


@pytest.mark.parametrize("path", ["../x", "/etc/x", "a\\b", ".github/workflows/ci.yml", ".code0/x",
                                  "a/../b", "a\x00b", ".github/workflows", ".code0", "./.code0/x", ""])
def test_unsafe_file_paths_are_refused(path):
    with pytest.raises(ValidationError):
        RepoPlan.model_validate(plan(files=[{"path": path, "change": "add", "why": "x"}]))


def test_file_count_bounds():
    one = {"path": "a.txt", "change": "add", "why": "x"}
    RepoPlan.model_validate(plan(files=[{**one, "path": f"f{i}.txt"} for i in range(50)]))
    with pytest.raises(ValidationError):
        RepoPlan.model_validate(plan(files=[]))
    with pytest.raises(ValidationError):
        RepoPlan.model_validate(plan(files=[{**one, "path": f"f{i}.txt"} for i in range(51)]))


@pytest.mark.parametrize("bad", [
    {"pages": [{"path": "home", "label": "Home"}], "app_command": "x"},          # no leading /
    {"pages": [{"path": "/a b", "label": "x"}], "app_command": "x"},            # whitespace
    {"ui_change": True, "mock_html": None},                                      # mock required
    {"ui_change": True, "mock_html": "x" * 60_001},
    {"mock_html": "x" * 60_001},
    {"test_command": "npm ci\nnpm test"},
    {"app_command": "a\nb"},
    {"summary": "short"},
    {"approach": "too short"},
    {"unexpected": 1},
    {"ui_change": "yes"},
])
def test_invalid_plans_are_refused(bad):
    with pytest.raises(ValidationError):
        RepoPlan.model_validate(plan(**bad))


def test_format_slips_seen_live_are_normalised_not_refused():
    # b_ehdkvhjd7y (2026-12-22): a long summary, "change": "create", and pages with no app_command.
    p = RepoPlan.model_validate(plan(
        summary="word " * 100, ui_change=True, mock_html="<html></html>",
        files=[{"path": "a.html", "change": "create", "why": "w" * 400},
               {"path": "b.py", "change": "Update", "why": "x"},
               {"path": "c.py", "change": "remove", "why": "x"}],
        risks=["r" * 400] * 12, questions=["q"] * 7, pages=["/replies"], app_command=None))
    assert len(p.summary) == 300 and p.summary.endswith("…") and "\n" not in p.summary
    assert [f.change for f in p.files] == ["add", "modify", "delete"] and len(p.files[0].why) == 300
    assert len(p.risks) == 10 and all(len(r) == 300 for r in p.risks) and len(p.questions) == 5
    assert p.pages == [PlanPage(path="/replies", label="/replies")] and p.app_command is None
    wrapped = RepoPlan.model_validate(plan(summary="line one is long enough\nline two"))
    assert wrapped.summary == "line one is long enough line two"


def test_a_60000_char_mock_is_accepted():
    RepoPlan.model_validate(plan(ui_change=True, mock_html="x" * 60_000))


def test_test_run_and_repo_result_round_trip():
    run = TestRun(command="pytest", status="passed", exit_code=0, passed=3, failed=0, errors=0, duration_s=1.5,
                  tail="3 passed", note=None)
    shot = ShotPair(label="Home", path="/", before_key="builds/b_x/shots/before-1.png",
                    after_key="builds/b_x/shots/after-1.png")
    res = RepoResult(head_sha="a" * 40, summary="did it", risks=["r"], tests=run, shots=[shot], shots_note=None)
    assert RepoResult.model_validate(json.loads(res.model_dump_json())) == res
    with pytest.raises(ValidationError):
        TestRun(command=None, status="maybe", exit_code=None, passed=None, failed=None, errors=None,
                duration_s=0, tail="", note=None)


# ---- extract_plan -----------------------------------------------------------------------------------


def marked(d) -> str:
    return f"CODE0_PLAN_BEGIN\n{json.dumps(d)}\nCODE0_PLAN_END"


def test_markers_win_over_a_fence():
    other = plan(summary="The fenced plan, which should lose")
    text = f"```json\n{json.dumps(other)}\n```\nthen\n{marked(PLAN)}\n"
    p, errors = extract_plan(text)
    assert errors == [] and p is not None and p.summary == PLAN["summary"]


def test_the_last_marker_pair_wins():
    first = plan(summary="The first draft of the plan")
    p, errors = extract_plan(marked(first) + "\nI reconsidered.\n" + marked(PLAN))
    assert errors == [] and p.summary == PLAN["summary"]


def test_a_fence_alone_works_and_the_last_fence_wins():
    p, errors = extract_plan(f"```json\n{json.dumps(plan(summary='An earlier fenced plan'))}\n```\n"
                             f"```json\n{json.dumps(PLAN)}\n```")
    assert errors == [] and p.summary == PLAN["summary"]


def test_bare_json_works():
    p, errors = extract_plan(json.dumps(PLAN))
    assert errors == [] and p is not None


def test_a_begin_without_an_end_falls_back():
    p, errors = extract_plan(marked(PLAN) + "\nCODE0_PLAN_BEGIN\n{ half")
    assert errors == [] and p is not None


@pytest.mark.parametrize("text", ["", "no plan here at all", "CODE0_PLAN_BEGIN\nnot json\nCODE0_PLAN_END",
                                  "CODE0_PLAN_BEGIN\n[1, 2]\nCODE0_PLAN_END", "```json\n{\"a\": 1}\n```"])
def test_garbage_gives_none_and_errors(text):
    p, errors = extract_plan(text)
    assert p is None and 1 <= len(errors) <= 10 and all(0 < len(e) <= 200 for e in errors)


def test_errors_are_capped_at_ten_of_200_chars():
    bad = plan(files=[{"path": f"../{i}", "change": "zap", "why": "x" * 400} for i in range(20)])
    p, errors = extract_plan(marked(bad))
    assert p is None and len(errors) == 10 and all(len(e) <= 200 for e in errors)
    assert errors[0].startswith("files.0.")


# ---- extract_summary --------------------------------------------------------------------------------


def test_extract_summary():
    text = "noise\nCODE0_SUMMARY_BEGIN\nChanged the header.\n- Risk: colour clash\nCODE0_SUMMARY_END\nCODE0_DONE change"
    assert extract_summary(text) == "Changed the header.\n- Risk: colour clash"


def test_extract_summary_last_pair_wins_none_when_missing_and_capped():
    assert extract_summary("CODE0_SUMMARY_BEGIN\none\nCODE0_SUMMARY_END CODE0_SUMMARY_BEGIN\ntwo\nCODE0_SUMMARY_END") == "two"
    assert extract_summary("no markers") is None
    assert extract_summary("CODE0_SUMMARY_BEGIN\n   \nCODE0_SUMMARY_END") is None
    assert extract_summary("CODE0_SUMMARY_BEGIN\nonly begin") is None
    long = extract_summary("CODE0_SUMMARY_BEGIN\n" + "x" * 3000 + "\nCODE0_SUMMARY_END")
    assert long is not None and len(long) <= 1500


def test_a_page_may_be_a_bare_path_or_lack_a_label():
    # Seen with a real model at the R3 gate: "pages": ["/"] and then [{"path": "/"}] were both refused.
    assert PlanPage.model_validate("/") == PlanPage(path="/", label="/")
    assert PlanPage.model_validate({"path": "/about"}).label == "/about"
    assert PlanPage.model_validate({"path": "/", "label": "Home"}).label == "Home"


def test_the_plan_prompt_spells_out_the_page_shape():
    from pathlib import Path
    import code0
    text = (Path(code0.__file__).parent / "prompts" / "repo_plan.md").read_text()
    assert '{"path": "/url/path", "label": "short name"}' in text
