"""Failure taxonomy (spec/agent.md §8): ``classify`` + plain-English sentences + the output tail.

Every failed build shows one sentence for its ``FailureKind`` followed by the last 40 *readable*
output lines: assistant text blocks, error tool results, non-JSON stdout lines and CLI stderr —
never thinking blocks, never successful tool output.
"""

from __future__ import annotations

import re
from collections import deque
from dataclasses import dataclass
from typing import Any

from code0.claude.cli import StreamResult
from code0.db.models import FailureKind

TAIL_LINES = 40
LINE_MAX = 400
AUTH_RE = re.compile(r"(?i)(invalid api key|please run /login|not logged in|"
                     r"oauth token.*(expired|revoked)|authentication_error|\b401\b)")
BLOCKED_RE = re.compile(r"CODE0_BLOCKED\b[:\s]*(.*)")
# "CODE0_DONE phase=<n>" (build) or "CODE0_DONE revision=<n>" (iterate, Phase 4) — any tail is kept.
DONE_RE = re.compile(r"CODE0_DONE\b.*")

SENTENCES: dict[FailureKind, str] = {
    FailureKind.cli_missing: "code0 couldn't find the Claude CLI on the build machine.",
    FailureKind.auth: ("Claude isn't signed in (the owner's Pro login expired or was revoked). "
                       "Ask a code0 admin to refresh it."),
    FailureKind.usage_limit_stuck: "Claude's usage limit kept this build paused for more than a day.",
    FailureKind.transient_exhausted: ("Claude's service kept failing (overloaded or unavailable). "
                                      "Try again later."),
    FailureKind.max_turns: "The build ran out of steps before finishing.",
    FailureKind.execution_error: "The Claude session hit an internal error and stopped.",
    FailureKind.agent_blocked: "The build agent got stuck: {reason}.",
    FailureKind.no_manifest: ("The app was built but code0 doesn't know how to start it "
                              "(no valid code0.json)."),
    FailureKind.demo_boot_failed: "The app was built but wouldn't start as a demo.",
    FailureKind.timeout: "The build took longer than the {hours}-hour limit.",
    FailureKind.crashed: "The Claude session stopped unexpectedly (exit code {code}).",
    FailureKind.interrupted: "The build machine stopped while working.",
    FailureKind.storage_error: "code0 couldn't save the work.",
    FailureKind.internal: "code0 hit an internal error.",
    # Round 2 R3 (repo changes; spec/agent.md §8)
    FailureKind.plan_invalid: "code0 couldn't write a usable plan for this change.",
    FailureKind.no_changes: "code0 finished without changing anything.",
    FailureKind.publish_refused: "code0 refused to publish this change.",
}


# SIGKILL with no result event: on Cloud Run the files a build writes live in the container's memory, so the
# kernel's OOM killer (which picks the biggest process, the CLI) is by far the likeliest sender (b_5h4auxu2uz).
KILLED_CODES = (-9, 137)
OUT_OF_MEMORY = ("The Claude session was killed, most likely because the build machine ran out of memory "
                 "(exit code {code}).")

# Hint & retry (spec/agent.md §4.7): for these kinds the Claude session itself is sound — only its
# course was wrong — so a retry ``--resume``s it with the hint. Every other kind (``crashed``,
# ``interrupted``, ``internal``, ``storage_error``, ``cli_missing``) retries in a fresh session.
SESSION_LEVEL_KINDS: frozenset[FailureKind] = frozenset({
    FailureKind.agent_blocked, FailureKind.max_turns, FailureKind.execution_error,
    FailureKind.timeout, FailureKind.no_manifest, FailureKind.demo_boot_failed,
    FailureKind.transient_exhausted, FailureKind.usage_limit_stuck, FailureKind.auth,
})


def is_session_level(kind: FailureKind | str | None) -> bool:
    """True when a retry after a failure of ``kind`` should ``--resume`` the session."""
    try:
        return kind is not None and FailureKind(kind) in SESSION_LEVEL_KINDS
    except ValueError:
        return False


