"""R3-E required test 6 — ``repotests.detect``: one case per rule 1–13 of spec/agent.md §4.11 (first match
wins), each with its exact command; pure file inspection of a temp directory."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from code0.worker.repotests import NO_TEST_RULE, detect

FIXTURE = Path(__file__).resolve().parents[2] / "fixtures" / "repo_pyapp"


def make(tmp_path: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
    return tmp_path


def cmd(tmp_path, files):
    return detect(make(tmp_path, files)).command


def pkg(test: str | None = "jest", **extra) -> str:
    data = {"name": "x", **extra}
    if test is not None:
        data["scripts"] = {"test": test}
    return json.dumps(data)


# 1 / 2 ----------------------------------------------------------------------------------------------------


def test_rule_1_makefile_with_a_test_target(tmp_path):
    d = detect(make(tmp_path, {"Makefile": "build:\n\tcc x.c\n\ntest: build\n\t./run\n"}))
    assert d.command == "make test" and "Makefile" in d.rule


def test_rule_1_a_makefile_without_a_test_target_falls_through(tmp_path):
    files = {"Makefile": ".PHONY: test\nbuild:\n\tcc x.c\nmy-test:\n\ttrue\n# test: nope\n", "go.mod": "module x\n"}
    assert cmd(tmp_path, files) == "go test ./..."


def test_rule_1_wins_over_everything_below(tmp_path):
    assert cmd(tmp_path, {"Makefile": "test:\n\ttrue\n", "package.json": pkg(), "go.mod": "m"}) == "make test"


def test_rule_2_justfile_with_a_test_recipe(tmp_path):
    d = detect(make(tmp_path, {"justfile": "default:\n  just --list\n\ntest *args:\n  cargo test {{args}}\n"}))
    assert d.command == "just test" and "justfile" in d.rule
    other = tmp_path / "o"
    other.mkdir()
    assert cmd(other, {"justfile": "testing:\n  true\n", "Cargo.toml": "[package]\n"}) == "cargo test"


# 3 --------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("lock,expected", [
    ("pnpm-lock.yaml", "pnpm install --frozen-lockfile && pnpm test"),
    ("yarn.lock", "yarn install --frozen-lockfile && yarn test"),
    ("bun.lockb", "bun install && bun test"),
    ("bun.lock", "bun install && bun test"),
    ("package-lock.json", "npm ci && npm test"),
    (None, "npm install && npm test"),
])
def test_rule_3_package_json_test_script_by_lockfile(tmp_path, lock, expected):
    files = {"package.json": pkg("vitest run")}
    if lock:
        files[lock] = ""
    assert cmd(tmp_path, files) == expected


def test_rule_3_npms_default_test_script_falls_through(tmp_path):
    default = 'echo "Error: no test specified" && exit 1'
    assert cmd(tmp_path, {"package.json": pkg(default), "package-lock.json": "{}"}) is None


def test_rule_3_no_scripts_or_broken_json_falls_through(tmp_path):
    assert cmd(tmp_path, {"package.json": pkg(None)}) is None
    other = tmp_path / "b"
    other.mkdir()
    assert cmd(other, {"package.json": "{not json", "go.mod": "m"}) == "go test ./..."


def test_rule_3_beats_python_and_a_pnpm_lock_beats_a_yarn_lock(tmp_path):
    files = {"package.json": pkg(), "pnpm-lock.yaml": "", "yarn.lock": "", "pyproject.toml": "pytest"}
    assert cmd(tmp_path, files) == "pnpm install --frozen-lockfile && pnpm test"


# 4 --------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("lock,expected", [
    ("uv.lock", "uv run pytest -q"), ("poetry.lock", "poetry run pytest -q"), ("pdm.lock", "pdm run pytest -q"),
    (None, "python3 -m pytest -q")])
def test_rule_4_pytest_by_lockfile(tmp_path, lock, expected):
    files = {"pyproject.toml": "[tool.pytest.ini_options]\ntestpaths = ['tests']\n"}
    if lock:
        files[lock] = ""
    assert cmd(tmp_path, files) == expected


def test_rule_4_uv_lock_wins_over_poetry_lock(tmp_path):
    assert cmd(tmp_path, {"pyproject.toml": "pytest", "uv.lock": "", "poetry.lock": ""}) == "uv run pytest -q"


@pytest.mark.parametrize("config", ["setup.cfg", "tox.ini", "pytest.ini"])
def test_rule_4_other_pytest_configs(tmp_path, config):
    assert cmd(tmp_path, {config: "[pytest]\naddopts = -q\n" if config != "tox.ini" else "[testenv]\ncommands = pytest\n"}
               ) == "python3 -m pytest -q"


def test_rule_4_a_tests_dir_with_test_files_means_pytest(tmp_path):
    assert cmd(tmp_path, {"tests/test_a.py": "import pytest\n\ndef test_a():\n    pass\n"}) == "python3 -m pytest -q"
    other = tmp_path / "o"
    other.mkdir()
    assert cmd(other, {"test/test_b.py": "def test_b():\n    pass\n", "uv.lock": ""}) == "uv run pytest -q"


def test_rule_4_a_unittest_only_repo_uses_unittest_discover(tmp_path):
    files = {"tests/test_a.py": "import unittest\n\nclass T(unittest.TestCase):\n    def test_a(self):\n        pass\n"}
    d = detect(make(tmp_path, files))
    assert d.command == "python3 -m unittest discover -q" and "unittest" in d.rule
    other = tmp_path / "o"
    other.mkdir()          # a pytest mention in the config turns the same tests into a pytest repo
    assert cmd(other, {**files, "pyproject.toml": "[tool.pytest.ini_options]\n"}) == "python3 -m pytest -q"


def test_rule_4_python_files_that_are_not_tests_do_not_count(tmp_path):
    assert cmd(tmp_path, {"app.py": "x = 1\n", "tests/helpers.py": "y = 2\n"}) is None


def test_the_fixture_repo_runs_uv_pytest():
    d = detect(FIXTURE)
    assert d.command == "uv run pytest -q" and d.rule


# 5 – 12 ---------------------------------------------------------------------------------------------------


def test_rule_5_go(tmp_path):
    assert cmd(tmp_path, {"go.mod": "module x\n"}) == "go test ./..."


def test_rule_6_cargo(tmp_path):
    assert cmd(tmp_path, {"Cargo.toml": "[package]\nname='x'\n"}) == "cargo test"


@pytest.mark.parametrize("files,expected", [
    ({"pom.xml": "<project/>", "mvnw": "#!/bin/sh"}, "./mvnw -B test"),
    ({"pom.xml": "<project/>"}, "mvn -B test")])
def test_rule_7_maven_wrapper_or_not(tmp_path, files, expected):
    assert cmd(tmp_path, files) == expected


@pytest.mark.parametrize("files,expected", [
    ({"build.gradle": "", "gradlew": ""}, "./gradlew test"), ({"build.gradle.kts": ""}, "gradle test"),
    ({"build.gradle": ""}, "gradle test")])
def test_rule_8_gradle_wrapper_or_not(tmp_path, files, expected):
    assert cmd(tmp_path, files) == expected


def test_rule_9_gemfile_with_spec_or_rakefile(tmp_path):
    assert cmd(tmp_path, {"Gemfile": "source 'x'", "spec/a_spec.rb": ""}) == "bundle exec rspec"
    a = tmp_path / "a"
    a.mkdir()
    assert cmd(a, {"Gemfile": "source 'x'", "Rakefile": ""}) == "bundle exec rake test"
    b = tmp_path / "b"
    b.mkdir()
    assert cmd(b, {"Gemfile": "source 'x'", "Rakefile": "", "spec/a_spec.rb": ""}) == "bundle exec rspec"
    c = tmp_path / "c"
    c.mkdir()
    assert cmd(c, {"Gemfile": "source 'x'"}) is None


def test_rule_10_composer_needs_a_test_script(tmp_path):
    assert cmd(tmp_path, {"composer.json": json.dumps({"scripts": {"test": "phpunit"}})}) == "composer test"
    other = tmp_path / "o"
    other.mkdir()
    assert cmd(other, {"composer.json": json.dumps({"name": "x"})}) is None


def test_rule_11_mix(tmp_path):
    assert cmd(tmp_path, {"mix.exs": "defmodule X do end"}) == "mix test"


@pytest.mark.parametrize("name", ["App.sln", "src.csproj"])
def test_rule_12_dotnet(tmp_path, name):
    assert cmd(tmp_path, {name: "<Project/>"}) == "dotnet test"


# 13 -------------------------------------------------------------------------------------------------------


def test_rule_13_no_test_setup_found(tmp_path):
    d = detect(make(tmp_path, {"README.md": "# hi\n", "src/main.c": "int main(){}"}))
    assert d.command is None and d.rule == "no test setup found" == NO_TEST_RULE


def test_an_empty_or_missing_directory_has_no_tests(tmp_path):
    assert detect(tmp_path).command is None
    assert detect(tmp_path / "missing").command is None


def test_symlinks_out_of_the_workspace_are_not_followed(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "Makefile").write_text("test:\n\ttrue\n")
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "Makefile").symlink_to(outside / "Makefile")
    assert detect(ws).command is None
