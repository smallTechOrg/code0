"""Baseline for failing tests: id parsing, the derived command and the classification (spec/agent.md §4.11 step 4)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from code0.repo.schema import TestRun
from code0.worker import repo, repotests
from code0.worker.repotests import baseline_command, baseline_failures, parse_failed_ids, run_tests

PYTEST_OUT = """\
=========================== short test summary info ============================
FAILED tests/test_a.py::test_one - AssertionError: assert 1 == 2
FAILED tests/test_a.py::TestK::test_two[a - b] - ValueError: x
ERROR tests/test_b.py::test_three - fixture 'db' error
ERROR tests/test_broken.py
FAILED tests/test_a.py::test_one - again
= 3 failed, 2 errors, 90 passed in 4.20s =
"""


def test_pytest_ids_are_read_from_the_short_summary_in_order_without_messages_or_repeats():
    fw, ids, lines = parse_failed_ids(PYTEST_OUT)
    assert fw == "pytest" and lines == 5
    assert ids == ["tests/test_a.py::test_one", "tests/test_a.py::TestK::test_two[a - b]",
                   "tests/test_b.py::test_three", "tests/test_broken.py"]


def test_unittest_ids_are_dotted_paths():
    out = ("FAIL: test_heading (tests.test_app.HomePageTest.test_heading)\n"
           "ERROR: test_x (tests.test_app.GreetTest)\n----\nRan 3 tests in 0.1s\n\nFAILED (failures=1, errors=1)\n")
    assert parse_failed_ids(out) == ("unittest", ["tests.test_app.HomePageTest.test_heading",
                                                  "tests.test_app.GreetTest.test_x"], 2)


def test_output_without_ids_is_unknown():
    assert parse_failed_ids("Tests: 2 failed, 5 passed\nFAIL src/a.test.js\n") == ("", [], 0)
    assert repotests.framework_of(["a.py::t"]) == "pytest" and repotests.framework_of(["m.C.t"]) == "unittest"


def test_run_tests_keeps_ids_only_when_they_account_for_the_failures(tmp_path):
    (tmp_path / "out.txt").write_text(PYTEST_OUT)
    run = run_tests(tmp_path, "cat out.txt; exit 1")
    assert run.failed == 3 and run.errors == 2 and len(run.failed_ids) == 4
    (tmp_path / "out.txt").write_text(PYTEST_OUT.replace("3 failed, 2 errors", "9 failed, 2 errors"))
    assert run_tests(tmp_path, "cat out.txt; exit 1").failed_ids == []          # lines < reported failures
    assert run_tests(tmp_path, "echo ok").failed_ids == []


def test_the_baseline_command_is_derived_conservatively():
    ids = ["tests/a.py::t[x y]"]
    assert baseline_command("uv run pytest -q", "pytest", ids) == "uv run pytest -q -rfE 'tests/a.py::t[x y]'"
    assert baseline_command("uv run pytest tests/unit -x --tb=short", "pytest", ids) == \
        "uv run pytest -x --tb=short -q -rfE 'tests/a.py::t[x y]'"
    assert baseline_command("python3 -m pytest -q", "pytest", ids).startswith("python3 -m pytest -q -rfE")
    assert baseline_command("uv run --extra dev pytest -q", "pytest", ids).startswith("uv run --extra dev pytest")
    for nope in ("uv run pytest -q && echo hi", "make test", "uv run pytest -k foo", "FOO=1 pytest -q",
                 "uv run pytest $(ls)", "uv run --python 3.9 pytest", "npm test"):
        assert baseline_command(nope, "pytest", ids) is None, nope
    assert baseline_command("uv run pytest -q", "", ids) is None
    assert baseline_command("uv run pytest -q", "pytest", []) is None


def test_the_unittest_baseline_command_keeps_the_start_directory_on_the_path():
    ids = ["test_app.T.test_a"]
    assert baseline_command("python3 -m unittest discover -s tests -q", "unittest", ids) == \
        "PYTHONPATH=tests${PYTHONPATH:+:$PYTHONPATH} python3 -m unittest -q test_app.T.test_a"
    assert baseline_command("python3 -m unittest discover -q", "unittest", ids) == "python3 -m unittest -q test_app.T.test_a"
    assert baseline_command("python3 -m unittest discover -t . -s tests", "unittest", ids) is None


def test_too_many_ids_or_an_unknown_command_skip_the_baseline(tmp_path):
    many = [f"t.py::t{i}" for i in range(repotests.BASELINE_MAX_IDS + 1)]
    failing, note = baseline_failures(tmp_path, "a" * 40, "uv run pytest -q", "pytest", many)
    assert failing is None and "too many" in note
    assert baseline_failures(tmp_path, "a" * 40, "make test", "pytest", ["t.py::t"]) == (None, None)
    assert baseline_failures(tmp_path, "nothex", "uv run pytest -q", "pytest", ["t.py::t"]) == (None, None)


def _repo(tmp_path: Path) -> tuple[Path, str]:
    ws = tmp_path / "ws"
    ws.mkdir()
    g = lambda *a: subprocess.run(["git", *a], cwd=ws, check=True, capture_output=True, text=True).stdout.strip()  # noqa: E731
    g("init", "-q", "-b", "main")
    g("config", "user.email", "t@t")
    g("config", "user.name", "t")
    (ws / "a.txt").write_text("base\n")
    (ws / "t.py").write_text("")          # the ids below live here (a file absent on base is left out up front)
    g("add", "-A")
    g("commit", "-q", "-m", "base")
    return ws, g("rev-parse", "HEAD")


def test_the_baseline_runs_in_a_worktree_of_base_sha_and_cleans_up(tmp_path, monkeypatch):
    ws, sha = _repo(tmp_path)
    (ws / "a.txt").write_text("changed\n")
    seen = {}

    def fake_run(tree, cmd, **kw):
        seen["tree"], seen["text"] = Path(tree), (Path(tree) / "a.txt").read_text()
        return TestRun(command=cmd, status="failed", exit_code=1, failed_ids=["t.py::old"])

    monkeypatch.setattr(repotests, "run_tests", fake_run)
    failing, note = baseline_failures(ws, sha, "uv run pytest -q", "pytest", ["t.py::old", "t.py::new"])
    assert failing == {"t.py::old"} and note is None
    assert seen["text"] == "base\n" and seen["tree"].parent == ws.parent and seen["tree"] != ws
    assert not seen["tree"].exists()
    listing = subprocess.run(["git", "worktree", "list"], cwd=ws, capture_output=True, text=True).stdout
    assert len(listing.strip().splitlines()) == 1


def test_a_baseline_that_did_not_run_properly_is_inconclusive(tmp_path, monkeypatch):
    ws, sha = _repo(tmp_path)
    for run in (TestRun(status="not_run", note="x"), TestRun(status="failed", exit_code=4),
                TestRun(status="failed", exit_code=1)):
        monkeypatch.setattr(repotests, "run_tests", lambda *a, _r=run, **k: _r)
        assert baseline_failures(ws, sha, "uv run pytest -q", "pytest", ["t.py::a"]) == (None, repotests.BASELINE_NOTE)
    monkeypatch.setattr(repotests, "run_tests", lambda *a, **k: TestRun(status="passed", exit_code=0))
    assert baseline_failures(ws, sha, "uv run pytest -q", "pytest", ["t.py::a"]) == (set(), None)


def _failed(ids):
    return TestRun(command="c", status="failed", exit_code=1, passed=90, failed=len(ids), failed_ids=ids)


def test_all_failures_already_there_count_as_passed_with_pre_existing():
    b = repo._Baseline()
    b.failing = {"a::1", "a::2"}
    run, new = repo._classify(_failed(["a::1", "a::2"]), b)
    assert new == [] and run.status == "passed" and run.pre_existing == 2 and run.passed == 90
    assert run.failed is None and run.pre_existing_ids == ["a::1", "a::2"] and "already failing" in run.note


def test_a_new_failure_keeps_the_run_failed_and_names_only_the_new_ones():
    b = repo._Baseline()
    b.failing = {"a::1"}
    run, new = repo._classify(_failed(["a::1", "a::2"]), b)
    assert new == ["a::2"] and run.status == "failed" and run.pre_existing == 1
    scope = repo._fix_scope(new, run.pre_existing)
    assert "a::2" in scope and "a::1" not in scope and "out of scope" in scope


def test_without_a_baseline_or_ids_nothing_changes():
    run = _failed(["a::1"])
    assert repo._classify(run, repo._Baseline()) == (run, None)
    b = repo._Baseline()
    b.failing = set()
    bare = TestRun(status="failed", exit_code=1)
    assert repo._classify(bare, b) == (bare, None)
    r2, new = repo._classify(run, b)
    assert new == ["a::1"] and r2.pre_existing == 0 and r2.status == "failed"
    assert repo._fix_scope(None, 0) == ""


# ---- a real pytest repo: tests the change added are new, never "unknown" (exit 4) -------------------------


def test_not_found_lines_name_the_missing_ids():
    out = ("ERROR: not found: /w/ws.baseline/tests/test_a.py::test_new\n(no match in any of [<Module test_a.py>])\n"
           "ERROR: not found: tests/test_c.py::test_x\n")
    ids = ["tests/test_a.py::test_new", "tests/test_c.py::test_x", "tests/test_a.py::test_legacy"]
    assert repotests._not_found(out, ids) == {"tests/test_a.py::test_new", "tests/test_c.py::test_x"}


@pytest.mark.skipif(shutil.which("uv") is None, reason="needs uv")
def test_baseline_on_a_real_pytest_repo_with_tests_the_change_added(tmp_path):
    ws = tmp_path / "ws"
    (ws / "tests").mkdir(parents=True)

    def git(*a):
        subprocess.run(["git", *a], cwd=ws, check=True, capture_output=True)

    git("init", "-q")
    git("config", "user.email", "t@t")
    git("config", "user.name", "t")
    (ws / "tests" / "test_a.py").write_text("def test_legacy():\n    assert False\n\ndef test_ok():\n    pass\n")
    git("add", "-A")
    git("commit", "-qm", "base")
    base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ws, capture_output=True, text=True).stdout.strip()
    with (ws / "tests" / "test_a.py").open("a") as f:
        f.write("\ndef test_new_in_old_file():\n    assert False\n")
    (ws / "tests" / "test_b.py").write_text("def test_new_file():\n    assert False\n")
    git("add", "-A")
    git("commit", "-qm", "head")
    cmd = "uv run --with pytest pytest -q"
    head = repotests.run_tests(ws, cmd)
    assert sorted(head.failed_ids) == ["tests/test_a.py::test_legacy", "tests/test_a.py::test_new_in_old_file",
                                       "tests/test_b.py::test_new_file"]
    failing, why = repotests.baseline_failures(ws, base, cmd, repotests.framework_of(head.failed_ids),
                                               head.failed_ids)
    assert (failing, why) == ({"tests/test_a.py::test_legacy"}, None)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["ws"]          # the baseline worktree is gone
