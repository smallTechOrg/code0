"""spec/agent.md §6 rule 22 (Phase 4): a commit whose subject starts ``iterate-N``/``iterate N`` →
``stage`` ``phase`` "Change committed" (detail ``{revision: N}``), first time per build; rule 6 re-arms."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from code0.worker.highlights import Extractor, commit_title

STREAMS = Path(__file__).resolve().parents[2] / "fixtures" / "streams"


def commit(subject, tid):
    use = {"type": "assistant", "parent_tool_use_id": None, "message": {"content": [
        {"type": "tool_use", "id": tid, "name": "Bash",
         "input": {"command": f"git add -A && git commit -m {json.dumps(subject)}"}}]}}
    res = {"type": "user", "parent_tool_use_id": None, "message": {"content": [
        {"type": "tool_result", "tool_use_id": tid,
         "content": [{"type": "text", "text": f"[main abc1234] {subject}\n 1 file changed"}]}]}}
    return [use, res]


def qa(tid):
    return {"type": "assistant", "parent_tool_use_id": None, "message": {"content": [
        {"type": "tool_use", "id": tid, "name": "Task",
         "input": {"subagent_type": "zero-shot-harness:qa-auditor", "description": "Gate the change"}}]}}


def feed(ex, events):
    out = []
    for e in events:
        out.extend(ex.feed(e))
    return out


def stages(hs):
    return [(h.title, h.detail) for h in hs if h.kind == "stage"]


@pytest.mark.parametrize("subject,rev", [("iterate-2: add /api/ping", 2), ("iterate 3: footer", 3),
                                         ("Iterate-12: big change", 12), ("iterate_4 x", 4)])
def test_iterate_commit_is_change_committed(subject, rev):
    ex = Extractor(resuming=True)
    hs = feed(ex, commit(subject, "c1"))
    assert [h.kind for h in hs] == ["commit", "stage"]
    assert hs[0].title == commit_title(subject)
    assert stages(hs) == [("Change committed",
                           {"stage": "phase", "revision": rev, "milestone": "change_committed"})]


def test_only_the_first_iterate_commit_per_build():
    ex = Extractor(resuming=True)
    hs = feed(ex, commit("iterate-2: spec", "c1") + commit("iterate-2: add /api/ping", "c2")
              + commit("iterate-2: handoff", "c3"))
    assert [h.kind for h in hs] == ["commit", "stage", "commit", "commit"]


@pytest.mark.parametrize("subject", ["iterated the thing", "iteration 2", "fix: iterate-2 later",
                                     "iterate: no number"])
def test_other_subjects_are_not_rule_22(subject):
    hs = feed(Extractor(resuming=True), commit(subject, "c1"))
    assert all(h.title != "Change committed" for h in hs)


def test_rule_6_re_arms_after_the_change_commit():
    ex = Extractor(resuming=True)
    first = feed(ex, [qa("q1")])
    again = feed(ex, [qa("q2")])
    assert [h.title for h in first if h.kind == "stage"] == ["Checking quality"]
    assert [h.title for h in again if h.kind == "stage"] == []          # once per phase
    feed(ex, commit("iterate-2: add /api/ping", "c1"))
    after = feed(ex, [qa("q3")])
    assert [h.title for h in after if h.kind == "stage"] == ["Checking quality"]


def test_seeded_extractor_does_not_repeat_change_committed():
    """Resume in a new process: the build's own events seed the milestone."""
    ex = Extractor()
    ex.seed([{"kind": "commit", "title": "Committed: iterate-2: part one", "detail": {}},
             {"kind": "stage", "title": "Change committed",
              "detail": {"stage": "phase", "revision": 2, "milestone": "change_committed"}}])
    hs = feed(ex, commit("iterate-2: part two", "c9"))
    assert [h.kind for h in hs] == ["commit"]


def test_phase_and_scaffold_rules_unchanged_beside_rule_22():
    ex = Extractor(resuming=True)
    hs = feed(ex, commit("scaffold: skeleton", "c1") + commit("phase-1: core", "c2")
              + commit("iterate-2: change", "c3"))
    assert [t for t, _ in stages(hs)] == ["Spec written", "Skeleton built", "Phase 1 committed",
                                          "Change committed"]


def test_iterate_happy_stream_fixture():
    """``iterate_happy.jsonl`` (the worker integration stream): spec stage, slice, gate, one
    "Change committed" for three ``iterate-2:`` commits, a passing gate, verify."""
    ex = Extractor()
    out = []
    for line in (STREAMS / "iterate_happy.jsonl").read_text().splitlines():
        obj = json.loads(line)
        if any(k.startswith("_") for k in obj):
            if "_commit" in obj:
                out.extend(feed(ex, commit(obj["_commit"], f"c{len(out)}")))
            continue
        out.extend(ex.feed(json.loads(line.replace("{{session_id}}", "s1"))))
    titles = [h.title for h in out if h.kind == "stage"]
    assert titles == ["Build started", "Writing the spec", "Change committed", "Checking quality",
                      "Agent finished (14 turns, 3m) — checking the demo"]
    assert [h.kind for h in out].count("commit") == 3
    assert any(h.kind == "gate_pass" and h.title == "Tests passed (6)" for h in out)
    change = next(h for h in out if h.title == "Change committed")
    assert change.detail["revision"] == 2
