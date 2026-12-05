"""Slice 2C — the Claude session snapshot (worker/claude_session.py) and checkpoint restore helpers."""

from __future__ import annotations

import io
import json
import tarfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from code0.storage import LocalBucket, session_key, state_key
from code0.worker import checkpoint, claude_session, workspace
from code0.worker.highlights import Extractor

SID = "0f8e7d6c-1111-4222-8333-944455556666"


def fake_build(**kw):
    base = dict(id="b_abcdefghij", title="Todo", brief="A todo list.", idea="x", phase1_path="add",
                assumptions=[], scope="phase1")
    base.update(kw)
    return SimpleNamespace(**base)


def _claude_home(tmp_path: Path, ws: Path) -> Path:
    """A ~/.claude with our session next to things a snapshot must never contain."""
    config = tmp_path / "claude-config"
    proj = claude_session.project_dir(ws, config)
    (proj / SID / "subagents").mkdir(parents=True)
    (proj / f"{SID}.jsonl").write_text('{"type": "user", "n": 1}\n')
    (proj / SID / "subagents" / "agent-a1.jsonl").write_text("{}\n")
    (proj / SID / "tool-results").mkdir()
    (proj / SID / "tool-results" / "r1.txt").write_text("big output")
    (proj / "other-session.jsonl").write_text("OTHER")
    (proj / "memory").mkdir()
    (proj / "memory" / "MEMORY.md").write_text("private")
    (config / ".credentials.json").write_text('{"claudeAiOauth": {"accessToken": "SECRET"}}')
    (config / "settings.json").write_text('{"env": {"TOKEN": "SECRET"}}')
    other = config / "projects" / "-some-other-project"
    other.mkdir(parents=True)
    (other / "x.jsonl").write_text("OTHER PROJECT")
    (proj / SID / "link.txt").symlink_to(config / ".credentials.json")
    return config


def test_encode_project_matches_the_cli_scheme(tmp_path):
    assert claude_session.encode_project("/data/workspaces/b_x1.y") == "-data-workspaces-b-x1-y"
    real = tmp_path.resolve()
    assert claude_session.encode_project(tmp_path) == "".join(
        c if c.isalnum() and c.isascii() else "-" for c in str(real))


