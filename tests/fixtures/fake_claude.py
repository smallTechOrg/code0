#!/usr/bin/env python3
"""Fake ``claude`` CLI for tests (spec/architecture.md → Conventions → Tests).

Use: ``CODE0_CLAUDE_BIN="<sys.executable> tests/fixtures/fake_claude.py"``.

Env:
- ``FAKE_CLAUDE_SCENARIO`` — what to answer:
  * a ``.json`` file. With ``--output-format json`` it is wrapped in a result envelope whose
    ``result`` is the JSON text of the file. Special keys: ``{"_envelope": {...}}`` prints that
    envelope verbatim; ``{"_result_text": "..."}`` uses the string as ``result`` (e.g. invalid JSON);
    ``{"_exit": n, "_stderr": "..."}`` exits with ``n`` after writing ``_stderr``.
  * a directory: picks the first existing of ``call_<k>.json`` (k = 1-based call number, counted
    from ``FAKE_CLAUDE_RECORD`` lines), ``round_<n>.json`` (n from "This is round N" in the prompt),
    ``brief.json`` (``brief.json`` first when the prompt says "reply with the brief now" — the
    last intake round or "Just build it"). With ``--output-format stream-json`` a directory picks
    ``call_<k>.jsonl`` then ``build.jsonl``, so ONE directory can drive intake rounds and the build
    (slice 1C; e.g. ``tests/fixtures/intake/e2e/`` + a ``build.jsonl``).
    A ``.json`` reply may carry ``"_sleep": s`` (seconds to wait before replying).
  * a ``.jsonl`` stream: each line is printed verbatim (``{{session_id}}`` replaced), with
    directives ``{"_sleep": s}``, ``{"_exit": n}``, ``{"_stderr": "text"}`` and
    ``{"_ask_user": {...tool input...}}`` — the last starts server ``code0`` from ``--mcp-config``,
    calls the real ``ask_user`` tool over MCP stdio and prints matching ``tool_use``/``tool_result``.
    Workspace directives (slice 1B — act on the cwd for real, then print matching
    ``tool_use``/``tool_result`` lines): ``{"_write": {"file_path": "rel", "content": "…"}}``
    (a ``Write``), ``{"_copy_fixture": "dir"}`` (copies a directory's files into the cwd, path
    relative to the scenario file, else to ``tests/fixtures``; no lines printed) and ``{"_commit": "message"}`` (a ``Bash``
    ``git add -A && git commit -m …`` with git's real output). ``{{now+N}}`` in a line becomes the
    epoch second N seconds from now.
  * a directory also matches ``call_<k>.jsonl`` (stream scenarios that differ per call).
  * Round 2 R4 (code questions), a directory in JSON mode: a prompt starting ``code0 CODE QUESTION`` picks
    ``ask.json`` — usually ``{"_envelope": {...}}``, the ``--output-format json`` envelope printed verbatim. In its
    text ``{{env:NAME}}`` becomes the value of that environment variable of the CLI (a leak scenario echoes the
    session's token) and ``{{now+N}}`` the epoch second N seconds from now. ``FAKE_CLAUDE_SLEEP_S`` makes any call
    wait that many seconds before replying (a slow or never-answering CLI).
  * Round 2 R3 (repo changes), a directory in stream mode picks by the prompt: ``code0 REPO PLAN`` →
    ``repo_plan_<k>.jsonl`` (k = 1 + the earlier ``code0 REPO PLAN`` calls in ``FAKE_CLAUDE_RECORD``) then
    ``repo_plan.jsonl``; ``code0 could not use your plan`` (the plan-repair prompt) →
    ``repo_plan_repair.jsonl``; ``code0 REPO CHANGE`` → ``repo_change.jsonl``; ``code0 ran the
    repository's tests`` (the failed-tests prompt) → ``repo_fix_<k>.jsonl`` then ``repo_fix.jsonl``.
- ``FAKE_CLAUDE_SCENARIO_RESUME`` — used instead when ``--resume <id>`` is passed.
- ``FAKE_CLAUDE_RECORD=<file>`` — appends ``{"argv": [...], "stdin": "..."}`` per call.
- ``CLAUDE_CONFIG_DIR`` (slice 2C) — when set, stream mode keeps a session transcript like the real CLI:
  every printed line is appended to ``$CLAUDE_CONFIG_DIR/projects/<encoded cwd>/<session_id>.jsonl``
  (encoded = realpath with every non-alphanumeric char → ``-``), plus a sub-agent file under
  ``<session_id>/subagents/``. With ``--resume <id>`` that transcript must already exist for the cwd,
  else it exits 1 with "No conversation found with session ID: <id>" (no ``init``), like the CLI.
- No scenario: replies ``OK`` (json) or init + success result (stream-json).
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
import time
from pathlib import Path

SESSION_ID = "fake-session-0001"


def _opt(argv: list[str], name: str) -> str | None:
    if name in argv:
        i = argv.index(name)
        if i + 1 < len(argv):
            return argv[i + 1]
    return None


_TRANSCRIPT: Path | None = None


def _transcript_path(session_id: str) -> Path | None:
    config = os.environ.get("CLAUDE_CONFIG_DIR")
    if not config:
        return None
    encoded = re.sub(r"[^A-Za-z0-9]", "-", os.path.realpath(os.getcwd()))
    return Path(config) / "projects" / encoded / f"{session_id}.jsonl"


def _out(text: str) -> None:
    sys.stdout.write(text + "\n")
    sys.stdout.flush()
    if _TRANSCRIPT is not None:
        with open(_TRANSCRIPT, "a", encoding="utf-8") as f:
            f.write(text + "\n")


def _emit(obj: dict) -> None:
    _out(json.dumps(obj))


def _envelope(result: str, is_error: bool = False) -> dict:
    return {"type": "result", "subtype": "success" if not is_error else "error_during_execution",
            "is_error": is_error, "duration_ms": 5, "num_turns": 1, "result": result,
            "session_id": SESSION_ID, "total_cost_usd": 0.0}


def _record(argv: list[str], prompt: str) -> int:
    """Append the call; return its 1-based index."""
    path = os.environ.get("FAKE_CLAUDE_RECORD")
    if not path:
        return 1
    p = Path(path)
    count = len(p.read_text().splitlines()) if p.exists() else 0
    with open(p, "a", encoding="utf-8") as f:
        cwd = Path.cwd()
        f.write(json.dumps({"argv": argv, "stdin": prompt, "cwd": str(cwd), "cwd_has_git": (cwd / ".git").exists(),
                            "cwd_files": sorted(str(q.relative_to(cwd)) for q in cwd.rglob("*") if q.is_file())[:200],
                            "env_names": sorted(os.environ)}) + "\n")
    return count + 1


# Match only the intake prompt's own fixed RULES lines (line-anchored), never person-typed text: the
# idea / "Other" answers are whitespace-collapsed inside <user_text> tags on a line of their own.
_LAST_ROUND_RE = re.compile(  # "- " + code0.intake.schema.MUST_BRIEF_LAST
    r"^- This is the last allowed round: reply with the brief now\.$", re.M)
_ROUND_RE = re.compile(r"^- This is round (\d+)\. Ask at least", re.M)


# Round 2 R3 (repo changes): the prompts the repo sessions start with (spec/agent.md §4.11)
_REPO_PLAN, _REPO_CHANGE = "code0 REPO PLAN", "code0 REPO CHANGE"
_REPO_FIX = "code0 ran the repository's tests"
_REPO_PLAN_REPAIR = "code0 could not use your plan"


def _earlier_calls(prefix: str) -> int:
    """How many calls BEFORE this one (the last ``FAKE_CLAUDE_RECORD`` line is this call) had a prompt
    starting with ``prefix``."""
    path = os.environ.get("FAKE_CLAUDE_RECORD")
    if not path or not Path(path).exists():
        return 0
    lines = Path(path).read_text().splitlines()[:-1]
    n = 0
    for line in lines:
        try:
            if str(json.loads(line).get("stdin", "")).startswith(prefix):
                n += 1
        except ValueError:
            continue
    return n


def _pick_repo(d: Path, prompt: str) -> Path | None:
    """Repo sessions pick by what the prompt says: ``code0 REPO PLAN`` → ``repo_plan_<k>.jsonl`` (k = 1 +
    the earlier plan calls) then ``repo_plan.jsonl``; the repair prompt → ``repo_plan_repair.jsonl``;
    ``code0 REPO CHANGE`` → ``repo_change.jsonl``; the failed-tests prompt → ``repo_fix_<k>.jsonl`` then
    ``repo_fix.jsonl``."""
    if prompt.startswith(_REPO_PLAN):
        names = [f"repo_plan_{1 + _earlier_calls(_REPO_PLAN)}.jsonl", "repo_plan.jsonl"]
    elif prompt.startswith(_REPO_PLAN_REPAIR):
        names = ["repo_plan_repair.jsonl"]
    elif prompt.startswith(_REPO_CHANGE):
        names = ["repo_change.jsonl"]
    elif prompt.startswith(_REPO_FIX):
        names = [f"repo_fix_{1 + _earlier_calls(_REPO_FIX)}.jsonl", "repo_fix.jsonl"]
    else:
        return None
    return next((d / n for n in names if (d / n).is_file()), None)


_ASK = "code0 CODE QUESTION"
_ENV_RE = re.compile(r"\{\{env:([A-Za-z_][A-Za-z0-9_]*)\}\}")


def _subst(text: str) -> str:
    """``{{now+N}}`` and ``{{env:NAME}}`` (JSON-escaped) in a scenario file's text."""
    text = _NOW_RE.sub(lambda m: str(int(time.time()) + int(m.group(1))), text)
    return _ENV_RE.sub(lambda m: json.dumps(os.environ.get(m.group(1), ""))[1:-1], text)


