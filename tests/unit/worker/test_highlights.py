"""spec/agent.md §6 rule table — pure ``Extractor`` (no DB, no LLM)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from code0.worker.highlights import Extractor, commit_message, format_duration, gate_title

STREAMS = Path(__file__).resolve().parents[2] / "fixtures" / "streams"


def tool_use(name, inp, tid="t1", parent=None):
    return {"type": "assistant", "parent_tool_use_id": parent,
            "message": {"content": [{"type": "tool_use", "id": tid, "name": name, "input": inp}]}}


def tool_result(tid, text, is_error=False, parent=None):
    block = {"type": "tool_result", "tool_use_id": tid, "content": [{"type": "text", "text": text}]}
    if is_error:
        block["is_error"] = True
    return {"type": "user", "parent_tool_use_id": parent, "message": {"content": [block]}}


def task(stype, desc, prompt="", tid="t1", parent=None):
    return tool_use("Task", {"subagent_type": stype, "description": desc, "prompt": prompt}, tid, parent)


def feed_all(ex, events):
    out = []
    for e in events:
        out.extend(ex.feed(e))
    return out


def _events(name):
    for line in (STREAMS / name).read_text().splitlines():
        obj = json.loads(line) if line.strip().startswith("{") and "{{now" not in line else None
        if isinstance(obj, dict) and not any(k.startswith("_") for k in obj):
            yield obj


def test_init_first_is_build_started_then_resumed():
    ex = Extractor()
    (h1,) = ex.feed({"type": "system", "subtype": "init", "session_id": "s1", "model": "claude-opus-5-5"})
    assert (h1.kind, h1.title, h1.detail) == ("stage", "Build started",
                                              {"stage": "build_started", "model": "claude-opus-5-5"})
    assert ex.state.session_id == "s1"
    ex.resume_reason = "Resumed after the usage limit"
    (h2,) = ex.feed({"type": "system", "subtype": "init", "session_id": "s1"})
    assert (h2.kind, h2.title) == ("resumed", "Resumed after the usage limit")
    (h3,) = Extractor(resuming=True).feed({"type": "system", "subtype": "init"})
    assert h3.kind == "resumed"


@pytest.mark.parametrize("stype, desc, prompt, expect", [
    ("zero-shot-harness:spec-writer", "Write spec", "", [("stage", "Writing the spec", "spec")]),
    ("spec-writer", "Write spec", "", [("stage", "Writing the spec", "spec")]),
    ("zero-shot-harness:project-builder", "Build Phase 2", "", [("stage", "Building phase 2", "phase")]),
    ("project-builder", "Build it", "no number here", [("stage", "Building phase 1", "phase")]),
    ("zero-shot-harness:code-generator", "Scaffold slice", "", [("stage", "Building the skeleton", "scaffold")]),
    ("code-generator", "Slice 1B", "build the SCAFFOLD first", [("stage", "Building the skeleton", "scaffold")]),
    ("zero-shot-harness:code-generator", "Todo API", "", [("subagent", "Slice 1: Todo API", None)]),
    ("general-purpose", "Look around", "", [("subagent", "general-purpose: Look around", None)]),
    ("zero-shot-harness:not-a-spec-writer-x", "x", "", [("subagent", "not-a-spec-writer-x: x", None)]),
])
def test_task_rules(stype, desc, prompt, expect):
    out = Extractor().feed(task(stype, desc, prompt))
    assert [(h.kind, h.title, h.detail.get("stage")) for h in out] == expect


def test_agent_tool_name_and_subagent_messages_count():
    ex = Extractor()
    out = feed_all(ex, [tool_use("Agent", {"subagent_type": "code-generator", "description": "A"}, "a"),
                        task("code-generator", "B", tid="b", parent="a")])  # nested sub-agent message
    assert [h.title for h in out] == ["Slice 1: A", "Slice 2: B"]


def test_qa_auditor_gate_stage_once_per_phase():
    ex = Extractor()
    out = feed_all(ex, [task("qa-auditor", "Gate scaffold", tid="1"), task("qa-auditor", "Re-gate", tid="2"),
                        task("project-builder", "Phase 2", tid="3"), task("qa-auditor", "Gate p2", tid="4")])
    assert [(h.kind, h.title) for h in out] == [
        ("stage", "Checking quality"), ("subagent", "Review: Gate scaffold"), ("subagent", "Review: Re-gate"),
        ("stage", "Building phase 2"), ("stage", "Checking quality"), ("subagent", "Review: Gate p2")]


@pytest.mark.parametrize("command, text, is_error, kind, title", [
    ("uv run pytest -q", "....\n23 passed in 1.2s", False, "gate_pass", "Tests: 23 passed"),
    ("uv run pytest -q", "FAILED x\n2 failed, 21 passed in 3s", True, "gate_fail",
     "Tests failed: 2 failed, 21 passed"),
    ("uv run pytest", "1 error in 0.2s", False, "gate_fail", "Tests failed: 1 error"),
    ("uv run alembic upgrade head", "INFO Running upgrade -> 0001", False, "gate_pass", "Migrations applied"),
    ("uv run ruff check .", "All checks passed!", False, "gate_pass", "Check passed: uv run ruff check ."),
    ("uv run mypy src", "src/a.py:1: error", True, "gate_fail", "Check failed: uv run mypy src"),
])
def test_gate_rules(command, text, is_error, kind, title):
    ex = Extractor()
    assert ex.feed(tool_use("Bash", {"command": command}, "g")) == []
    (h,) = ex.feed(tool_result("g", text, is_error))
    assert (h.kind, h.title) == (kind, title)


def test_non_gate_bash_and_unknown_results_produce_nothing():
    ex = Extractor()
    assert ex.feed(tool_use("Bash", {"command": "ls -la"}, "x")) == []
    assert ex.feed(tool_result("x", "5 passed")) == []
    assert ex.feed(tool_result("never-seen", "3 failed")) == []


@pytest.mark.parametrize("command, output, title", [
    ('git commit -m "phase-1: todo MVP"', "[main 1a2b3c4] phase-1: todo MVP\n 3 files changed",
     "Committed: phase-1: todo MVP"),
    ("git add -A && git commit -m \"$(cat <<'EOF'\nscaffold: skeleton\nEOF\n)\"",
     "[main (root-commit) abc1234] scaffold: skeleton\n", "Committed: scaffold: skeleton"),
    ("git commit -m 'quick fix'", "", "Committed: quick fix"),
    ('git commit -m "$(cat <<EOF', "", "Committed: changes saved"),
])
def test_commit_rules(command, output, title):
    ex = Extractor()
    ex.feed(tool_use("Bash", {"command": command}, "c"))
    h = ex.feed(tool_result("c", output))[0]  # may be followed by milestone stages (rules 20/21)
    assert (h.kind, h.title) == ("commit", title)


def test_failed_or_empty_commit_is_no_highlight():
    ex = Extractor()
    ex.feed(tool_use("Bash", {"command": "git commit -m x"}, "c"))
    assert ex.feed(tool_result("c", "nothing to commit, working tree clean", is_error=True)) == []
    ex.feed(tool_use("Bash", {"command": "git commit -am y"}, "d"))
    assert ex.feed(tool_result("d", "On branch main\nnothing to commit")) == []


def test_commit_naming_a_gate_tool_is_only_a_commit():
    ex = Extractor()
    ex.feed(tool_use("Bash", {"command": 'git commit -m "add pytest"'}, "c"))
    out = ex.feed(tool_result("c", "[main 1a2b3c4] add pytest\n 1 file changed"))
    assert [(h.kind, h.title) for h in out] == [("commit", "Committed: add pytest")]
    assert ex.state.pending_gates == {}


def test_commit_message_clipped_to_100():
    msg, sha = commit_message("git commit -m x", "[main abcdef1] " + "m" * 300)
    assert len(msg) <= 100 and sha == "abcdef1"


def test_todo_progress_only_when_done_count_changes():
    def todos(done, n=3):
        return {"todos": [{"content": f"s{i}", "activeForm": f"Doing s{i}",
                           "status": "completed" if i < done else ("in_progress" if i == done else "pending")}
                          for i in range(n)]}

    ex = Extractor()
    out = feed_all(ex, [tool_use("TodoWrite", todos(0)), tool_use("TodoWrite", todos(0)),
                        tool_use("TodoWrite", todos(1)), tool_use("TodoWrite", {"todos": []})])
    assert [(h.title, h.detail.get("current")) for h in out] == [("0 of 3 steps done", "Doing s0"),
                                                                ("1 of 3 steps done", "Doing s1")]


def test_spec_written_and_manifest_milestones_once():
    ex = Extractor()
    out = feed_all(ex, [tool_use("Write", {"file_path": "/w/spec/roadmap.md"}),
                        tool_use("Edit", {"file_path": "/w/spec/roadmap.md"}),
                        tool_use("Write", {"file_path": "/w/code0.json"}),
                        tool_use("Write", {"file_path": "code0.json"}),
                        tool_use("Write", {"file_path": "/w/notcode0.json"}),
                        tool_use("Edit", {"file_path": "/w/spec/agent.md"})])
    assert [(h.kind, h.title) for h in out] == [("stage", "Spec written"), ("note", "Run manifest written")]
    assert out[0].detail["stage"] == "spec"


def test_ask_user_tool_progress_text_and_thinking_produce_nothing():
    ex = Extractor()
    assert ex.feed(tool_use("mcp__code0__ask_user", {"questions": []})) == []
    assert ex.feed({"type": "tool_progress", "tool_use_id": "x-heartbeat-0", "parent_tool_use_id": "x"}) == []
    assert ex.feed({"type": "assistant", "message": {"content": [{"type": "thinking", "thinking": "hm"},
                                                                 {"type": "text", "text": "hello"}]}}) == []
    assert ex.feed(tool_use("Read", {"file_path": "a"})) == []
    assert ex.feed({"type": "rate_limit_event", "rate_limit_info": {"status": "allowed"}}) == []
    assert ex.feed(None) == [] and ex.feed({"no": "type"}) == []


@pytest.mark.parametrize("event, titles", [
    ({"type": "result", "subtype": "success", "is_error": False, "num_turns": 42, "duration_ms": 4_320_000,
      "result": "CODE0_DONE phase=1"}, ["Agent finished (42 turns, 1h 12m) — checking the demo"]),
    ({"type": "result", "subtype": "error_max_turns", "is_error": True}, []),
    ({"type": "result", "subtype": "success", "is_error": False, "result": "CODE0_BLOCKED nope"}, []),
    ({"type": "result", "subtype": "success", "is_error": False,
      "result": "Claude AI usage limit reached|1796336400"}, []),
])
def test_result_rules(event, titles):
    assert [h.title for h in Extractor().feed(event)] == titles


def test_format_duration():
    assert (format_duration(4_320_000), format_duration(125_000), format_duration(9_000),
            format_duration(None)) == ("1h 12m", "2m", "9s", "0s")


def test_gate_title_without_counts():
    assert gate_title("uv run pytest", "", True)[0] == "Check passed: uv run pytest"


def test_spike_stream_yields_only_start_and_verify():
    """The real recorded ask_user stream: ToolSearch, ask_user, tool_progress, text → nothing else."""
    ex = Extractor()
    out = feed_all(ex, _events("spike_ask_user.jsonl"))
    assert [h.kind for h in out] == ["stage", "stage"]
    assert out[0].title == "Build started" and out[1].detail["stage"] == "verify"


def test_happy_fixture_order():
    out = feed_all(Extractor(), _events("build_happy.jsonl"))
    seq = [f"{h.kind}:{h.detail.get('stage', '')}" for h in out]
    assert seq[0] == "stage:build_started" and seq[-1] == "stage:verify"
    titles = [h.title for h in out]
    assert titles.index("Writing the spec") < titles.index("Spec written") < titles.index("Building the skeleton") \
        < titles.index("Tests: 5 passed") < titles.index("Slice 1: Slice 1A: todo API and page") \
        < titles.index("Tests: 23 passed")
    assert all(len(t) <= 120 for t in titles)


def test_titles_are_clipped():
    (h,) = Extractor().feed(task("code-generator", "x" * 500))
    assert len(h.title) <= 120
