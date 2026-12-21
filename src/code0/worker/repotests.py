"""The repository's own tests (spec/agent.md §4.11 "Test detection"; R3-E ``detect``, R3-F ``run_tests``).

``detect(ws)`` is pure file inspection of the workspace's top level — it never runs anything. First match
wins; ``rule`` names it in plain words (shown to the person next to the command). It never reads
outside ``ws`` and never follows a symlink out of it.

Runs in the worker process: no database imports.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

NO_TEST_RULE = "no test setup found"
NPM_DEFAULT_TEST = 'echo "Error: no test specified" && exit 1'
_READ_MAX = 512 * 1024
_SCAN_MAX = 200               # test files looked at when deciding pytest vs unittest


@dataclass(frozen=True)
class Detected:
    command: str | None
    rule: str


def _read(path: Path) -> str:
    """The text of a regular file inside the workspace ('' when missing, a symlink or unreadable)."""
    try:
        if path.is_symlink() or not path.is_file():
            return ""
        with open(path, "rb") as f:
            return f.read(_READ_MAX).decode("utf-8", "replace")
    except OSError:
        return ""


def _json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(_read(path) or "null")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _has(ws: Path, *names: str) -> bool:
    return any((ws / n).is_file() and not (ws / n).is_symlink() for n in names)


def _scripts_test(ws: Path, name: str) -> str | None:
    scripts = _json(ws / name).get("scripts")
    value = scripts.get("test") if isinstance(scripts, dict) else None
    return value if isinstance(value, str) and value.strip() else None


def _node(ws: Path) -> Detected | None:
    script = _scripts_test(ws, "package.json")
    if script is None or " ".join(script.split()) == " ".join(NPM_DEFAULT_TEST.split()):
        return None
    if _has(ws, "pnpm-lock.yaml"):
        return Detected("pnpm install --frozen-lockfile && pnpm test", "package.json test script (pnpm)")
    if _has(ws, "yarn.lock"):
        return Detected("yarn install --frozen-lockfile && yarn test", "package.json test script (yarn)")
    if _has(ws, "bun.lockb", "bun.lock"):
        return Detected("bun install && bun test", "package.json test script (bun)")
    if _has(ws, "package-lock.json"):
        return Detected("npm ci && npm test", "package.json test script (npm)")
    return Detected("npm install && npm test", "package.json test script (npm)")


def _test_files(ws: Path) -> list[Path]:
    """``test*.py`` files under ``tests/`` / ``test/`` (recursive) and at the top level."""
    out: list[Path] = []
    roots = [(ws / "tests", True), (ws / "test", True), (ws, False)]
    for root, deep in roots:
        if not root.is_dir() or root.is_symlink():
            continue
        for p in sorted(root.rglob("test*.py") if deep else root.glob("test*.py")):
            if p.is_file() and not p.is_symlink():
                out.append(p)
                if len(out) >= _SCAN_MAX:
                    return out
    return out


def _python(ws: Path) -> Detected | None:
    configs = ("pyproject.toml", "setup.cfg", "tox.ini")
    mentioned = _has(ws, "pytest.ini") or any("pytest" in _read(ws / n).lower() for n in configs)
    files = _test_files(ws)
    if not mentioned:
        if not files:
            return None
        texts = [_read(p) for p in files]
        uses_pytest = any(re.search(r"(?m)^\s*(import|from)\s+pytest\b", t) for t in texts)
        if not uses_pytest and any("unittest" in t for t in texts):
            return Detected("python3 -m unittest discover -q", "Python tests that use unittest")
        if not any(p.name.startswith("test_") for p in files):
            return None
    if _has(ws, "uv.lock"):
        return Detected("uv run pytest -q", "Python tests (pytest, uv.lock)")
    if _has(ws, "poetry.lock"):
        return Detected("poetry run pytest -q", "Python tests (pytest, poetry.lock)")
    if _has(ws, "pdm.lock"):
        return Detected("pdm run pytest -q", "Python tests (pytest, pdm.lock)")
    return Detected("python3 -m pytest -q", "Python tests (pytest)")


def detect(ws: Path) -> Detected:
    """The command that runs the repository's tests, with the rule that found it (first match wins)."""
    ws = Path(ws)
    # 1. Makefile with a ``test:`` target; 2. justfile with a ``test`` recipe
    for name in ("Makefile", "makefile", "GNUmakefile"):
        if re.search(r"(?m)^test\s*:(?!=)", _read(ws / name)):
            return Detected("make test", f"{name} has a test target")
    for name in ("justfile", "Justfile", ".justfile"):
        if re.search(r"(?m)^test(?:\s+[^:=\n]*)?:(?!=)", _read(ws / name)):
            return Detected("just test", f"{name} has a test recipe")
    # 3. package.json
    found = _node(ws)
    if found is not None:
        return found
    # 4. Python
    found = _python(ws)
    if found is not None:
        return found
    # 5-8. go, cargo, maven, gradle
    if _has(ws, "go.mod"):
        return Detected("go test ./...", "go.mod")
    if _has(ws, "Cargo.toml"):
        return Detected("cargo test", "Cargo.toml")
    if _has(ws, "pom.xml"):
        return Detected("./mvnw -B test" if _has(ws, "mvnw") else "mvn -B test", "pom.xml")
    if _has(ws, "build.gradle", "build.gradle.kts"):
        return Detected("./gradlew test" if _has(ws, "gradlew") else "gradle test", "build.gradle")
    # 9. Ruby
    if _has(ws, "Gemfile"):
        if (ws / "spec").is_dir():
            return Detected("bundle exec rspec", "Gemfile with a spec/ directory")
        if _has(ws, "Rakefile"):
            return Detected("bundle exec rake test", "Gemfile with a Rakefile")
    # 10. PHP
    if _scripts_test(ws, "composer.json") is not None:
        return Detected("composer test", "composer.json test script")
    # 11. Elixir; 12. .NET
    if _has(ws, "mix.exs"):
        return Detected("mix test", "mix.exs")
    try:
        names = [p.name for p in ws.iterdir() if p.is_file() and not p.is_symlink()]
    except OSError:
        names = []
    if any(n.endswith((".sln", ".csproj")) for n in names):
        return Detected("dotnet test", "a .NET solution or project")
    # 13. none
    return Detected(None, NO_TEST_RULE)


__all__ = ["Detected", "detect", "NO_TEST_RULE"]
