"""Deterministic highlight extraction from the CLI stream (spec/agent.md §6) — pure, no LLM calls.

``Extractor.feed(event) -> list[Highlight]`` applies the fixed rule table to one parsed stream event.
Rules apply to every ``assistant``/``user`` message, including sub-agent messages (those carrying a
non-null ``parent_tool_use_id``). ``tool_progress`` events also carry ``parent_tool_use_id`` (= the
blocking tool's own id, spike result §9) — they are not messages and produce nothing.

Rule → highlight (titles are plain language, ≤ 120 chars):

1  ``system/init`` (first)       stage build_started "Build started"
1b ``system/init`` (later)       resumed "Resumed…" (title from ``resume_reason``)
2  Task/Agent ~spec-writer       stage spec "Writing the spec"
3  … ~project-builder            stage phase "Building phase N"
4  … ~code-generator + scaffold  stage scaffold "Building the skeleton"
5  … ~code-generator             subagent "Slice k: <description>"
6  … ~qa-auditor                 stage gate "Checking quality" (once per phase) + subagent "Review: …"
7  any other Task/Agent          subagent "<type>: <description>"
8/9 gate Bash → tool_result      gate_pass / gate_fail ("Tests: 23 passed", "Migrations applied", …)
10/11 git commit → tool_result   commit "Committed: <message>"
12 TodoWrite                     progress "k of n steps done" (only when k changes)
13 Write/Edit spec/roadmap.md    stage spec "Spec written" (first time)
14 Write code0.json              note "Run manifest written" (first time)
15 mcp__code0__ask_user          nothing (the server writes ``needs_you``)
17 result success                stage verify "Agent finished (N turns, 1h 12m) — checking the demo"

Rule 16 (usage-limit ``paused``) and rule 18 (``failed``) are written by the worker
(``worker/session.py``) when it acts on the outcome, so each appears exactly once per occurrence.
A result that carries a usage-limit/transient signal or ``CODE0_BLOCKED`` gets no ``verify`` stage.
Everything else (text, thinking, Read/Glob/Grep, other Bash) produces nothing — raw log only.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from code0.claude import limits
from code0.events import clip_title

GATE_RE = re.compile(r"(?i)\b(pytest|alembic (upgrade|current)|playwright|ruff check|mypy)\b")
FAIL_COUNT_RE = re.compile(r"\b\d+ (failed|errors?)\b")
COMMIT_RE = re.compile(r"\bgit commit\b")
COMMIT_OUT_RE = re.compile(r"^\[[^\]\s]+(?: \([^)]*\))? [0-9a-f]{5,40}\] (.+)$", re.M)
COMMIT_SHA_RE = re.compile(r"^\[[^\]\s]+(?: \([^)]*\))? ([0-9a-f]{5,40})\] ", re.M)
COMMIT_MSG_RE = re.compile(r"""-m\s+(?:"((?:[^"\\]|\\.)*)"|'([^']*)')""", re.S)
PHASE_RE = re.compile(r"[Pp]hase\s*(\d+)")
SCAFFOLD_RE = re.compile(r"(?i)scaffold")
COUNT_RE = re.compile(r"\b(\d+) (passed|failed|errors?|skipped|xfailed|xpassed)\b")
TASK_TOOLS = frozenset({"Task", "Agent"})
ASK_TOOL = "mcp__code0__ask_user"


@dataclass(frozen=True)
class Highlight:
    kind: str
    title: str
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass
class ExtractorState:
    started: bool = False
    session_id: str | None = None
    pending_gates: dict[str, str] = field(default_factory=dict)     # tool_use id → command
    pending_commits: dict[str, str] = field(default_factory=dict)   # tool_use id → command
    slices: int = 0
    phase: int = 0
    gate_phase: int | None = None
    todo_done: int | None = None
    stage: str | None = None
    milestones: set[str] = field(default_factory=set)


def agent_matches(subagent_type: str, role: str) -> bool:
    """``zero-shot-harness:spec-writer`` and ``spec-writer`` both match ``spec-writer``."""
    name = (subagent_type or "").strip()
    return name == role or name.endswith(":" + role)


def format_duration(ms: int | float | None) -> str:
    seconds = int((ms or 0) / 1000)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m}m"
    if m:
        return f"{m}m"
    return f"{s}s"


def tool_result_text(block: dict[str, Any]) -> str:
    content = block.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(c.get("text", "") for c in content
                         if isinstance(c, dict) and c.get("type") == "text")
    return ""