def test_pack_contains_only_the_session_files(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    config = _claude_home(tmp_path, ws)
    dest = tmp_path / "s.tar.gz"
    assert claude_session.pack(SID, ws, dest, config) is True
    with tarfile.open(dest) as tar:
        names = sorted(tar.getnames())
        assert all(m.isfile() for m in tar.getmembers())
        blob = b"".join(tar.extractfile(m).read() for m in tar.getmembers())
    assert names == [f"{SID}.jsonl", f"{SID}/subagents/agent-a1.jsonl", f"{SID}/tool-results/r1.txt"]
    assert b"SECRET" not in blob and b"OTHER" not in blob and b"private" not in blob


def test_pack_without_transcript_or_with_bad_id_is_false(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    config = tmp_path / "cfg"
    assert claude_session.pack(SID, ws, tmp_path / "a.tgz", config) is False
    assert claude_session.pack("../../etc", ws, tmp_path / "b.tgz", config) is False
    assert not (tmp_path / "a.tgz").exists()


def test_unpack_into_a_different_cwd_and_reject_foreign_members(tmp_path):
    old_ws, new_ws = tmp_path / "old" / "ws", tmp_path / "new" / "ws"
    old_ws.mkdir(parents=True)
    new_ws.mkdir(parents=True)
    config = _claude_home(tmp_path, old_ws)
    dest = tmp_path / "s.tar.gz"
    claude_session.pack(SID, old_ws, dest, config)
    # append hostile members to the archive
    evil = tmp_path / "evil.tar.gz"
    with tarfile.open(dest) as src, tarfile.open(evil, "w:gz") as out:
        for m in src.getmembers():
            out.addfile(m, src.extractfile(m))
        for name in ("../../escape.txt", "/abs.txt", "other-session.jsonl", f"{SID}/../x.txt"):
            info = tarfile.TarInfo(name)
            info.size = 3
            out.addfile(info, io.BytesIO(b"bad"))
        link = tarfile.TarInfo(f"{SID}/link")
        link.type = tarfile.SYMTYPE
        link.linkname = "/etc/passwd"
        out.addfile(link)
    restored_home = tmp_path / "restored-home"
    path = claude_session.unpack(evil, SID, new_ws, restored_home)
    assert path == claude_session.project_dir(new_ws, restored_home) / f"{SID}.jsonl"
    assert path.read_text() == '{"type": "user", "n": 1}\n'
    files = sorted(p.relative_to(restored_home).as_posix() for p in restored_home.rglob("*")
                   if p.is_file() or p.is_symlink())
    proj = f"projects/{claude_session.encode_project(new_ws)}"
    assert files == [f"{proj}/{SID}.jsonl", f"{proj}/{SID}/subagents/agent-a1.jsonl",
                     f"{proj}/{SID}/tool-results/r1.txt"]
    assert not (tmp_path / "escape.txt").exists()
    assert claude_session.unpack(tmp_path / "missing.tgz", SID, new_ws, restored_home) is None


def test_find_transcript_falls_back_to_any_project_dir(tmp_path):
    config = tmp_path / "cfg"
    p = config / "projects" / "-shortened-name-abc123" / f"{SID}.jsonl"
    p.parent.mkdir(parents=True)
    p.write_text("x")
    assert claude_session.find_transcript(SID, tmp_path / "elsewhere", config) == p


def test_checkpoint_snapshots_session_and_restore_round_trip(settings, tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "home"))
    ws = workspace.prepare(fake_build(), "t", settings)
    bucket = LocalBucket(tmp_path / "bucket")
    sid = {"v": None}
    cp = checkpoint.Checkpointer(ws, "b_abcdefghij", bucket,
                                 lambda: {"claude_session_id": sid["v"], "last_seq": 1, "stage": "spec"})
    for i, msg in enumerate(["scaffold: a", "phase-1: b"]):
        (ws / f"f{i}.txt").write_text(str(i))
        workspace.git(ws, "add", "-A")
        workspace.git(ws, "commit", "-q", "-m", msg)
    workspace.git(ws, "branch", "side")
    assert cp.snapshot() is True
    assert not bucket.exists(session_key("b_abcdefghij"))      # no session yet
    sid["v"] = SID
    transcript = claude_session.project_dir(ws) / f"{SID}.jsonl"
    transcript.parent.mkdir(parents=True)
    transcript.write_text("line1\n")
    assert cp.snapshot() is True                                # refs same, transcript new → saved
    assert bucket.exists(session_key("b_abcdefghij"))
    assert cp.snapshot() is False                               # nothing changed
    with open(transcript, "a") as f:
        f.write("line2\n")
    assert cp.snapshot() is True
    state = json.loads(bucket.get_bytes(state_key("b_abcdefghij")))
    assert state["session_snapshot"] is True and state["head"] and state["claude_session_id"] == SID
    assert checkpoint.load_state(bucket, "b_abcdefghij")["head"] == state["head"]

    (ws / "uncommitted.txt").write_text("lost")
    checkpoint.restore_repo(ws, bucket, "b_abcdefghij")
    log = workspace.git(ws, "log", "--format=%s").stdout.split("\n")
    assert log[:2] == ["phase-1: b", "scaffold: a"]
    assert workspace.git(ws, "symbolic-ref", "--short", "HEAD").stdout.strip() == "main"
    assert "side" in workspace.git(ws, "branch").stdout
    assert not (ws / "uncommitted.txt").exists() and (ws / "f1.txt").read_text() == "1"
    assert workspace.git(ws, "status", "--porcelain").stdout == ""
    assert "phase-1: b" in checkpoint.commit_log(ws)

    claude_session.project_dir(ws).joinpath(f"{SID}.jsonl").unlink()
    assert checkpoint.restore_session(ws, bucket, "b_abcdefghij", SID) is True
    assert transcript.read_text() == "line1\nline2\n"
    assert checkpoint.restore_session(ws, bucket, "b_abcdefghij", None) is False
    assert checkpoint.restore_session(ws, LocalBucket(tmp_path / "empty"), "b_abcdefghij", SID) is False


def test_load_state_needs_both_state_and_bundle(tmp_path):
    bucket = LocalBucket(tmp_path / "bucket")
    assert checkpoint.load_state(bucket, "b_abcdefghij") is None
    bucket.put_bytes(state_key("b_abcdefghij"), b'{"claude_session_id": "s"}')
    assert checkpoint.load_state(bucket, "b_abcdefghij") is None       # no bundle
    assert checkpoint.has_checkpoint(bucket, "b_abcdefghij") is False


def test_restore_repo_without_bundle_raises(tmp_path, settings):
    from code0.storage import StorageError

    with pytest.raises(StorageError):
        checkpoint.restore_repo(tmp_path / "ws", LocalBucket(tmp_path / "b"), "b_abcdefghij")


def test_extractor_seed_suppresses_already_emitted_stages():
    seen = [
        {"kind": "stage", "detail": {"stage": "build_started"}},
        {"kind": "stage", "detail": {"stage": "spec"}},
        {"kind": "stage", "detail": {"stage": "spec", "milestone": "spec_written"}},
        {"kind": "commit", "detail": {}},
        {"kind": "stage", "detail": {"stage": "scaffold", "milestone": "skeleton_built"}},
        {"kind": "subagent", "detail": {"agent": "code-generator", "slice": 3}},
        {"kind": "stage", "detail": {"stage": "gate", "phase": 1}},
        {"kind": "stage", "detail": {"stage": "phase", "phase": 1, "milestone": "phase_1_committed"}},
        {"kind": "progress", "detail": {"done": 2, "total": 4}},
        {"kind": "note", "detail": {"milestone": "manifest"}},
    ]
    e = Extractor(resuming=True)
    e.seed(seen)
    st = e.state
    assert st.phase == 2 and st.slices == 3 and st.todo_done == 2 and st.gate_phase is None
    assert {"spec_written", "skeleton_built", "phase_1_committed", "committed", "manifest",
            "spec_started"} <= st.milestones
    e.quiet_next_init = True
    assert e.feed({"type": "system", "subtype": "init", "session_id": "s"}) == []

    def commit(tid, msg):
        e.feed({"type": "assistant", "message": {"content": [
            {"type": "tool_use", "id": tid, "name": "Bash", "input": {"command": f'git commit -m "{msg}"'}}]}})
        return e.feed({"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": tid, "content": f"[main abc1234] {msg}"}]}})

    assert [h.title for h in commit("t1", "scaffold: again")] == ["Saved progress: again"]
    assert [h.title for h in commit("t2", "phase-1: more")] == ["Saved progress: phase-1: more"]
    assert [h.title for h in commit("t3", "phase-2: next")][-1] == "Phase 2 committed"
    out = e.feed({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t4",
                  "name": "Task", "input": {"subagent_type": "code-generator", "description": "x"}}]}})
    assert out[0].title == "Building part 4: x"
    out = e.feed({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "t5",
                  "name": "Write", "input": {"file_path": "/w/code0.json"}}]}})
    assert out == []
    assert e.feed({"type": "system", "subtype": "init", "session_id": "s"})[0].kind == "resumed"
