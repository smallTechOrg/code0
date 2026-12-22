"""R3-F required test 3 — ``repotests.run_tests`` and its count parsers: exit codes, sample outputs of every
runner, a missing command, the timeout, the child environment and the redacted, bounded tail."""

from __future__ import annotations

import pytest

from code0.worker import repotests
from code0.worker.repotests import parse_counts, run_tests

SAMPLES = {
    "pytest": ("=== FAILURES ===\nE assert 1 == 2\n=========== 2 failed, 5 passed, 1 error in 0.31s ===========",
               {"passed": 5, "failed": 2, "errors": 1}),
    "pytest -q": ("F.\n1 failed, 1 passed in 0.02s", {"passed": 1, "failed": 1, "errors": 0}),
    "unittest": ("F.E\n======\nFAIL: test_x\n\nRan 7 tests in 0.002s\n\nFAILED (failures=2, errors=1)",
                 {"passed": 4, "failed": 2, "errors": 1}),
    "unittest ok": ("Ran 3 tests in 0.001s\n\nOK", {"passed": 3, "failed": 0, "errors": 0}),
    "jest": ("Tests:       1 failed, 4 passed, 5 total\nTime: 1s", {"passed": 4, "failed": 1, "errors": 0}),
    "vitest": ("  Tests  2 failed | 8 passed (10)", {"passed": 8, "failed": 2, "errors": 0}),
    "go": ("ok  \texample.com/a\t0.012s\nFAIL\texample.com/b\t0.010s\nFAIL",
           {"passed": 1, "failed": 1, "errors": 0}),
    "mvn": ("[ERROR] Tests run: 9, Failures: 2, Errors: 1, Skipped: 1\n[INFO] BUILD FAILURE",
            {"passed": 5, "failed": 2, "errors": 1}),
    "cargo": ("test result: FAILED. 4 passed; 1 failed; 0 ignored\ntest result: ok. 3 passed; 0 failed; 0 ignored",
              {"passed": 7, "failed": 1, "errors": 0}),
}


@pytest.mark.parametrize("name", sorted(SAMPLES))
def test_counts_parse_from_every_runners_output(name, tmp_path):
    text, expected = SAMPLES[name]
    assert parse_counts(text) == expected
    # and through a real failing run that prints it
    (tmp_path / "out.txt").write_text(text + "\n")
    run = run_tests(tmp_path, "cat out.txt; exit 1")
    assert run.status == "failed" and run.exit_code == 1
    assert (run.passed, run.failed, run.errors) == (expected["passed"], expected["failed"], expected["errors"])


def test_unknown_output_has_no_counts():
    assert parse_counts("nothing to see") == {"passed": None, "failed": None, "errors": None}


def test_exit_zero_is_passed_with_counts(tmp_path):
    run = run_tests(tmp_path, "echo 'Ran 3 tests in 0.001s'; echo; echo OK")
    assert (run.status, run.exit_code, run.passed, run.failed) == ("passed", 0, 3, 0)
    assert run.command.startswith("echo") and run.note is None and run.duration_s >= 0


def test_a_missing_command_is_not_run_with_a_plain_note(tmp_path):
    run = run_tests(tmp_path, "nonexistent-cmd --flag")
    assert run.status == "not_run" and run.exit_code == 127
    assert "command not found" in run.note and "nonexistent-cmd" in run.tail


def test_a_run_over_the_limit_is_not_run_and_its_group_is_gone(tmp_path):
    pidfile = tmp_path / "pid"
    run = run_tests(tmp_path, f"sleep 30 & echo $! > {pidfile}; sleep 3", timeout_s=1.0)
    assert run.status == "not_run" and run.note == "The tests ran longer than 30 minutes."
    assert run.exit_code is None and run.duration_s < 10
    import os

    pid = int(pidfile.read_text())
    with pytest.raises(ProcessLookupError):
        for _ in range(50):
            os.kill(pid, 0)
            import time

            time.sleep(0.1)
        raise AssertionError("the background child survived")