def sentence(kind: FailureKind | str, **values: Any) -> str:
    kind = FailureKind(kind)
    text = SENTENCES[kind]
    if kind == FailureKind.agent_blocked:
        reason = " ".join(str(values.get("reason") or "").split()).rstrip(".") or "no reason given"
        return text.format(reason=reason[:300])
    if kind == FailureKind.timeout:
        return text.format(hours=f"{float(values.get('hours') or 0):g}")
    if kind == FailureKind.crashed:
        code = values.get("code")
        if code in KILLED_CODES:
            return OUT_OF_MEMORY.format(code=code)
        return text.format(code="unknown" if code is None else code)
    return text


@dataclass(frozen=True)
class Failure:
    kind: FailureKind
    reason: str


def blocked_reason(text: str) -> str | None:
    m = BLOCKED_RE.search(text or "")
    return m.group(1).strip() if m else None


def done_line(text: str) -> str | None:
    m = DONE_RE.search(text or "")
    return m.group(0).strip()[:300] if m else None


def classify(result: StreamResult) -> Failure:
    """Kind + sentence for a session that did not end in a clean success (or ended blocked)."""
    if result.cli_missing:
        return Failure(FailureKind.cli_missing, sentence(FailureKind.cli_missing))
    ev = result.result_event
    stderr = result.stderr_tail or ""
    if ev is None:
        if AUTH_RE.search(stderr):
            return Failure(FailureKind.auth, sentence(FailureKind.auth))
        return Failure(FailureKind.crashed, sentence(FailureKind.crashed, code=result.exit_code))
    text = str(ev.get("result") or "")
    errors = " ".join(e for e in ev.get("errors") or [] if isinstance(e, str))
    subtype = ev.get("subtype")
    if ev.get("is_error") or subtype != "success":
        if AUTH_RE.search(f"{text}\n{errors}\n{stderr}"):
            return Failure(FailureKind.auth, sentence(FailureKind.auth))
    if subtype == "error_max_turns":
        return Failure(FailureKind.max_turns, sentence(FailureKind.max_turns))
    if subtype == "success" and not ev.get("is_error"):
        reason = blocked_reason(text)
        if reason is not None:
            return Failure(FailureKind.agent_blocked, sentence(FailureKind.agent_blocked, reason=reason))
    return Failure(FailureKind.execution_error, sentence(FailureKind.execution_error))


class OutputTail:
    """The last readable output lines (spec/agent.md §8) — never thinking, never raw JSON."""

    def __init__(self, limit: int = TAIL_LINES):
        self.limit = limit
        self._lines: deque[str] = deque(maxlen=limit)

    def _add(self, text: str) -> None:
        for line in str(text or "").splitlines():
            line = line.rstrip()
            if line.strip():
                self._lines.append(line[:LINE_MAX])

    def feed(self, raw: str, event: dict[str, Any] | None) -> None:
        if event is None:
            self._add(raw)  # non-JSON stdout line (CLI diagnostics)
            return
        etype = event.get("type")
        if etype == "assistant":
            for block in (event.get("message") or {}).get("content") or []:
                if isinstance(block, dict) and block.get("type") == "text":
                    self._add(block.get("text", ""))
        elif etype == "user":
            content = (event.get("message") or {}).get("content")
            if isinstance(content, list):
                from code0.worker.highlights import tool_result_text

                for block in content:
                    if isinstance(block, dict) and block.get("type") == "tool_result" \
                            and block.get("is_error"):
                        self._add(tool_result_text(block))
        elif etype == "result" and (event.get("is_error") or event.get("subtype") != "success"):
            self._add(str(event.get("result") or ""))
            for err in event.get("errors") or []:
                if isinstance(err, str):
                    self._add(err)

    def add_text(self, text: str) -> None:
        self._add(text)

    def text(self, extra: str = "") -> str:
        lines = list(self._lines)
        for line in str(extra or "").splitlines():
            if line.strip():
                lines.append(line.rstrip()[:LINE_MAX])
        return "\n".join(lines[-self.limit:])