def _pick_from_dir(d: Path, call_no: int, prompt: str, fmt: str = "json") -> Path | None:
    if fmt != "stream-json" and prompt.startswith(_ASK):       # Round 2 R4: a code question
        return d / "ask.json" if (d / "ask.json").is_file() else None
    candidates = [d / f"call_{call_no}.json", d / f"call_{call_no}.jsonl"]
    if fmt == "stream-json":  # build sessions in a mixed intake+build scenario dir (slice 1C/1F)
        repo = _pick_repo(d, prompt)
        if repo is not None:
            return repo
        candidates.append(d / "build.jsonl")
        return next((c for c in candidates if c.is_file()), None)
    if _LAST_ROUND_RE.search(prompt):  # last allowed round / "Just build it": the brief, if the dir has one
        candidates.append(d / "brief.json")
    m = _ROUND_RE.search(prompt)
    if m:
        candidates.append(d / f"round_{m.group(1)}.json")
    candidates.append(d / "brief.json")
    return next((c for c in candidates if c.is_file()), None)


def _json_mode(path: Path | None) -> int:
    if path is None:
        _emit(_envelope("OK"))
        return 0
    data = json.loads(_subst(path.read_text()))
    if isinstance(data, dict) and "_sleep" in data:
        time.sleep(float(data.pop("_sleep")))
    if isinstance(data, dict) and "_exit" in data:
        if data.get("_stderr"):
            sys.stderr.write(data["_stderr"] + "\n")
        return int(data["_exit"])
    if isinstance(data, dict) and "_envelope" in data:
        _emit(data["_envelope"])
        return 0
    if isinstance(data, dict) and "_result_text" in data:
        _emit(_envelope(data["_result_text"]))
        return 0
    _emit(_envelope(json.dumps(data)))
    return 0