def test_the_timeout_seam_is_the_module_constant(tmp_path, monkeypatch):
    assert repotests.TEST_TIMEOUT_S == 1800.0
    monkeypatch.setattr(repotests, "TEST_TIMEOUT_S", 1.0)
    assert run_tests(tmp_path, "sleep 3").status == "not_run"


def test_a_stop_request_ends_the_run(tmp_path):
    run = run_tests(tmp_path, "sleep 30", should_stop=lambda: True)
    assert run.status == "not_run" and run.note == "The tests were stopped." and run.duration_s < 10


def test_the_child_env_has_no_claude_token_no_code0_and_no_github_but_ci(tmp_path, monkeypatch):
    for k, v in {"CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat-secret", "CODE0_SESSION_SECRET": "s3", "GH_TOKEN": "x",
                 "GITHUB_TOKEN": "y", "MY_GITHUB_PAT": "z", "ANTHROPIC_API_KEY": "k", "KEEP_ME": "yes",
                 "SNEAKY": "ghs_abcdefgh12345678"}.items():
        monkeypatch.setenv(k, v)
    run = run_tests(tmp_path, "env | sort > env.txt; exit 0")
    names = {ln.split("=", 1)[0] for ln in (tmp_path / "env.txt").read_text().splitlines() if "=" in ln}
    assert run.status == "passed"
    assert names.isdisjoint({"CLAUDE_CODE_OAUTH_TOKEN", "CODE0_SESSION_SECRET", "GH_TOKEN", "GITHUB_TOKEN",
                             "MY_GITHUB_PAT", "ANTHROPIC_API_KEY", "SNEAKY"})
    assert not any(n.startswith("CODE0_") for n in names)
    assert {"CI", "KEEP_ME"} <= names and "CI=1" in (tmp_path / "env.txt").read_text().splitlines()


def test_a_given_env_is_sanitized_too(tmp_path):
    env = {"PATH": "/usr/bin:/bin", "CLAUDE_CODE_OAUTH_TOKEN": "t", "CODE0_X": "1", "OTHER": "o"}
    run_tests(tmp_path, "env > env.txt", env=env)
    names = {ln.split("=", 1)[0] for ln in (tmp_path / "env.txt").read_text().splitlines() if "=" in ln}
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in names and "CODE0_X" not in names and {"OTHER", "CI"} <= names


def test_the_tail_is_bounded_and_redacted(tmp_path):
    cmd = ("for i in $(seq 1 200); do echo \"line $i\"; done; echo 'TOKEN=abc'; "
           "echo 'see https://user:hunter2@example.com/x'; echo 'pushed ghs_abcdefgh12345678'; exit 1")
    run = run_tests(tmp_path, cmd)
    lines = run.tail.splitlines()
    assert len(lines) <= 60 and lines[-3] == "TOKEN=***"
    assert "abc" not in run.tail and "hunter2" not in run.tail and "ghs_" not in run.tail
    assert "https://example.com/x" in run.tail
    big = run_tests(tmp_path, "python3 -c \"print('x' * 20000)\"; exit 1")
    assert len(big.tail) <= 8000 and big.status == "failed"


def test_command_not_found_early_in_the_output_of_a_normal_failure_is_still_failed(tmp_path):
    run = run_tests(tmp_path, "echo 'bash: foo: command not found'; for i in $(seq 1 100); do echo l$i; done; exit 1")
    assert run.status == "failed" and run.exit_code == 1
    late = run_tests(tmp_path, "echo 'bash: foo: command not found'; exit 1")
    assert late.status == "not_run" and "command not found" in late.note


def test_a_huge_output_is_capped_and_the_tail_survives(tmp_path, monkeypatch):
    monkeypatch.setattr(repotests, "OUTPUT_CAP_BYTES", 100_000)
    run = run_tests(tmp_path, "python3 -c \"import sys; sys.stdout.write('x' * 3_000_000 + '\\nRan 3 tests in 1s\\nOK\\n')\"")
    assert run.status == "passed" and (run.passed, run.failed) == (3, 0)
    assert run.tail.splitlines()[-1] == "OK"
