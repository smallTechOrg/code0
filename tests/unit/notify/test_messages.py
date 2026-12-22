"""Deterministic notification texts (spec/agent.md §11)."""

from __future__ import annotations

import pytest

from code0.notify import messages
from code0.notify.outbox import backoff_s, trigger_kind


def test_needs_you_text():
    title, text = messages.needs_you("Grocery list", "Which login should the app use?",
                                     ["Login method?", "Shared lists?"])
    assert title == "code0 needs you: Grocery list"
    assert text.splitlines() == [
        "Which login should the app use?",
        "Questions: Login method?; Shared lists?",
        "If nobody answers in time, code0 uses the suggested answers.",
    ]


def test_needs_you_without_title_or_context_uses_fallbacks():
    title, text = messages.needs_you(None, "", ["Colour?"])
    assert title == "code0 needs you: New idea"
    assert text.splitlines() == ["Questions: Colour?",
                                 "If nobody answers in time, code0 uses the suggested answers."]


def test_needs_you_limits_and_plain_text():
    ctx = "x" * 500 + "\x00\n\tend"
    title, text = messages.needs_you("T" * 300, ctx, ["q" * 300, "r" * 300])
    assert len(title) <= 150 and title.endswith("…")
    lines = text.splitlines()
    assert len(lines[0]) <= 200 and "\x00" not in text and "\t" not in text
    assert lines[1].startswith("Questions: ") and len(lines[1]) <= 400
    assert len(text) <= 1000


def test_succeeded_text():
    title, text = messages.succeeded("Grocery list", 4320, "https://c/apps/b_1/")
    assert title == "Ready: Grocery list"
    assert text == "Your build is done after 1h 12m. Open the demo: https://c/apps/b_1/"


def test_failed_text_with_and_without_partial():
    title, text = messages.failed("Grocery list", "The checks kept failing.", None)
    assert title == "Failed: Grocery list"
    assert text.splitlines() == ["The checks kept failing.",
                                 "You can give a hint and retry on the build page."]
    _, text = messages.failed(None, None, "https://c/apps/b_1/")
    assert text.splitlines() == [
        "The build failed.",
        "A partial demo of the last checked version is at https://c/apps/b_1/.",
        "You can give a hint and retry on the build page.",
    ]


@pytest.mark.parametrize("secs,expect", [(0, "0s"), (40, "40s"), (60, "1m"), (14 * 60 + 5, "14m"),
                                         (3600, "1h 0m"), (4320, "1h 12m"), (-5, "0s")])
def test_duration(secs, expect):
    assert messages.duration(secs) == expect


def test_urls():
    assert messages.build_url("https://c/", "b_1") == "https://c/b/b_1"
    # Phase 5: the demos origin (demos.urls), whatever public URL is passed
    assert messages.demo_url("https://c", "b_1") == "http://127.0.0.1:8002/apps/b_1/"
    assert messages.absolute("https://c/", "/apps/b_1/") == "https://c/apps/b_1/"
    assert messages.absolute("https://c/", "https://x/y") == "https://x/y"


@pytest.mark.parametrize("kind,detail,expect", [
    ("needs_you", {}, "needs_you"),
    ("status", {"status": "succeeded"}, "succeeded"),
    ("status", {"status": "failed"}, "failed"),
    ("status", {"status": "cancelled"}, None),
    ("status", {"status": "running"}, None),
    ("status", None, None),
    ("demo_ready", {}, None),
    ("done", {}, None),
    ("failed", {"failure_kind": "crashed"}, None),   # the failed highlight; the status event notifies
])
def test_trigger_kind(kind, detail, expect):
    assert trigger_kind(kind, detail) == expect


def test_backoff_schedule():
    assert [backoff_s(n) for n in (1, 2, 3, 4, 5)] == [30, 120, 480, 1800, 1800]