def _load_mcp_config(value: str | None) -> dict:
    if not value:
        raise SystemExit("fake_claude: _ask_user needs --mcp-config")
    text = value if value.lstrip().startswith("{") else Path(value).read_text()
    return json.loads(text)


async def _call_ask_user(server: dict, tool_input: dict) -> tuple[str, bool]:
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    env = dict(os.environ)
    env.update(server.get("env") or {})
    params = StdioServerParameters(command=server["command"], args=server.get("args") or [], env=env)
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            result = await session.call_tool("ask_user", tool_input)
    text = "".join(getattr(c, "text", "") for c in (result.content or []))
    return text, bool(result.is_error)


_NOW_RE = re.compile(r"\{\{now\+(\d+)\}\}")


def _now_plus(raw: str) -> str:
    return _NOW_RE.sub(lambda m: str(int(time.time()) + int(m.group(1))), raw)


def _tool_pair(tid: str, name: str, tool_input: dict, text: str, is_error: bool = False) -> None:
    _emit({"type": "assistant", "parent_tool_use_id": None, "session_id": SESSION_ID,
           "message": {"role": "assistant", "content": [
               {"type": "tool_use", "id": tid, "name": name, "input": tool_input}]}})
    _emit({"type": "user", "parent_tool_use_id": None, "session_id": SESSION_ID,
           "message": {"role": "user", "content": [
               {"type": "tool_result", "tool_use_id": tid, "is_error": is_error,
                "content": [{"type": "text", "text": text}]}]}})


def _copy_fixture(src: Path) -> None:
    import shutil

    skip = shutil.ignore_patterns(".venv", "data", "__pycache__", ".git")
    shutil.copytree(src, Path.cwd(), dirs_exist_ok=True, ignore=skip)


def _commit(message: str) -> tuple[str, bool]:
    import subprocess

    out = []
    for args in (["git", "add", "-A"], ["git", "commit", "-m", message]):
        r = subprocess.run(args, capture_output=True, text=True)
        out.append(r.stdout + r.stderr)
        if r.returncode != 0:
            return "".join(out), True
    return "".join(out), False


