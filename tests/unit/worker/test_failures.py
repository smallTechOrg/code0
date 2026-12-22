"""spec/agent.md §8 — failure classification, sentences, readable output tail."""

from __future__ import annotations

import pytest

from code0.claude.cli import StreamResult
from code0.db.models import FailureKind
from code0.worker import failures


def sr(result=None, exit_code=0, stderr="", missing=False):
    return StreamResult(exit_code=exit_code, init_event=None, result_event=result, session_id=None,
                        cancelled=False, cli_missing=missing, stderr_tail=stderr, duration_ms=1)


@pytest.mark.parametrize("outcome, kind", [
    (sr(missing=True), FailureKind.cli_missing),
    (sr(None, exit_code=137), FailureKind.crashed),
    (sr(None, exit_code=1, stderr="Error: not logged in. Please run /login"), FailureKind.auth),
    (sr({"type": "result", "subtype": "error_max_turns", "is_error": True}), FailureKind.max_turns),
    (sr({"type": "result", "subtype": "error_during_execution", "is_error": True}), FailureKind.execution_error),
    (sr({"type": "result", "subtype": "success", "is_error": True,
         "result": "OAuth token has expired"}), FailureKind.auth),
    (sr({"type": "result", "subtype": "success", "is_error": True,
         "result": "API Error: 401 authentication_error"}), FailureKind.auth),
    (sr({"type": "result", "subtype": "success", "is_error": False,
         "result": "CODE0_BLOCKED: no way to store files."}), FailureKind.agent_blocked),
    (sr({"type": "result", "subtype": "weird", "is_error": True, "result": "?"}), FailureKind.execution_error),
])
def test_classify(outcome, kind):
    assert failures.classify(outcome).kind == kind


def test_sentences_fill_their_values():
    assert failures.classify(sr(None, exit_code=1)).reason == \
        "The Claude session stopped unexpectedly (exit code 1)."
    for killed in (-9, 137):
        assert failures.classify(sr(None, exit_code=killed)).reason == (
            "The Claude session was killed, most likely because the build machine ran out of memory "
            f"(exit code {killed}).")
    assert failures.classify(sr({"type": "result", "subtype": "success", "is_error": False,
                                 "result": "done\nCODE0_BLOCKED: no way to store files."})).reason == \
        "The build agent got stuck: no way to store files."
    assert failures.sentence(FailureKind.timeout, hours=6.0) == "The build took longer than the 6-hour limit."
    assert failures.sentence(FailureKind.agent_blocked) == "The build agent got stuck: no reason given."
    assert failures.sentence(FailureKind.crashed) == "The Claude session stopped unexpectedly (exit code unknown)."
    for kind in FailureKind:
        assert failures.sentence(kind).endswith(".")


def test_done_line():
    assert failures.done_line("All good.\nCODE0_DONE phase=2") == "CODE0_DONE phase=2"
    assert failures.done_line("nothing") is None


def test_tail_keeps_readable_lines_only_last_40():
    tail = failures.OutputTail()
    tail.feed("", {"type": "assistant", "message": {"content": [
        {"type": "thinking", "thinking": "SECRET"}, {"type": "text", "text": "line A\n\nline B"}]}})
    tail.feed("", {"type": "user", "message": {"content": [
        {"type": "tool_result", "tool_use_id": "1", "content": "ok output"},
        {"type": "tool_result", "tool_use_id": "2", "is_error": True,
         "content": [{"type": "text", "text": "Traceback: boom"}]}]}})
    tail.feed("not json at all", None)
    tail.feed("", {"type": "result", "subtype": "error_max_turns", "is_error": True, "result": "",
                   "errors": ["max turns reached"]})
    tail.feed("", {"type": "result", "subtype": "success", "is_error": False, "result": "CODE0_DONE"})
    text = tail.text("stderr line")
    assert text.splitlines() == ["line A", "line B", "Traceback: boom", "not json at all",
                                 "max turns reached", "stderr line"]
    for i in range(100):
        tail.add_text(f"n{i}")
    lines = tail.text().splitlines()
    assert len(lines) == 40 and lines[-1] == "n99" and "SECRET" not in tail.text()


def test_done_line_accepts_an_iterate_revision_marker():
    """Phase 4 (4B, for 4D's iterate prompt): ``CODE0_DONE revision=N`` is a done line too."""
    assert failures.done_line("All set.\nCODE0_DONE revision=3") == "CODE0_DONE revision=3"
    assert failures.done_line("CODE0_DONE phase=1") == "CODE0_DONE phase=1"
    assert failures.done_line("nothing here") is None
