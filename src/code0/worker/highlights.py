"""Deterministic highlight extraction from the CLI stream (spec/agent.md §6) — pure, no LLM calls.

``Extractor.feed(event) -> list[Highlight]`` applies the fixed rule table to one parsed stream event.
Rules apply to every ``assistant``/``user`` message, including sub-agent messages (those carrying a
non-null ``parent_tool_use_id``). ``tool_progress`` events also carry ``parent_tool_use_id`` (= the
blocking tool's own id, spike result §9) — they are not messages and produce nothing.

Rule → highlight (titles are plain language for non-engineers, ≤ 120 chars; kinds/detail are unchanged):

1  ``system/init`` (first)       stage build_started "Build started"
1b ``system/init`` (later)       resumed "Resumed…" (title from ``resume_reason``)
2  Task/Agent ~spec-writer       stage spec "Writing the spec"
3  … ~project-builder            stage phase "Building phase N"
4  … ~code-generator + scaffold  stage scaffold "Building the skeleton"
5  … ~code-generator             subagent "Building part k: <description>"
6  … ~qa-auditor                 stage gate "Checking quality" (once per phase) + subagent "Checking the work: …"
7  any other Task/Agent          subagent "<type>: <description>"
8/9 check-runner Bash → result  gate_pass / gate_fail ("Tests passed (23)", "Migrations applied", …)
10/11 git commit → tool_result   commit "Saved progress: <subject without a feat:/fix(x): prefix>"
12 TodoWrite                     progress "k of n steps done" (only when k changes)
13 Write/Edit spec/roadmap.md    stage spec "Spec written" (first time)
19 Write/Edit/Bash redirect → spec/…  stage spec "Writing the spec" (fallback; once, before any commit)
20 commit "scaffold: …" (first)  stage spec "Spec written" (if not yet) + stage scaffold "Skeleton built"
21 commit "phase-N: …"           stage phase "Phase N saved" (once per N); "spec…" → "Spec written"
22 commit "iterate-N: …"         stage phase "Change saved" (detail revision N; once per build;
                                 Phase 4 revisions, spec/agent.md §4.8); rule 6 re-arms
14 Write code0.json              note "Run manifest written" (first time; quiet — the UI hides it)
15 mcp__code0__ask_user          nothing (the server writes ``needs_you``)
17 result success                stage verify "Build agent finished (1h 12m) — checking the demo"

Rule 16 (usage-limit ``paused``) and rule 18 (``failed``) are written by the worker
(``worker/session.py``) when it acts on the outcome, so each appears exactly once per occurrence.
A result that carries a usage-limit/transient signal or ``CODE0_BLOCKED`` gets no ``verify`` stage.
Everything else (text, thinking, Read/Glob/Grep, other Bash) produces nothing — raw log only.
"""

from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from code0.claude import limits
from code0.worker import shellscan
from code0.events import clip_title

FAIL_COUNT_RE = re.compile(r"\b\d+ (failed|errors?)\b")
COMMIT_OUT_RE = re.compile(r"^\[[^\]\s]+(?: \([^)]*\))? [0-9a-f]{5,40}\] (.+)$", re.M)
COMMIT_SHA_RE = re.compile(r"^\[[^\]\s]+(?: \([^)]*\))? ([0-9a-f]{5,40})\] ", re.M)
PHASE_COMMIT_RE = re.compile(r"(?i)^phase[-\s_]*(\d+)\b")
SPEC_COMMIT_RE = re.compile(r"(?i)^spec\b")
SCAFFOLD_COMMIT_RE = re.compile(r"(?i)^scaffold\b")
ITERATE_COMMIT_RE = re.compile(r"(?i)^iterate[-\s_]*(\d+)\b")
CHANGE_MILESTONE = "change_committed"
PHASE_RE = re.compile(r"[Pp]hase\s*(\d+)")
SCAFFOLD_RE = re.compile(r"(?i)scaffold")
CONVENTIONAL_PREFIX_RE = re.compile(r"^\w+(\([^)]*\))?!?:\s*")
COMMIT_TITLE = "Saved progress"
NO_SUBJECT = "changes saved"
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