def _short(text: str, limit: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def gate_title(command: str, text: str, passed: bool) -> tuple[str, dict[str, Any]]:
    """Title from the test summary line (rule 9)."""
    counts: dict[str, int] = {}
    for n, word in COUNT_RE.findall(text or ""):
        key = "errors" if word.startswith("error") else word
        counts[key] = int(n)  # the last summary line wins
    detail = {k: counts[k] for k in ("passed", "failed", "errors") if k in counts}
    is_tests = re.search(r"(?i)\b(pytest|playwright)\b", command) is not None
    if is_tests and counts:
        if passed:
            return f"Tests: {counts.get('passed', 0)} passed", detail
        parts = [f"{counts[k]} {'error' if k == 'errors' and counts[k] == 1 else k}"
                 for k in ("failed", "errors", "passed") if k in counts]
        return "Tests failed: " + ", ".join(parts), detail
    if re.search(r"(?i)\balembic upgrade\b", command) and passed:
        return "Migrations applied", detail
    word = "passed" if passed else "failed"
    return f"Check {word}: {_short(command, 60)}", detail


def commit_message(command: str, output: str) -> tuple[str, str | None]:
    """(message ≤ 100, short sha) from the ``[main abc1234] msg`` output line or ``-m "…"``."""
    m = COMMIT_OUT_RE.search(output or "")
    sha_m = COMMIT_SHA_RE.search(output or "")
    sha = sha_m.group(1)[:7] if sha_m else None
    if m:
        return _short(m.group(1), 100), sha
    m = COMMIT_MSG_RE.search(command or "")
    if m:
        msg = m.group(1) if m.group(1) is not None else m.group(2)
        msg = (msg or "").strip()
        if msg and not msg.startswith("$("):
            return _short(msg.splitlines()[0], 100), sha
    return "changes saved", sha


class Extractor:
    """Feeds parsed stream events through the rule table. One instance per build run."""

    def __init__(self, *, resuming: bool = False):
        self.state = ExtractorState(started=resuming)
        self.resume_reason = "Resumed"

    # ---- entry point ----------------------------------------------------------------------------
    def feed(self, event: dict[str, Any] | None) -> list[Highlight]:
        if not isinstance(event, dict):
            return []
        etype = event.get("type")
        if etype == "system" and event.get("subtype") == "init":
            return self._init(event)
        if etype == "assistant":
            return self._assistant(event)
        if etype == "user":
            return self._user(event)
        if etype == "result":
            return self._result(event)
        return []  # tool_progress, rate_limit_event, stream_event, … → raw log only

    # ---- rules ----------------------------------------------------------------------------------
    def _init(self, event: dict[str, Any]) -> list[Highlight]:
        self.state.session_id = event.get("session_id") or self.state.session_id
        if not self.state.started:
            self.state.started = True
            return [self._stage("build_started", "Build started", model=event.get("model"))]
        return [Highlight("resumed", clip_title(self.resume_reason), {"model": event.get("model")})]

    def _stage(self, stage: str, title: str, **detail: Any) -> Highlight:
        self.state.stage = stage
        return Highlight("stage", clip_title(title),
                         {"stage": stage, **{k: v for k, v in detail.items() if v is not None}})

    def _assistant(self, event: dict[str, Any]) -> list[Highlight]:
        out: list[Highlight] = []
        for block in (event.get("message") or {}).get("content") or []:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                out.extend(self._tool_use(block))
        return out

    def _tool_use(self, block: dict[str, Any]) -> list[Highlight]:
        name = block.get("name") or ""
        tid = block.get("id") or ""
        inp = block.get("input") if isinstance(block.get("input"), dict) else {}
        if name in TASK_TOOLS:
            return self._task(inp)
        if name == "Bash":
            command = str(inp.get("command") or "")
            if COMMIT_RE.search(command):  # a commit message may name a gate tool ("add pytest")
                self.state.pending_commits[tid] = command
            elif GATE_RE.search(command):
                self.state.pending_gates[tid] = command
            return []
        if name == "TodoWrite":
            return self._todos(inp)
        if name in ("Write", "Edit", "MultiEdit"):
            return self._file(name, str(inp.get("file_path") or ""))
        return []  # incl. mcp__code0__ask_user (rule 15), Read/Glob/Grep, ToolSearch

    def _task(self, inp: dict[str, Any]) -> list[Highlight]:
        stype = str(inp.get("subagent_type") or "")
        desc = str(inp.get("description") or "")
        text = f"{desc}\n{inp.get('prompt') or ''}"
        label = _short(desc, 80) or "working"
        if agent_matches(stype, "spec-writer"):
            return [self._stage("spec", "Writing the spec")]
        if agent_matches(stype, "project-builder"):
            m = PHASE_RE.search(text)
            n = int(m.group(1)) if m else 1
            self.state.phase = n
            return [self._stage("phase", f"Building phase {n}", phase=n)]
        if agent_matches(stype, "code-generator"):
            if SCAFFOLD_RE.search(text):
                return [self._stage("scaffold", "Building the skeleton")]
            self.state.slices += 1
            k = self.state.slices
            return [Highlight("subagent", clip_title(f"Slice {k}: {label}"),
                              {"agent": "code-generator", "slice": k})]
        if agent_matches(stype, "qa-auditor"):
            out = []
            if self.state.gate_phase != self.state.phase:
                self.state.gate_phase = self.state.phase
                out.append(self._stage("gate", "Checking quality", phase=self.state.phase or None))
            out.append(Highlight("subagent", clip_title(f"Review: {label}"), {"agent": "qa-auditor"}))
            return out
        agent = _short(stype.split(":")[-1], 40) or "helper"
        return [Highlight("subagent", clip_title(f"{agent}: {label}"), {"agent": agent})]

    def _todos(self, inp: dict[str, Any]) -> list[Highlight]:
        todos = [t for t in inp.get("todos") or [] if isinstance(t, dict)]
        if not todos:
            return []
        done = sum(1 for t in todos if t.get("status") == "completed")
        if done == self.state.todo_done:
            return []
        self.state.todo_done = done
        current = next((t.get("activeForm") or t.get("content") for t in todos
                        if t.get("status") == "in_progress"), None)
        detail: dict[str, Any] = {"done": done, "total": len(todos)}
        if current:
            detail["current"] = _short(current, 80)
        return [Highlight("progress", f"{done} of {len(todos)} steps done", detail)]

    def _file(self, tool: str, path: str) -> list[Highlight]:
        norm = path.replace("\\", "/")
        if (norm == "spec/roadmap.md" or norm.endswith("/spec/roadmap.md")) \
                and "spec_written" not in self.state.milestones:
            self.state.milestones.add("spec_written")
            return [self._stage("spec", "Spec written", milestone="spec_written")]
        if tool == "Write" and (norm == "code0.json" or norm.endswith("/code0.json")) \
                and "manifest" not in self.state.milestones:
            self.state.milestones.add("manifest")
            return [Highlight("note", "Run manifest written", {"milestone": "manifest"})]
        return []

    def _user(self, event: dict[str, Any]) -> list[Highlight]:
        out: list[Highlight] = []
        content = (event.get("message") or {}).get("content")
        if not isinstance(content, list):
            return out
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "tool_result":
                continue
            tid = block.get("tool_use_id") or ""
            is_error = bool(block.get("is_error"))
            text = tool_result_text(block)
            if tid in self.state.pending_gates:
                command = self.state.pending_gates.pop(tid)
                passed = not is_error and not FAIL_COUNT_RE.search(text)
                title, detail = gate_title(command, text, passed)
                out.append(Highlight("gate_pass" if passed else "gate_fail", clip_title(title), detail))
            if tid in self.state.pending_commits:
                command = self.state.pending_commits.pop(tid)
                if not is_error and "nothing to commit" not in text:
                    msg, sha = commit_message(command, text)
                    detail = {"sha": sha} if sha else {}
                    out.append(Highlight("commit", clip_title(f"Committed: {msg}"), detail))
        return out

    def _result(self, event: dict[str, Any]) -> list[Highlight]:
        if event.get("subtype") != "success" or event.get("is_error"):
            return []  # rule 18: the worker writes `failed` (or pauses) once it classifies
        if limits.detect(event) is not None:
            return []  # a limit/transient wrapped in a "success" envelope → worker pauses/retries
        if "CODE0_BLOCKED" in str(event.get("result") or ""):
            return []
        turns = event.get("num_turns")
        dur = format_duration(event.get("duration_ms"))
        what = f"{turns} turns, {dur}" if turns is not None else dur
        return [self._stage("verify", f"Agent finished ({what}) — checking the demo",
                            num_turns=turns)]
