"""The repository's own tests (spec/agent.md §4.11 "Test detection"; R3-E ``detect``, R3-F ``run_tests``).

``detect(ws)`` is pure file inspection of the workspace's top level — it never runs anything. First match
wins; ``rule`` names it in plain words (shown to the person next to the command). It never reads
outside ``ws`` and never follows a symlink out of it.

``run_tests(ws, command)`` (R3-F) runs the command the way the change session's test step does: ``bash -lc``
in the workspace, in its own process group, a 30-minute limit, the CLI's scrubbed environment **without** the
Claude credential (and without anything GitHub) plus ``CI=1``. The result is a ``TestRun``: the exit code, the
duration, the last 60 lines (≤ 8000 chars, ``KEY=VALUE`` words, URL userinfo and token-looking words
redacted) and the counts parsed from the output (pytest, unittest, jest/vitest, go, mvn/gradle, cargo).
The *worker's* run — never the session's claims — decides whether a pull request is ready or a draft.

Runs in the worker process: no database imports.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

from code0.repo.schema import TestRun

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


# ---- running the tests (R3-F) -----------------------------------------------------------------------------

TEST_TIMEOUT_S = 1800.0           # a test seam: a test shortens it
TIMEOUT_NOTE = "The tests ran longer than 30 minutes."
NOT_FOUND_NOTE = "The tests couldn't start: command not found on the build machine."
NOT_EXECUTABLE_NOTE = "The tests couldn't start: the command isn't executable on the build machine."
TAIL_LINES = 60
TAIL_CHARS = 8000
OUTPUT_CAP_BYTES = 5 * 1024 * 1024    # only the last ~5 MB of a run's output is kept in memory
_READ_TAIL_BYTES = 400_000
_DROPPED_ENV = ("CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_API_KEY", "GH_TOKEN", "GH_ENTERPRISE_TOKEN")
_DROPPED_PREFIXES = ("CODE0_", "ANTHROPIC_")


def sanitized_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """The environment of the repository's own commands (tests, the app): ``env`` (default: this process's
    environment run through the CLI's scrub) minus the Claude credential, ``CODE0_*``, ``ANTHROPIC_*`` and
    anything GitHub (names with ``GITHUB``, ``GH_TOKEN``, values that look like a GitHub / Zer0 token), plus
    ``CI=1``."""
    if env is None:
        from code0.claude.cli import _scrubbed

        env = _scrubbed(dict(os.environ))
    out = {}
    for k, v in env.items():
        up = k.upper()
        if up in _DROPPED_ENV or up.startswith(_DROPPED_PREFIXES) or "GITHUB" in up:
            continue
        if _TOKEN_RE.search(str(v)):
            continue
        out[k] = str(v)
    out["CI"] = "1"
    return out


# ``KEY=VALUE`` words, URL userinfo and token-looking words (GitHub / Zer0 / bearer values)
_ASSIGN_RE = re.compile(r"(?:(?<=[\s;&|(])|^)([A-Za-z_][A-Za-z0-9_]*)=(?:\"(?:\\.|[^\"\\])*\"|'[^']*'|[^\s;&|()]*)")
_USERINFO_RE = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/\s@]*@")
_TOKEN_RE = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9_]{8,}|github_pat_[A-Za-z0-9_]{8,}|z0d_[A-Za-z0-9_\-]{4,})")
_BEARER_RE = re.compile(r"(?i)\b(bearer|token)\s+[A-Za-z0-9._~+/=-]{12,}")


def redact_line(line: str) -> str:
    line = _USERINFO_RE.sub(r"\1", line)
    line = _ASSIGN_RE.sub(lambda m: f"{m.group(1)}=***", line)
    line = _TOKEN_RE.sub("***", line)
    return _BEARER_RE.sub(lambda m: f"{m.group(1)} ***", line)


def tail_of(text: str, lines: int = TAIL_LINES, chars: int = TAIL_CHARS) -> str:
    """The last ``lines`` lines (≤ ``chars`` characters, the end kept), redacted."""
    kept = [redact_line(ln.rstrip()) for ln in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    while kept and not kept[-1].strip():
        kept.pop()
    out = "\n".join(kept[-lines:])
    return out if len(out) <= chars else out[-chars:]


def _int(x: str | None) -> int:
    return int(x) if x and x.isdigit() else 0


def parse_counts(text: str) -> dict[str, int | None]:
    """``{passed, failed, errors}`` from a test run's output — the first runner format that matches (cargo,
    maven/gradle, unittest, jest/vitest, go, pytest); all ``None`` when none does."""
    none: dict[str, int | None] = {"passed": None, "failed": None, "errors": None}
    text = text or ""
    cargo = re.findall(r"test result: (?:ok|FAILED)\. (\d+) passed; (\d+) failed", text)
    if cargo:
        return {"passed": sum(int(a) for a, _ in cargo), "failed": sum(int(b) for _, b in cargo), "errors": 0}
    mvn = re.findall(r"Tests run: (\d+), Failures: (\d+)(?:, Errors: (\d+))?(?:, Skipped: (\d+))?", text)
    if mvn:
        run, fail, err, skip = (_int(x) for x in mvn[-1])
        return {"passed": max(0, run - fail - err - skip), "failed": fail, "errors": err}
    ran = re.findall(r"(?m)^Ran (\d+) tests? in ", text)
    if ran:
        total = int(ran[-1])
        tail = text[text.rfind("Ran " + ran[-1]):]
        fail = _int((re.search(r"failures=(\d+)", tail) or [None, None])[1])
        err = _int((re.search(r"errors=(\d+)", tail) or [None, None])[1])
        skip = _int((re.search(r"skipped=(\d+)", tail) or [None, None])[1])
        return {"passed": max(0, total - fail - err - skip), "failed": fail, "errors": err}
    jest = [ln for ln in text.splitlines() if re.match(r"^\s*Tests:?\s+\d", ln)]
    if jest:
        line = jest[-1]
        got = {w: int(n) for n, w in re.findall(r"(\d+) (failed|passed)", line)}
        return {"passed": got.get("passed", 0), "failed": got.get("failed", 0), "errors": 0}
    go_ok = re.findall(r"(?m)^ok\s+\S+", text)
    go_fail = re.findall(r"(?m)^FAIL\s+\S+", text)
    if go_ok or go_fail:
        return {"passed": len(go_ok), "failed": len(go_fail), "errors": 0}
    py = [ln for ln in text.splitlines()
          if re.search(r"\b\d+ (?:passed|failed|errors?)\b", ln) and re.search(r"\bin \d", ln)]
    if py:
        got: dict[str, int] = {}
        for n, w in re.findall(r"(\d+) (passed|failed|errors?)\b", py[-1]):
            got["errors" if w.startswith("error") else w] = int(n)
        return {"passed": got.get("passed", 0), "failed": got.get("failed", 0), "errors": got.get("errors", 0)}
    return none


def _group_kill(proc: subprocess.Popen) -> None:
    from code0.worker.screens import _kill_group

    _kill_group(proc)


def _drain(stream, buf: bytearray) -> None:
    """Read a run's output to the end, keeping only the last ``OUTPUT_CAP_BYTES`` (the head is dropped)."""
    try:
        while True:
            chunk = stream.read1(65536) if hasattr(stream, "read1") else stream.read(65536)
            if not chunk:
                return
            buf += chunk
            if len(buf) > 2 * OUTPUT_CAP_BYTES:
                del buf[:len(buf) - OUTPUT_CAP_BYTES]
    except (OSError, ValueError):
        return