def _is_spec_path(path: str) -> bool:
    norm = (path or "").replace("\\", "/")
    return norm.startswith("spec/") or "/spec/" in norm


def _spec_only(files: list[str] | None) -> bool:
    return bool(files) and all(f.startswith("spec/") for f in files or [])


def _short(text: str, limit: int) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


# a ``KEY=VALUE`` word (shell assignment or argument; the value may be quoted) and URL userinfo
# — also right after a shell operator (``cd x&&K=v``, ``a|K=v``, ``(K=v``); the value runs through quotes,
# ``\.`` escapes and ``$(…)`` substitutions up to whitespace or an operator (round 2 audit).
ASSIGNMENT_RE = re.compile(
    r"""(?:(?<=[\s;&|(])|^)[A-Za-z_][A-Za-z0-9_]*="""
    r"""(?:"(?:\\.|[^"\\])*"|'[^']*'|\\.|\$\((?:"[^"]*"|'[^']*'|\([^()]*\)|[^()])*\)|[^\s;&|()\\])*""")
URL_USERINFO_RE = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/\s@]*@")


def redact_command(command: str) -> str:
    """The check command as shown to every viewer (detail ``command``, the row's tooltip): every
    ``KEY=VALUE`` word is dropped and URL userinfo (``scheme://user:pw@``) is removed, so
    ``FOO_URL=postgres://u:pw@h pytest`` never leaks a password (UI polish round 2)."""
    text = URL_USERINFO_RE.sub(r"\1", command or "")
    text = ASSIGNMENT_RE.sub("", text)
    return " ".join(text.split())


def gate_title(command: str, text: str, passed: bool) -> tuple[str, dict[str, Any]]:
    """Plain-language title from the test summary line (rule 9); the command goes to the detail."""
    counts: dict[str, int] = {}
    for n, word in COUNT_RE.findall(text or ""):
        key = "errors" if word.startswith("error") else word
        counts[key] = int(n)  # the last summary line wins
    detail: dict[str, Any] = {k: counts[k] for k in ("passed", "failed", "errors") if k in counts}
    shown = redact_command(command)
    if shown:
        detail["command"] = _short(shown, 200)
    is_tests = re.search(r"(?i)\b(pytest|playwright)\b", command) is not None
    if is_tests and counts:
        if passed:
            return f"Tests passed ({counts.get('passed', 0)})", detail
        bad = counts.get("failed", 0) + counts.get("errors", 0)
        if "passed" in counts:
            what = f"{bad} of {bad + counts['passed']}"
        else:
            what = ", ".join(f"{counts[k]} {'error' if k == 'errors' and counts[k] == 1 else k}"
                             for k in ("failed", "errors") if k in counts)
        return f"Tests failed ({what}) — code0 is fixing them", detail
    if re.search(r"(?i)\balembic upgrade\b", command) and passed:
        return "Migrations applied", detail
    if passed:
        return "A quality check passed", detail
    return "A quality check failed — code0 is fixing it", detail


def commit_title(subject: str | None) -> str:
    """Rule 11 title: ``feat: rooms list`` → "Saved progress: rooms list". A conventional-commit prefix
    (``feat:``, ``fix(api)!:``) is dropped; a milestone prefix the rules 21/22 read (``phase-1:``,
    ``phase1:``, ``iterate-2:``, ``iterate2:``) is kept; a subject that is only a prefix is kept whole;
    no subject → "Saved progress"."""
    subject = " ".join(str(subject or "").split())
    if not subject or subject == NO_SUBJECT:
        return COMMIT_TITLE
    if PHASE_COMMIT_RE.match(subject) or ITERATE_COMMIT_RE.match(subject):
        return clip_title(f"{COMMIT_TITLE}: {subject}")
    stripped = CONVENTIONAL_PREFIX_RE.sub("", subject, count=1).strip()
    return clip_title(f"{COMMIT_TITLE}: {stripped or subject}")