def _stream_mode(path: Path | None, argv: list[str]) -> int:
    if path is None:
        _emit({"type": "system", "subtype": "init", "session_id": SESSION_ID, "model": "fake",
               "tools": [], "mcp_servers": [], "slash_commands": [], "plugins": []})
        _emit(_envelope("OK"))
        return 0
    tool_n = 0
    for raw in path.read_text().splitlines():
        if not raw.strip():
            continue
        raw = _now_plus(raw)
        try:
            obj = json.loads(raw)
        except ValueError:
            obj = None
        if not isinstance(obj, dict):  # non-JSON / non-object lines pass through verbatim
            _out(raw)
        elif "_sleep" in obj:
            time.sleep(float(obj["_sleep"]))
        elif "_exit" in obj:
            return int(obj["_exit"])
        elif "_stderr" in obj:
            sys.stderr.write(str(obj["_stderr"]) + "\n")
            sys.stderr.flush()
        elif "_write" in obj:
            tool_n += 1
            spec = obj["_write"]
            target = Path.cwd() / spec["file_path"]
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(spec.get("content", ""))
            _tool_pair(f"toolu_fake_{tool_n:04d}", "Write",
                       {"file_path": str(target), "content": spec.get("content", "")},
                       f"File created successfully at: {target}")
        elif "_copy_fixture" in obj:
            rel = obj["_copy_fixture"]
            src = path.parent / rel
            _copy_fixture((src if src.is_dir() else Path(__file__).resolve().parent / rel).resolve())
        elif "_commit" in obj:
            tool_n += 1
            text, is_error = _commit(str(obj["_commit"]))
            _tool_pair(f"toolu_fake_{tool_n:04d}", "Bash",
                       {"command": f"git add -A && git commit -m {json.dumps(obj['_commit'])}",
                        "description": "Commit"}, text, is_error)
        elif "_ask_user" in obj:
            tool_n += 1
            tid = f"toolu_fake_{tool_n:04d}"
            tool_input = obj["_ask_user"]
            _emit({"type": "assistant", "parent_tool_use_id": None, "session_id": SESSION_ID,
                   "message": {"role": "assistant", "content": [
                       {"type": "tool_use", "id": tid, "name": "mcp__code0__ask_user",
                        "input": tool_input}]}})
            config = _load_mcp_config(_opt(argv, "--mcp-config"))
            text, is_error = asyncio.run(_call_ask_user(config["mcpServers"]["code0"], tool_input))
            _emit({"type": "user", "parent_tool_use_id": None, "session_id": SESSION_ID,
                   "message": {"role": "user", "content": [
                       {"type": "tool_result", "tool_use_id": tid, "is_error": is_error,
                        "content": [{"type": "text", "text": text}]}]}})
        else:
            _out(raw.replace("{{session_id}}", SESSION_ID))
    return 0


def main() -> int:
    argv = sys.argv[1:]
    prompt = "" if sys.stdin.isatty() else sys.stdin.read()
    call_no = _record(argv, prompt)
    if os.environ.get("FAKE_CLAUDE_SLEEP_S"):
        time.sleep(float(os.environ["FAKE_CLAUDE_SLEEP_S"]))
    scenario = os.environ.get("FAKE_CLAUDE_SCENARIO")
    if "--resume" in argv and os.environ.get("FAKE_CLAUDE_SCENARIO_RESUME"):
        scenario = os.environ["FAKE_CLAUDE_SCENARIO_RESUME"]
    path: Path | None = None
    if scenario:
        p = Path(scenario)
        if p.is_dir():
            path = _pick_from_dir(p, call_no, prompt, _opt(argv, "--output-format") or "text")
            if path is None:
                sys.stderr.write(f"fake_claude: no reply file in {p} for call {call_no}\n")
                return 3
        elif p.is_file():
            path = p
        else:
            sys.stderr.write(f"fake_claude: scenario not found: {p}\n")
            return 3
    fmt = _opt(argv, "--output-format") or "text"
    if fmt == "stream-json" or (path is not None and path.suffix == ".jsonl"):
        global _TRANSCRIPT
        resume = _opt(argv, "--resume")
        _TRANSCRIPT = _transcript_path(resume or SESSION_ID)
        if _TRANSCRIPT is not None:
            if resume and not _TRANSCRIPT.is_file():
                sys.stderr.write(f"No conversation found with session ID: {resume}\n")
                return 1
            _TRANSCRIPT.parent.mkdir(parents=True, exist_ok=True)
            sub = _TRANSCRIPT.parent / _TRANSCRIPT.stem / "subagents"
            sub.mkdir(parents=True, exist_ok=True)
            with open(sub / "agent-fake.jsonl", "a", encoding="utf-8") as f:
                f.write(json.dumps({"call": call_no}) + "\n")
        return _stream_mode(path, argv)
    return _json_mode(path)


if __name__ == "__main__":
    sys.exit(main())
