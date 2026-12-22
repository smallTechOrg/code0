"""Deterministic notification texts (spec/agent.md §11) — fixed templates over build facts, no LLM,
no raw agent output beyond the card's own context/questions, no secrets. Plain text only.

| kind      | title                                   | text                                                 |
|-----------|-----------------------------------------|------------------------------------------------------|
| needs_you | ``code0 needs you: <title or New idea>`` | context (≤ 200) + ``Questions: q1; q2 …`` (≤ 400) + fixed line |
| succeeded | ``Ready: <title>``                       | ``Your build is done after <total>. Open the demo: <demo_url>`` |
| failed    | ``Failed: <title>``                      | reason + partial-demo sentence (if any) + hint sentence |
| needs_you (plan, R4-B) | ``code0 needs your approval: <title>`` | ``<summary ≤ 300> (plan version <v>, <n> files).`` + Files/Tests/Risk lines + ``Approve it here (the Approve button, or reply "approve"), or in code0 (plan <id>). code0 never approves a plan by itself.`` (spec/agent.md §11) |
| needs_you (publish, R4-B) | ``code0 needs you to open the pull request: <title>`` | ``The change is done (tests <…>), but code0 can no longer use GitHub for the person who approved it. Open code0 and press Try again, or tell Zer0 "publish code0 change <id>".`` |
| succeeded (repo change, R3-G) | ``Pull request opened: <title>`` | ``code0 opened <pr_url> (ready for review | a draft — the tests didn't pass). It never merges.`` |
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

TITLE_MAX = 150
TEXT_MAX = 1000
CONTEXT_MAX = 200
QUESTIONS_MAX = 400
FALLBACK_TITLE = "New idea"
ASSUME_LINE = "If nobody answers in time, code0 uses the suggested answers."
HINT_LINE = "You can give a hint and retry on the build page."
DEFAULT_FAILURE = "The build failed."

_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


def plain(text: Any) -> str:
    """One line of plain text: control characters dropped, whitespace collapsed."""
    return " ".join(_CONTROL.sub(" ", str(text or "")).split())


def clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def build_title(title: str | None) -> str:
    return plain(title) or FALLBACK_TITLE


def duration(seconds: float) -> str:
    """``1h 12m`` / ``14m`` / ``40s``."""
    s = max(0, int(seconds))
    hours, rest = divmod(s, 3600)
    minutes = rest // 60
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m"
    return f"{s}s"


def _finish(title: str, parts: Sequence[str]) -> tuple[str, str]:
    text = "\n".join(p for p in parts if p)
    return clip(title, TITLE_MAX), clip(text, TEXT_MAX)


def needs_you(title: str | None, context: str | None, questions: Sequence[str]) -> tuple[str, str]:
    asked = "; ".join(q for q in (plain(q) for q in questions) if q)
    parts = [clip(plain(context), CONTEXT_MAX),
             clip(f"Questions: {asked}", QUESTIONS_MAX) if asked else "",
             ASSUME_LINE]
    return _finish(f"code0 needs you: {build_title(title)}", parts)


PLAN_SUMMARY_MAX = 300
TESTS_WORDS = {"passed": "passed", "failed": "failed", "not_run": "not run", "none": "none found"}


PLAN_FILES_SHOWN = 8
PLAN_RISKS_SHOWN = 2


def plan_ready(title: str | None, summary: str | None, *, version: int, files: int,
               build_id: str, paths: Sequence[tuple[str, str]] = (), test_command: str | None = None,
               risks: Sequence[str] = ()) -> tuple[str, str]:
    """A repo change's plan waits for an editor (R3; R4-B names the version and the Zer0 phrase): no
    deadline — nothing approves it but a person. 2026-12-22: the plan itself (files, tests, top risks) is
    in the message, and the person approves in the Slack thread (Zer0's Approve button, or a reply)."""
    count = f"{files} file" if files == 1 else f"{files} files"
    parts = [f"{clip(plain(summary), PLAN_SUMMARY_MAX)} (plan version {int(version)}, {count})."]
    if paths:
        shown = [f"{clip(plain(p), 120)} ({plain(c)})" for p, c in list(paths)[:PLAN_FILES_SHOWN]]
        more = len(paths) - len(shown)
        parts.append("Files: " + ", ".join(shown) + (f", +{more} more" if more > 0 else ""))
    if test_command:
        parts.append(f"Tests: {clip(plain(test_command), 120)}")
    for risk in list(risks)[:PLAN_RISKS_SHOWN]:
        parts.append(f"Risk: {clip(plain(risk), 160)}")
    parts.append(f'Approve it here (the Approve button, or reply "approve"), or in code0 '
                 f"(plan {plain(build_id)}). code0 never approves a plan by itself.")
    return _finish(f"code0 needs your approval: {build_title(title)}", parts)


def publish_needed(title: str | None, tests_status: str | None, build_id: str) -> tuple[str, str]:
    """A finished change whose approver's GitHub access ran out (R4-B): someone must open the pull request."""
    tests = TESTS_WORDS.get(str(tests_status), "none found")
    return _finish(f"code0 needs you to open the pull request: {build_title(title)}",
                   [f"The change is done (tests {tests}), but code0 can no longer use GitHub for the person "
                    "who approved it. Open code0 and press Try again, or tell Zer0 "
                    f'"publish code0 change {plain(build_id)}".'])


def succeeded(title: str | None, total_s: float, demo_url: str) -> tuple[str, str]:
    return _finish(f"Ready: {build_title(title)}",
                   [f"Your build is done after {duration(total_s)}. Open the demo: {demo_url}"])


def pr_opened(title: str | None, pr_url: str | None, draft: bool) -> tuple[str, str]:
    """A repo change's pull request was opened (R3-G): no demo — the link is the pull request."""
    state = "a draft — the tests didn't pass" if draft else "ready for review"
    return _finish(f"Pull request opened: {build_title(title)}",
                   [f"code0 opened {plain(pr_url)} ({state}). It never merges."])


def failed(title: str | None, failure_reason: str | None, partial_url: str | None) -> tuple[str, str]:
    reason = clip(plain(failure_reason) or DEFAULT_FAILURE, 600)
    partial = f"A partial demo of the last checked version is at {partial_url}." if partial_url else ""
    return _finish(f"Failed: {build_title(title)}", [reason, partial, HINT_LINE])


def build_url(public_url: str, build_id: str) -> str:
    return f"{public_url.rstrip('/')}/b/{build_id}"


def demo_url(public_url: str, build_id: str) -> str:
    """Phase 5: the demo lives on the demos origin (``demos.urls``), not under ``public_url``."""
    from code0.demos import urls

    return urls.demo_url(build_id)


def absolute(public_url: str, path_or_url: str) -> str:
    if path_or_url.startswith(("http://", "https://")):
        return path_or_url
    return public_url.rstrip("/") + "/" + path_or_url.lstrip("/")


__all__ = ["needs_you", "plan_ready", "publish_needed", "pr_opened", "succeeded", "failed", "duration", "build_url", "demo_url", "absolute",
           "plain", "clip"]