def head_commit(workspace: str | Path | None) -> tuple[str | None, str | None]:
    """(short sha, subject) of HEAD via ``git -C <workspace> log -1`` — the last-resort fallback."""
    if not workspace:
        return None, None
    try:
        res = subprocess.run(["git", "-C", str(workspace), "log", "-1", "--format=%h%x00%s"],
                             capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return None, None
    if res.returncode != 0 or "\0" not in res.stdout:
        return None, None
    sha, subject = res.stdout.strip("\n").split("\0", 1)
    return (sha or None), (subject.strip() or None)


def commit_files(workspace: str | Path | None) -> list[str] | None:
    """Paths changed by HEAD (for the spec-only commit fallback); None when unknown."""
    if not workspace:
        return None
    try:
        res = subprocess.run(["git", "-C", str(workspace), "show", "--name-only", "--format=", "HEAD"],
                             capture_output=True, text=True, timeout=5, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0:
        return None
    return [ln.strip() for ln in res.stdout.splitlines() if ln.strip()]


def commit_message(command: str, output: str,
                   workspace: str | Path | None = None) -> tuple[str, str | None]:
    """(message ≤ 100, short sha). Order: the ``[main abc1234] msg`` output line; the command's
    ``-m``/``-qm``/``--message`` (any quoting, continuations, ``$(cat <<EOF)``) or ``-F -`` heredoc;
    ``git log -1`` in the workspace; "changes saved" (``NO_SUBJECT``) only when all of those fail."""
    m = COMMIT_OUT_RE.search(output or "")
    sha_m = COMMIT_SHA_RE.search(output or "")
    sha = sha_m.group(1)[:7] if sha_m else None
    if m:
        return _short(m.group(1), 100), sha
    subject = shellscan.commit_subject(command or "")
    if subject:
        if sha is None and workspace:
            sha = head_commit(workspace)[0]
        return _short(subject, 100), sha
    head_sha, head_subject = head_commit(workspace)
    if head_subject:
        return _short(head_subject, 100), sha or head_sha
    return NO_SUBJECT, sha


class Extractor:
    """Feeds parsed stream events through the rule table. One instance per build run."""

    def __init__(self, *, resuming: bool = False, workspace: str | Path | None = None):
        self.state = ExtractorState(started=resuming)
        self.workspace = workspace  # only for the git-log commit-subject fallback (rule 11)
        self.resume_reason = "Resumed"
        self.quiet_next_init = False  # the worker already wrote the `resumed` highlight itself

    def seed(self, events: list[dict[str, Any]]) -> None:
        """Rebuild the milestone state from the build's already-written highlights (resume in a new
        process), so stage highlights emitted before the interruption are not emitted again."""
        st = self.state
        st.started = True
        for ev in events:
            kind = ev.get("kind")
            detail = ev.get("detail") or {}
            if kind == "commit":
                st.milestones.add("committed")
            elif kind == "note" and detail.get("milestone") == "manifest":
                st.milestones.add("manifest")
            elif kind == "subagent" and isinstance(detail.get("slice"), int):
                st.slices = max(st.slices, detail["slice"])
            elif kind == "progress" and isinstance(detail.get("done"), int):
                st.todo_done = detail["done"]
            elif kind == "stage":
                stage = detail.get("stage")
                milestone = detail.get("milestone")
                phase = detail.get("phase") if isinstance(detail.get("phase"), int) else None
                if stage in (None, "intake", "queued", "verify", "done"):
                    continue
                st.stage = stage
                if milestone:
                    st.milestones.add(milestone)
                if milestone == "skeleton_built":
                    st.phase = max(st.phase, 1)
                    st.gate_phase = None
                elif milestone and milestone.startswith("phase_") and phase is not None:
                    st.phase = max(st.phase, phase + 1)
                    st.gate_phase = None
                elif stage == "spec":
                    st.milestones.add("spec_started")
                elif stage == "phase" and phase is not None:
                    st.phase = phase
                elif stage == "gate":
                    st.gate_phase = st.phase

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
        if self.quiet_next_init:
            self.quiet_next_init = False
            return []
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
            info = shellscan.analyze(command)
            if info.is_commit:  # a commit message may name a gate tool ("add pytest")
                self.state.pending_commits[tid] = command
            elif info.is_gate:
                self.state.pending_gates[tid] = info.gate_command or command
            if any(_is_spec_path(p) for p in info.written):
                return self._spec_activity()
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
            self.state.milestones.add("spec_started")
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
            return [Highlight("subagent", clip_title(f"Building part {k}: {label}"),
                              {"agent": "code-generator", "slice": k})]
        if agent_matches(stype, "qa-auditor"):
            out = []
            if self.state.gate_phase != self.state.phase:
                self.state.gate_phase = self.state.phase
                out.append(self._stage("gate", "Checking quality", phase=self.state.phase or None))
            out.append(Highlight("subagent", clip_title(f"Checking the work: {label}"),
                                 {"agent": "qa-auditor"}))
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
        if _is_spec_path(norm):
            return self._spec_activity()
        return []

    # ---- orchestration-shape fallbacks (inline builds, no sub-agents) ---------------------------
    def _spec_activity(self) -> list[Highlight]:
        """19: a file written under spec/ before anything else happened → "Writing the spec" (once)."""
        ms = self.state.milestones
        if ms & {"spec_started", "spec_written", "committed"}:
            return []
        if self.state.stage not in (None, "build_started"):
            return []
        ms.add("spec_started")
        return [self._stage("spec", "Writing the spec", fallback=True)]

    def _commit_stages(self, subject: str) -> list[Highlight]:
        """20/21/22: milestone stages from the commit subject (``scaffold: …``, ``phase-N: …``,
        ``iterate-N: …``, ``spec…``)."""
        ms = self.state.milestones
        out: list[Highlight] = []
        first_commit = "committed" not in ms
        ms.add("committed")
        m = ITERATE_COMMIT_RE.match(subject)
        if m:
            if CHANGE_MILESTONE not in ms:
                ms.add(CHANGE_MILESTONE)
                out.append(self._stage("phase", "Change saved", revision=int(m.group(1)),
                                       milestone=CHANGE_MILESTONE))
                self.state.gate_phase = None
            return out
        if SCAFFOLD_COMMIT_RE.match(subject):
            if "skeleton_built" in ms:
                return out
            if "spec_written" not in ms:
                ms.add("spec_written")
                out.append(self._stage("spec", "Spec written", milestone="spec_written", fallback=True))
            ms.add("skeleton_built")
            out.append(self._stage("scaffold", "Skeleton built", milestone="skeleton_built"))
            self.state.phase = max(self.state.phase, 1)
            self.state.gate_phase = None
            return out
        m = PHASE_COMMIT_RE.match(subject)
        if m:
            n = int(m.group(1))
            key = f"phase_{n}_committed"
            if key not in ms:
                ms.add(key)
                out.append(self._stage("phase", f"Phase {n} saved", phase=n, milestone=key))
                self.state.phase = max(self.state.phase, n + 1)
                self.state.gate_phase = None
            return out
        if "spec_written" not in ms and (SPEC_COMMIT_RE.match(subject) or (
                first_commit and _spec_only(commit_files(self.workspace)))):
            ms.add("spec_written")
            out.append(self._stage("spec", "Spec written", milestone="spec_written", fallback=True))
        return out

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
                    msg, sha = commit_message(command, text, self.workspace)
                    detail = {"sha": sha} if sha else {}
                    detail["subject"] = msg
                    out.append(Highlight("commit", commit_title(msg), detail))
                    out.extend(self._commit_stages(msg))
        return out

    def _result(self, event: dict[str, Any]) -> list[Highlight]:
        if event.get("subtype") != "success" or event.get("is_error"):
            return []  # rule 18: the worker writes `failed` (or pauses) once it classifies
        if limits.detect(event) is not None:
            return []  # a limit/transient wrapped in a "success" envelope → worker pauses/retries
        if "CODE0_BLOCKED" in str(event.get("result") or ""):
            return []
        turns = event.get("num_turns")
        ms = event.get("duration_ms")
        took = f" ({format_duration(ms)})" if isinstance(ms, (int, float)) and ms >= 1000 else ""
        return [self._stage("verify", f"Build agent finished{took} — checking the demo",
                            num_turns=turns)]