def run_tests(ws: Path, command: str, *, env: Mapping[str, str] | None = None,
              timeout_s: float | None = None, should_stop: Callable[[], bool] | None = None) -> TestRun:
    """Run ``command`` (``bash -lc``) in ``ws`` and describe what happened (module doc). Never raises.
    ``should_stop`` is polled every second: true ends the run at once (``not_run``, "The tests were stopped.")."""
    ws = Path(ws)
    limit = TEST_TIMEOUT_S if timeout_s is None else timeout_s
    started = time.monotonic()
    buf = bytearray()
    reader: threading.Thread | None = None
    proc: subprocess.Popen | None = None
    timed_out = stopped = False
    try:
        try:
            proc = subprocess.Popen(["bash", "-lc", command], cwd=ws, env=sanitized_env(env),
                                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    start_new_session=True)
        except OSError as e:
            return TestRun(command=command, status="not_run", note=f"The tests couldn't start: {e.strerror or e}.")
        reader = threading.Thread(target=_drain, args=(proc.stdout, buf), daemon=True)
        reader.start()
        deadline = started + limit
        try:
            while True:
                left = deadline - time.monotonic()
                try:
                    proc.wait(timeout=max(0.0, min(1.0, left)))
                    break
                except subprocess.TimeoutExpired:
                    if left <= 1.0:
                        timed_out = True
                        break
                    if should_stop is not None and should_stop():
                        stopped = True
                        break
        finally:
            _group_kill(proc)       # also anything the tests left running
        duration = round(time.monotonic() - started, 1)
        reader.join(timeout=5)
        text = bytes(buf[-_READ_TAIL_BYTES:]).decode("utf-8", "replace")
    finally:
        if proc is not None and proc.stdout is not None:
            proc.stdout.close()
    code = proc.returncode if proc is not None and not (timed_out or stopped) else None
    tail = tail_of(text)
    counts = parse_counts(text)
    base: dict[str, Any] = dict(command=command, exit_code=code, duration_s=duration, tail=tail, **counts)
    if stopped:
        return TestRun(status="not_run", note="The tests were stopped.", **base)
    if timed_out:
        return TestRun(status="not_run", note=TIMEOUT_NOTE, **base)
    if code == 0:
        return TestRun(status="passed", **base)
    if code in (126, 127) or "command not found" in tail:
        note = NOT_EXECUTABLE_NOTE if code == 126 and "command not found" not in tail else NOT_FOUND_NOTE
        return TestRun(status="not_run", note=note, **base)
    return TestRun(status="failed", **base)


__all__ = ["Detected", "detect", "NO_TEST_RULE", "run_tests", "parse_counts", "tail_of", "sanitized_env"]
