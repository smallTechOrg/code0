"""Workspace preparation (§4.1) and repo checkpoints to the local bucket (spec/data.md)."""

from __future__ import annotations

import json
import stat
import subprocess
from types import SimpleNamespace

import pytest

from code0.storage import LocalBucket, StorageError, bundle_key, state_key
from code0.worker import checkpoint, workspace


def fake_build(**kw):
    base = dict(id="b_abcdefghij", title="Todo list", brief="A todo list.", idea="todo idea",
                phase1_path="add a todo", assumptions=["single user"], scope="phase1")
    base.update(kw)
    return SimpleNamespace(**base)


def test_prepare_creates_repo_brief_mcp_and_gitignore(settings):
    ws = workspace.prepare(fake_build(), "tok-123", settings)
    assert ws == settings.data_path / "workspaces" / "b_abcdefghij"
    head = subprocess.run(["git", "symbolic-ref", "HEAD"], cwd=ws, capture_output=True, text=True)
    assert head.stdout.strip() == "refs/heads/main"
    brief = (ws / ".code0" / "brief.md").read_text()
    assert "# Todo list" in brief and "A todo list." in brief and "- single user" in brief
    assert "scope: phase1" in brief
    mcp_path = ws / ".code0" / "mcp.json"
    assert stat.S_IMODE(mcp_path.stat().st_mode) == 0o600
    server = json.loads(mcp_path.read_text())["mcpServers"]["code0"]
    assert server["args"] == ["-P", "-m", "code0.askbridge"]
    assert server["env"]["CODE0_BUILD_ID"] == "b_abcdefghij" and server["env"]["CODE0_BUILD_TOKEN"] == "tok-123"
    assert server["env"]["CODE0_API_URL"] == settings.effective_internal_url
    assert set((ws / ".gitignore").read_text().split()) == {".code0/", ".env"}


def test_prepare_is_idempotent_and_keeps_gitignore_lines(settings):
    ws = workspace.prepare(fake_build(), "t1", settings)
    (ws / ".gitignore").write_text("data/\n.env\n")
    (ws / "x.txt").write_text("keep")
    ws2 = workspace.prepare(fake_build(), "t2", settings)
    assert ws2 == ws and (ws / "x.txt").read_text() == "keep"
    assert (ws / ".gitignore").read_text().splitlines() == ["data/", ".env", ".code0/"]
    assert json.loads((ws / ".code0" / "mcp.json").read_text())["mcpServers"]["code0"]["env"][
        "CODE0_BUILD_TOKEN"] == "t2"


def _commit(ws, name, text="x"):
    (ws / name).write_text(text)
    workspace.git(ws, "add", "-A")
    workspace.git(ws, "commit", "-q", "-m", f"add {name}")


def test_snapshot_skips_without_commits_then_bundles_on_change(settings, tmp_path):
    ws = workspace.prepare(fake_build(), "t", settings)
    bucket = LocalBucket(tmp_path / "bucket")
    cp = checkpoint.Checkpointer(ws, "b_abcdefghij", bucket, lambda: {"claude_session_id": "s", "last_seq": 3,
                                                                       "stage": "spec"})
    assert cp.snapshot() is False and not bucket.exists(bundle_key("b_abcdefghij"))
    _commit(ws, "a.txt")
    assert cp.snapshot() is True
    assert cp.snapshot() is False          # refs unchanged → skipped
    assert cp.snapshot(force=True) is True
    _commit(ws, "b.txt")
    assert cp.snapshot() is True and cp.count == 3
    state = json.loads(bucket.get_bytes(state_key("b_abcdefghij")))
    assert state["claude_session_id"] == "s" and state["last_seq"] == 3 and state["stage"] == "spec"
    assert "updated_at" in state
    bundle = tmp_path / "r.bundle"
    assert bucket.get_file(bundle_key("b_abcdefghij"), bundle)
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "-q", str(bundle), str(clone)], check=True)
    assert (clone / "a.txt").exists() and (clone / "b.txt").exists()
    assert not (clone / ".code0").exists()  # the token file is never in the repo
    assert not any((settings.data_path / "tmp").iterdir())


def test_snapshot_retries_three_times_then_storage_error(settings, tmp_path, monkeypatch):
    ws = workspace.prepare(fake_build(), "t", settings)
    _commit(ws, "a.txt")
    calls = []

    class Flaky(LocalBucket):
        def put_file(self, key, src):
            calls.append(key)
            if len(calls) < 3:
                raise OSError("transient")
            return super().put_file(key, src)

    sleeps = []
    cp = checkpoint.Checkpointer(ws, "b_abcdefghij", Flaky(tmp_path / "b"), sleep=sleeps.append)
    assert cp.snapshot() is True and len(calls) == 3 and sleeps == [1.0, 2.0]

    class Broken(LocalBucket):
        def put_file(self, key, src):
            raise OSError("down")

    cp2 = checkpoint.Checkpointer(ws, "b_abcdefghij", Broken(tmp_path / "c"), sleep=lambda s: None)
    with pytest.raises(StorageError):
        cp2.snapshot()


def test_due_after_periodic_interval(settings, monkeypatch):
    ws = workspace.prepare(fake_build(), "t", settings)
    cp = checkpoint.Checkpointer(ws, "b_abcdefghij", LocalBucket(settings.data_path / "bucket"))
    assert not cp.due()
    monkeypatch.setattr(checkpoint, "PERIODIC_S", 0.0)
    assert cp.due()
