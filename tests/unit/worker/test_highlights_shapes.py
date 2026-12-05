"""Highlight rules that must hold for ANY orchestration shape (spec/agent.md §6 rules 8–11, 19–21).

Regression source: a real headless build that never spawned harness sub-agents and did everything
with Bash heredocs (``tests/fixtures/streams/real_inline_build.jsonl``, redacted).
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from code0.worker import shellscan
from code0.worker.highlights import Extractor, commit_message

STREAMS = Path(__file__).resolve().parents[2] / "fixtures" / "streams"


def tool_use(name, inp, tid="t1"):
    return {"type": "assistant", "parent_tool_use_id": None,
            "message": {"content": [{"type": "tool_use", "id": tid, "name": name, "input": inp}]}}


def tool_result(tid, text, is_error=False):
    block = {"type": "tool_result", "tool_use_id": tid, "content": [{"type": "text", "text": text}]}
    if is_error:
        block["is_error"] = True
    return {"type": "user", "parent_tool_use_id": None, "message": {"content": [block]}}


def replay(name):
    ex = Extractor()
    out = []
    for line in (STREAMS / name).read_text().splitlines():
        if line.strip():
            out.extend(ex.feed(json.loads(line)))
    return out


def bash_commands(name):
    cmds = {}
    for line in (STREAMS / name).read_text().splitlines():
        ev = json.loads(line)
        if ev.get("type") == "assistant":
            for b in ev["message"].get("content") or []:
                if b.get("type") == "tool_use" and b.get("name") == "Bash":
                    cmds[b["id"]] = b["input"]["command"]
    return cmds


# ---- the real inline build ------------------------------------------------------------------------
def test_real_inline_build_replay():
    out = replay("real_inline_build.jsonl")
    titles = [h.title for h in out]
    gates = [h for h in out if h.kind in ("gate_pass", "gate_fail")]
    # no gate for ls / mkdir / cat > / which / curl-loop commands
    for h in gates:
        assert not h.detail["command"].startswith(("ls", "mkdir", "cat", "which", "for i")), h.detail
    assert all(h.title.startswith("Tests") or (h.title == "A quality check passed"
                                               and h.detail["command"].startswith("uv run pytest"))
               for h in gates), titles
    commits = [h.title for h in out if h.kind == "commit"]
    assert commits == [
        "Saved progress: FastAPI + uv skeleton, spec, code0 manifest",
        "Saved progress: phase-1: SQLite todos API (add/list/tick) + HTML page, base-path + E2E tests",
    ]
    assert "Writing the spec" in titles and "Spec written" in titles
    assert titles.index("Writing the spec") < titles.index("Spec written") < titles.index("Skeleton built")
    assert "Phase 1 committed" in titles
    assert titles[0] == "Build started" and titles[-1].startswith("Agent finished")


def test_real_inline_build_commands_were_qm_commits_and_non_gates():
    cmds = bash_commands("real_inline_build.jsonl")
    commits = [c for c in cmds.values() if shellscan.analyze(c).is_commit]
    assert len(commits) == 2 and all("git commit -qm" in c for c in commits)
    non_gates = [c for c in cmds.values()
                 if c.lstrip().startswith(("ls ", "mkdir ", "which ", "cd ~"))]
    assert non_gates and not any(shellscan.analyze(c).is_gate for c in non_gates)


# ---- gate rule (8) --------------------------------------------------------------------------------
@pytest.mark.parametrize("command", [
    "ls ~/Library/Caches/ms-playwright 2>&1 | head; which chromium node npx",
    "mkdir -p spec && cd spec && cat > roadmap.md <<'EOF'\nGate: `uv run pytest -q`\nEOF",
    "which pytest mypy ruff",
    "for i in {1..10}; do curl -sf localhost:8000/ && break || sleep 1; done",
    'echo "run pytest later"',
    "cat pytest.ini",
    "cd app && cat > test_x.py <<'EOF'\nimport pytest\nEOF",
    "grep -rn pytest pyproject.toml",
    "uv add --dev pytest playwright",
])
def test_non_check_commands_are_not_gates(command):
    ex = Extractor()
    ex.feed(tool_use("Bash", {"command": command}, "g"))
    assert ex.state.pending_gates == {}


@pytest.mark.parametrize("command", [
    "uv run pytest -q",
    "cd /w/app && uv run pytest -q 2>&1 | tail -3",
    "DATA_DIR=/tmp/x uv run pytest tests/unit",
    "python -m pytest -x",
    "python3 -I -m pytest",
    ".venv/bin/pytest -q",
    "timeout 600 uv run pytest",
    "uv run --frozen alembic upgrade head",
    "uv run ruff check .",
    "uv run mypy src",
    "npm test",
    "npm run test:e2e",
    "npx playwright test",
    "cat > a.py <<'EOF'\nx = 1\nEOF\nuv run pytest -q 2>&1 | tail -5",
])
def test_check_runners_are_gates(command):
    ex = Extractor()
    ex.feed(tool_use("Bash", {"command": command}, "g"))
    assert "g" in ex.state.pending_gates
    (h,) = ex.feed(tool_result("g", "3 passed in 0.1s"))
    assert h.kind == "gate_pass"


def test_gate_title_uses_the_check_segment():
    ex = Extractor()
    ex.feed(tool_use("Bash", {"command": "for i in 1 2; do curl -sf x && break; done; uv run ruff check ."},
                     "g"))
    (h,) = ex.feed(tool_result("g", "All checks passed!"))
    assert h.title == "A quality check passed"
    assert h.detail["command"] == "uv run ruff check ."


# ---- commit message (11) --------------------------------------------------------------------------
@pytest.mark.parametrize("command, subject", [
    ('git add -A && git commit -qm "scaffold: skeleton\n\nCo-Authored-By: X <x@example.com>" && git log',
     "scaffold: skeleton"),
    ('git commit -qm \\\n  "phase-1: todo API"', "phase-1: todo API"),
    ("git commit -am 'phase-2: lists'", "phase-2: lists"),
    ('git commit --message="phase-3: share"', "phase-3: share"),
    ('git commit --message "phase-3: share"', "phase-3: share"),
    ('git -C /w commit -q -m "fix: x" -m "body"', "fix: x"),
    ("git commit -q -F - <<'EOF'\nphase-4: export\n\nbody\nEOF", "phase-4: export"),
    ("git commit --file=- <<EOF\nspec: roadmap\nEOF", "spec: roadmap"),
    ("git commit -m \"$(cat <<'EOF'\nphase-5: polish\n\nCo-Authored-By: X\nEOF\n)\"", "phase-5: polish"),
    ('git commit -m "say \\"hi\\""', 'say "hi"'),
])
def test_commit_subject_variants(command, subject):
    assert shellscan.commit_subject(command) == subject
    assert commit_message(command, "")[0] == subject


def test_heredoc_body_mentioning_git_commit_is_not_a_commit():
    cmd = "cat > NOTES.md <<'EOF'\nthen git commit -m \"x\" and uv run pytest\nEOF"
    info = shellscan.analyze(cmd)
    assert not info.is_commit and not info.is_gate


def _git(ws, *args):
    subprocess.run(["git", "-C", str(ws), *args], check=True, capture_output=True)


def test_commit_subject_falls_back_to_git_log(tmp_path):
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.name", "t")
    _git(tmp_path, "config", "user.email", "t@t")
    (tmp_path / "f").write_text("x")
    _git(tmp_path, "add", "f")
    _git(tmp_path, "commit", "-q", "-m", "phase-1: from the log")
    msg, sha = commit_message('git commit -q -m "$MSG"', "", tmp_path)
    assert msg == "phase-1: from the log" and sha
    ex = Extractor(workspace=tmp_path)
    ex.feed(tool_use("Bash", {"command": 'git commit -qF "$F"'}, "c"))
    out = ex.feed(tool_result("c", ""))
    assert [h.title for h in out] == ["Saved progress: phase-1: from the log", "Phase 1 committed"]


def test_changes_saved_only_when_everything_fails(tmp_path):
    assert commit_message('git commit -q -m "$MSG"', "", tmp_path / "missing")[0] == "changes saved"
    assert commit_message('git commit -q -m "$MSG"', "")[0] == "changes saved"


# ---- stage fallbacks (19–21) ----------------------------------------------------------------------
def test_inline_shape_stage_fallbacks():
    ex = Extractor()
    ex.feed({"type": "system", "subtype": "init"})
    out = ex.feed(tool_use("Write", {"file_path": "/w/spec/vision.md"}, "a"))
    assert [(h.title, h.detail["stage"]) for h in out] == [("Writing the spec", "spec")]
    assert ex.feed(tool_use("Write", {"file_path": "/w/spec/data.md"}, "b")) == []
    ex.feed(tool_use("Bash", {"command": 'git commit -m "scaffold: skeleton"'}, "c"))
    out = ex.feed(tool_result("c", "[main abc1234] scaffold: skeleton"))
    assert [h.title for h in out] == ["Saved progress: skeleton", "Spec written", "Skeleton built"]
    ex.feed(tool_use("Bash", {"command": 'git commit -m "phase-1: core"'}, "d"))
    out = ex.feed(tool_result("d", "[main abc1235] phase-1: core"))
    assert [(h.title, h.detail.get("phase")) for h in out][1:] == [("Phase 1 committed", 1)]
    ex.feed(tool_use("Bash", {"command": 'git commit -m "phase-1: fixup"'}, "e"))
    assert [h.kind for h in ex.feed(tool_result("e", "[main abc1236] phase-1: fixup"))] == ["commit"]
    # a later spec edit does not move the rail back
    assert ex.feed(tool_use("Edit", {"file_path": "/w/spec/roadmap.md"}, "f")) == []


def test_bash_heredoc_into_spec_dir_is_spec_activity():
    ex = Extractor()
    ex.feed({"type": "system", "subtype": "init"})
    out = ex.feed(tool_use("Bash", {"command": "mkdir -p spec && cd spec && cat > vision.md <<'EOF'\nv\nEOF"}))
    assert [h.title for h in out] == ["Writing the spec"]
    assert shellscan.analyze("cat > spec/a.md <<'EOF'\nx\nEOF").written == ("spec/a.md",)
    assert shellscan.analyze("cd app && echo x > spec_notes.md").written == ("app/spec_notes.md",)


def test_spec_commit_subject_marks_spec_written():
    ex = Extractor()
    ex.feed(tool_use("Bash", {"command": 'git commit -m "spec: vision, roadmap"'}, "c"))
    out = ex.feed(tool_result("c", "[main abc1234] spec: vision, roadmap"))
    assert [h.title for h in out] == ["Saved progress: vision, roadmap", "Spec written"]


def test_primary_subagent_rules_suppress_fallbacks():
    ex = Extractor()
    ex.feed({"type": "system", "subtype": "init"})
    spec = ex.feed(tool_use("Agent", {"subagent_type": "zero-shot-harness:spec-writer",
                                      "description": "write spec"}, "s"))
    assert [h.title for h in spec] == ["Writing the spec"]
    assert ex.feed(tool_use("Write", {"file_path": "/w/spec/vision.md"}, "v")) == []
    assert [h.title for h in ex.feed(tool_use("Write", {"file_path": "/w/spec/roadmap.md"}, "r"))] \
        == ["Spec written"]
    ex.feed(tool_use("Bash", {"command": 'git commit -m "scaffold: skeleton"'}, "c"))
    out = ex.feed(tool_result("c", "[main abc1234] scaffold: skeleton"))
    assert [h.title for h in out] == ["Saved progress: skeleton", "Skeleton built"]
    # one "Checking quality" stage per phase, re-armed by the phase commit
    g1 = ex.feed(tool_use("Agent", {"subagent_type": "qa-auditor", "description": "gate p1"}, "q1"))
    g1b = ex.feed(tool_use("Agent", {"subagent_type": "qa-auditor", "description": "re-gate"}, "q2"))
    ex.feed(tool_use("Bash", {"command": 'git commit -m "phase-1: core"'}, "d"))
    ex.feed(tool_result("d", "[main abc1235] phase-1: core"))
    g2 = ex.feed(tool_use("Agent", {"subagent_type": "qa-auditor", "description": "gate p2"}, "q3"))
    assert [h.title for h in g1][0] == "Checking quality" and len(g1b) == 1
    assert g2[0].title == "Checking quality" and g2[0].detail["phase"] == 2


# ---- leading wrappers and their options (env -u, timeout -s, nice -n, sudo -u, …) ------------------
@pytest.mark.parametrize("command", [
    # the real-CLI close-out run: env's options must not become "the command"
    "env -u VIRTUAL_ENV uv run pytest -q",
    "env -u VIRTUAL_ENV uv run pytest -q 2>&1 | tail -2",
    "env VIRTUAL_ENV= uv run pytest -q",
    "uv run pytest -q",
    "env --unset VIRTUAL_ENV uv run pytest -q",
    "env --unset=VIRTUAL_ENV uv run pytest -q",
    "env -uVIRTUAL_ENV -u PYTHONPATH uv run pytest",
    "env -i PATH=/usr/bin:/bin HOME=/tmp uv run pytest",
    "env --ignore-environment uv run pytest",
    "env - PATH=/bin uv run pytest",
    "env -0 uv run pytest",
    "env -C app uv run pytest -q",
    "env --chdir app uv run pytest -q",
    "env --chdir=app uv run pytest -q",
    "env -S 'uv run pytest -q'",
    "env --split-string='uv run pytest -q'",
    "env -u A -- uv run pytest",
    "env -u A DATA_DIR=/tmp/x uv run pytest",
    "/usr/bin/env -u VIRTUAL_ENV uv run pytest",
    "cd app && env -u A uv run pytest",
    "cd app && env -u VIRTUAL_ENV uv run pytest -q 2>&1 | tail -2",
    "uv sync && env -u VIRTUAL_ENV uv run pytest -q && git status",
    "timeout 60 uv run pytest",
    "timeout -s KILL 60 uv run pytest",
    "timeout --signal=TERM -k 5 60 uv run pytest",
    "timeout --kill-after 5 --preserve-status 10m uv run pytest -q 2>&1 | tail -2",
    "nice uv run pytest",
    "nice -n 5 uv run pytest",
    "nice -n5 uv run pytest",
    "nice --adjustment=5 uv run pytest",
    "nice -5 uv run pytest",
    "time uv run pytest",
    "time -p uv run pytest -q 2>&1 | tail -2",
    "/usr/bin/time -v uv run pytest",
    "/usr/bin/time -o t.txt -f %e uv run pytest",
    "sudo uv run pytest",
    "sudo -u ci uv run pytest",
    "sudo -E -u ci -- uv run pytest",
    "sudo -Eu ci uv run pytest",
    "sudo --user=ci --preserve-env uv run pytest",
    "sudo -u ci env -u VIRTUAL_ENV uv run pytest",
    "nohup uv run pytest",
    "nohup env -u VIRTUAL_ENV uv run pytest > log.txt 2>&1",
    "command uv run pytest",
    "command -p pytest -q",
    "command -p pytest",
    "command pytest",
    "sudo -u ci pytest",
    "sudo -k pytest",                    # -k ignores cached credentials but still runs the command
    "exec uv run pytest",
    "exec -a gate uv run pytest",
    "builtin command uv run pytest",
    "stdbuf -oL uv run pytest",
    "stdbuf -o L -e L uv run pytest",
    "echo tests/ | xargs uv run pytest",
    "find tests -name 'test_*.py' | xargs -n 1 uv run pytest",
    "find tests -print0 | xargs -0 -P 4 uv run pytest",
    "printf '%s' tests | xargs -I{} uv run pytest {}",
    "nice -n 5 timeout 600 env -u VIRTUAL_ENV uv run pytest -q",
])
def test_wrapper_options_never_hide_the_check(command):
    info = shellscan.analyze(command)
    assert info.is_gate, command
    ex = Extractor()
    ex.feed(tool_use("Bash", {"command": command}, "g"))
    assert "g" in ex.state.pending_gates
    (h,) = ex.feed(tool_result("g", "3 passed in 0.1s"))
    assert h.kind == "gate_pass"


@pytest.mark.parametrize("command, head", [
    ("env -u VIRTUAL_ENV uv run pytest -q", ["pytest", "-q"]),
    ("env -C app -i -- pytest", ["pytest"]),
    ("timeout -s KILL 60 pytest -x", ["pytest", "-x"]),
    ("nice -n 5 pytest", ["pytest"]),
    ("sudo -u ci -g staff pytest", ["pytest"]),
    ("time -p pytest", ["pytest"]),
    ("xargs -n 1 -d '\\n' pytest", ["pytest"]),
    ("env -S 'pytest -q' tests", ["pytest", "-q", "tests"]),
])
def test_command_words_skips_wrapper_options(command, head):
    assert shellscan.command_words(shellscan._words(command)) == head


@pytest.mark.parametrize("command", [
    "env -u VIRTUAL_ENV",                # env alone just prints the environment
    "env -u VIRTUAL_ENV printenv",
    "command -v pytest",                 # a lookup, not a run
    "command -V pytest",
    "command -pv pytest",                # a lookup flag anywhere in the cluster
    "command -Vp pytest",
    "sudo -l pytest",                    # sudo list / validate / version: the command is not run
    "sudo -v",
    "sudo -V",
    "sudo --list pytest",
    "sudo -lu ci pytest",
    "timeout 60 sleep 1",
    "nice -n 5 make build",
    "sudo -u ci cat pytest.ini",
    "xargs -n 1 echo pytest",
    "env -u A git status && echo pytest",
])
def test_wrappers_around_non_checks_are_not_gates(command):
    assert not shellscan.analyze(command).is_gate, command


def test_env_wrapped_git_commit_is_still_a_commit():
    info = shellscan.analyze('env -u VIRTUAL_ENV git commit -qm "phase-1: todos"')
    assert info.is_commit and not info.is_gate
    assert shellscan.commit_subject('env -u VIRTUAL_ENV git commit -qm "phase-1: todos"') == "phase-1: todos"


def test_cd_after_env_wrapper_still_tracks_written_files():
    assert shellscan.analyze("cd app && env -u A uv run pytest > out.txt").written == ("app/out.txt",)
