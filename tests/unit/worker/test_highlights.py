"""spec/agent.md §6 rule table — pure ``Extractor`` (no DB, no LLM)."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from code0.worker.highlights import (Extractor, commit_message, commit_title, format_duration, gate_title,
                                     redact_command)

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
    ("zero-shot-harness:code-generator", "Todo API", "", [("subagent", "Building part 1: Todo API", None)]),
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
    assert [h.title for h in out] == ["Building part 1: A", "Building part 2: B"]


def test_qa_auditor_gate_stage_once_per_phase():
    ex = Extractor()
    out = feed_all(ex, [task("qa-auditor", "Gate scaffold", tid="1"), task("qa-auditor", "Re-gate", tid="2"),
                        task("project-builder", "Phase 2", tid="3"), task("qa-auditor", "Gate p2", tid="4")])
    assert [(h.kind, h.title) for h in out] == [
        ("stage", "Checking quality"), ("subagent", "Checking the work: Gate scaffold"), ("subagent", "Checking the work: Re-gate"),
        ("stage", "Building phase 2"), ("stage", "Checking quality"), ("subagent", "Checking the work: Gate p2")]


@pytest.mark.parametrize("command, text, is_error, kind, title", [
    ("uv run pytest -q", "....\n23 passed in 1.2s", False, "gate_pass", "Tests passed (23)"),
    ("uv run pytest -q", "FAILED x\n2 failed, 21 passed in 3s", True, "gate_fail",
     "Tests failed (2 of 23) — code0 is fixing them"),
    ("uv run pytest -q", "1 failed, 2 errors, 11 passed in 3s", True, "gate_fail",
     "Tests failed (3 of 14) — code0 is fixing them"),
    ("uv run pytest", "1 error in 0.2s", False, "gate_fail", "Tests failed (1 error) — code0 is fixing them"),
    ("uv run alembic upgrade head", "INFO Running upgrade -> 0001", False, "gate_pass", "Migrations applied"),
    ("uv run ruff check .", "All checks passed!", False, "gate_pass", "A quality check passed"),
    ("uv run mypy src", "src/a.py:1: error", True, "gate_fail", "A quality check failed — code0 is fixing it"),
])
def test_gate_rules(command, text, is_error, kind, title):
    ex = Extractor()
    assert ex.feed(tool_use("Bash", {"command": command}, "g")) == []
    (h,) = ex.feed(tool_result("g", text, is_error))
    assert (h.kind, h.title) == (kind, title)
    # the human title never carries the command; the detail does (the UI's tooltip)
    assert h.detail["command"] == command
    assert "uv run" not in h.title and "Gate" not in h.title


def test_non_gate_bash_and_unknown_results_produce_nothing():
    ex = Extractor()
    assert ex.feed(tool_use("Bash", {"command": "ls -la"}, "x")) == []
    assert ex.feed(tool_result("x", "5 passed")) == []
    assert ex.feed(tool_result("never-seen", "3 failed")) == []


@pytest.mark.parametrize("command, output, title", [
    ('git commit -m "phase-1: todo MVP"', "[main 1a2b3c4] phase-1: todo MVP\n 3 files changed",
     "Saved progress: phase-1: todo MVP"),
    ("git add -A && git commit -m \"$(cat <<'EOF'\nscaffold: skeleton\nEOF\n)\"",
     "[main (root-commit) abc1234] scaffold: skeleton\n", "Saved progress: skeleton"),
    ("git commit -m 'quick fix'", "", "Saved progress: quick fix"),
    ('git commit -m "$(cat <<EOF', "", "Saved progress"),
    ("git commit -m 'feat: rooms list'", "[main 1a2b3c4] feat: rooms list", "Saved progress: rooms list"),
    ("git commit -m 'fix(api)!: keep ids'", "[main 1a2b3c4] fix(api)!: keep ids", "Saved progress: keep ids"),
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
    assert [(h.kind, h.title) for h in out] == [("commit", "Saved progress: add pytest")]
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
      "result": "CODE0_DONE phase=1"}, ["Build agent finished (1h 12m) — checking the demo"]),
    ({"type": "result", "subtype": "success", "is_error": False, "num_turns": 3,
      "result": "CODE0_DONE phase=1"}, ["Build agent finished — checking the demo"]),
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


# ---- round 2 (2): the gate command shown to every viewer never carries a secret --------------------
@pytest.mark.parametrize("command, shown", [
    ("FOO_URL=postgres://u:pw@db.local:5432/app uv run pytest -q", "uv run pytest -q"),
    ("DATABASE_URL='postgresql://sai:hunter2@/x?host=/tmp' PGPASSWORD=s3cret uv run pytest",
     "uv run pytest"),
    ('API_KEY="sk live 123" uv run pytest tests/unit', "uv run pytest tests/unit"),
    ("env -u VIRTUAL_ENV TOKEN=abc uv run pytest", "env -u VIRTUAL_ENV uv run pytest"),
    ("uv run alembic -x url=postgresql://admin:pw@h/db upgrade head", "uv run alembic -x upgrade head"),
    ("uv run pytest --db https://user:tok@example.com/x", "uv run pytest --db https://example.com/x"),
    ("uv run pytest -q tests/x.py::test_a[k=v]", "uv run pytest -q tests/x.py::test_a[k=v]"),
    ("uv run pytest", "uv run pytest"),
])
def test_redact_command_strips_assignments_and_url_userinfo(command, shown):
    assert redact_command(command) == shown
    for secret in ("pw@", "hunter2", "s3cret", "sk live", "abc", "tok@"):
        assert secret not in redact_command(command)


@pytest.mark.parametrize("command, shown, secret", [
    ("cd x&&SECRET=y pytest", "cd x&& pytest", "SECRET=y"),
    ("pytest|A=b", "pytest|", "A=b"),
    ("TOKEN=abc\\ def pytest", "pytest", "def"),
    ("A=$(cat s) pytest", "pytest", "cat s"),
    ("(K=v1;L=v2 uv run pytest)", "(; uv run pytest)", "v1"),
    ("B=$(printf '%s' \"x y\") pytest -q", "pytest -q", "printf"),
])
def test_redact_command_catches_assignments_glued_to_operators(command, shown, secret):
    """Round 2 audit (4): an assignment right after ``;&|(``, a ``\\ `` escape or a ``$(…)`` value."""
    out = redact_command(command)
    assert out == shown and secret not in out


def test_gate_detail_command_is_redacted():
    ex = Extractor()
    ex.feed(tool_use("Bash", {"command": "FOO_URL=postgres://u:pw@db/app uv run pytest -q"}, "g"))
    (h,) = ex.feed(tool_result("g", "3 passed in 0.1s"))
    assert h.title == "Tests passed (3)"
    assert h.detail["command"] == "uv run pytest -q"
    assert "pw" not in repr(h.detail)


def test_gate_detail_command_redacted_before_clipping():
    long = "X=" + "s" * 300 + " uv run pytest " + "a" * 250
    _, detail = gate_title(long, "1 passed", True)
    assert "sss" not in detail["command"] and len(detail["command"]) <= 200


def test_gate_title_without_counts():
    assert gate_title("uv run pytest", "", True)[0] == "A quality check passed"
    assert gate_title("uv run pytest", "", False)[0] == "A quality check failed — code0 is fixing it"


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
        < titles.index("Tests passed (5)") < titles.index("Building part 1: Slice 1A: todo API and page") \
        < titles.index("Tests passed (23)")
    assert all(len(t) <= 120 for t in titles)


def test_titles_are_clipped():
    (h,) = Extractor().feed(task("code-generator", "x" * 500))
    assert len(h.title) <= 120


# ---- UI polish round 1: plain-language titles (spec/agent.md §6 "Titles are for people") -------------


@pytest.mark.parametrize("subject, title", [
    ("feat: rooms list", "Saved progress: rooms list"),
    ("fix(api): keep ids stable", "Saved progress: keep ids stable"),
    ("refactor!: drop the old table", "Saved progress: drop the old table"),
    ("chore(deps)!:   bump", "Saved progress: bump"),
    ("phase-1: todo MVP", "Saved progress: phase-1: todo MVP"),       # \w has no hyphen
    ("iterate-2: add a footer", "Saved progress: iterate-2: add a footer"),
    # round 2 (8): the hyphen-less forms rules 21/22 also accept keep theirs too
    ("phase1: todo MVP", "Saved progress: phase1: todo MVP"),
    ("iterate2: add a footer", "Saved progress: iterate2: add a footer"),
    ("Phase_3: polish", "Saved progress: Phase_3: polish"),
    ("phases: plan", "Saved progress: plan"),                          # not phase-N → a plain prefix
    ("scaffold: FastAPI skeleton", "Saved progress: FastAPI skeleton"),
    ("feat:", "Saved progress: feat:"),                               # only a prefix → kept whole
    ("Update README", "Saved progress: Update README"),
    ("changes saved", "Saved progress"),
    ("", "Saved progress"),
    (None, "Saved progress"),
])
def test_commit_title_strips_conventional_prefix(subject, title):
    from code0.worker.highlights import commit_title

    assert commit_title(subject) == title


def test_commit_highlight_keeps_the_full_subject_in_detail():
    """Partial demos and the milestone rules use the full subject, never the shortened title."""
    ex = Extractor()
    ex.feed(tool_use("Bash", {"command": 'git commit -m "scaffold: skeleton"'}, "c"))
    out = ex.feed(tool_result("c", "[main abc1234] scaffold: skeleton\n"))
    assert out[0].title == "Saved progress: skeleton"
    assert out[0].detail == {"sha": "abc1234", "subject": "scaffold: skeleton"}
    assert [h.title for h in out[1:]] == ["Spec written", "Skeleton built"]  # rule 20 on the subject


def test_commit_title_is_clipped():
    from code0.worker.highlights import commit_title

    t = commit_title("feat: " + "x" * 300)
    assert len(t) <= 120 and t.startswith("Saved progress: xxx") and t.endswith("…")


def test_no_title_uses_engineer_jargon_on_the_happy_fixture():
    titles = [h.title for h in feed_all(Extractor(), _events("build_happy.jsonl"))]
    for word in ("Slice ", "Review:", "Committed:", "Gate", "Check passed", "Check failed"):
        assert not any(t.startswith(word) for t in titles), (word, titles)
    # round 2 (7): no stage title says "commit" or counts turns (spec/agent.md §6 "Titles are for people")
    stages = [h.title for h in feed_all(Extractor(), _events("build_happy.jsonl")) if h.kind == "stage"]
    assert not any(re.search(r"(?i)commit|\bturns?\b", t) for t in stages), stages
    assert stages[-1] == "Build agent finished (1h 12m) — checking the demo"
    assert "Checking the work: Gate phase 1" in titles


def test_quiet_manifest_note_keeps_its_milestone():
    (h,) = Extractor().feed(tool_use("Write", {"file_path": "/w/code0.json"}))
    assert (h.kind, h.title, h.detail) == ("note", "Run manifest written", {"milestone": "manifest"})
