"""Phase 5 slice 5F (H3): ``worker/wip.py`` — uncommitted work travels as ``refs/code0/wip`` in the
bundle (spec/agent.md §4.10 steps 2 and 5). Real git, no database."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from code0.storage.base import bundle_key
from code0.worker import wip
from code0.worker.workspace import git


def _repo(tmp_path: Path, name: str = "ws") -> Path:
    ws = tmp_path / name
    ws.mkdir()
    git(ws, "init", "-q", "-b", "main")
    git(ws, "config", "user.name", "t")
    git(ws, "config", "user.email", "t@t")
    git(ws, "config", "commit.gpgsign", "false")
    (ws / ".gitignore").write_text(".code0/\n.venv/\ndata/\n")
    (ws / "app.py").write_text("print('v1')\n")
    (ws / "old.txt").write_text("to be deleted\n")
    git(ws, "add", "-A")
    git(ws, "commit", "-q", "-m", "phase-1: app")
    return ws


def _out(ws: Path, *args: str) -> str:
    return git(ws, *args).stdout.strip()


def _dirty(ws: Path) -> None:
    (ws / "app.py").write_text("print('v2 — uncommitted')\n")          # modified
    (ws / "new_module.py").write_text("X = 1\n")                       # untracked
    (ws / "staged.txt").write_text("staged only\n")
    git(ws, "add", "staged.txt")                                       # staged in the real index
    (ws / "old.txt").unlink()                                          # deleted
    for ignored in (".code0", ".venv", "data"):
        (ws / ignored).mkdir()
        (ws / ignored / "junk").write_text("ignored\n")


def test_save_records_the_work_tree_without_touching_main_or_the_index(tmp_path):
    ws = _repo(tmp_path)
    head = _out(ws, "rev-parse", "HEAD")
    _dirty(ws)
    status_before = _out(ws, "status", "--porcelain")
    sha = wip.save(ws)
    assert sha and _out(ws, "rev-parse", wip.WIP_REF) == sha
    assert _out(ws, "rev-parse", "HEAD") == head == _out(ws, "rev-parse", "main")   # main untouched
    assert _out(ws, "status", "--porcelain") == status_before                         # index untouched
    assert _out(ws, "log", "-1", "--format=%s", sha) == wip.WIP_MESSAGE
    assert _out(ws, "rev-parse", f"{sha}^") == head
    files = set(_out(ws, "ls-tree", "-r", "--name-only", sha).splitlines())
    assert files == {".gitignore", "app.py", "new_module.py", "staged.txt"}        # old.txt deleted
    assert _out(ws, "show", f"{sha}:app.py") == "print('v2 — uncommitted')"
    assert not list((ws / ".git").glob("code0-wip-index-*"))                        # temp index gone


def test_clean_tree_saves_nothing_and_drops_a_stale_ref(tmp_path):
    ws = _repo(tmp_path)
    (ws / "x.txt").write_text("x")
    assert wip.save(ws)
    (ws / "x.txt").unlink()
    assert wip.save(ws) is None
    assert git(ws, "rev-parse", "--verify", "-q", wip.WIP_REF, check=False).returncode != 0


def test_no_commit_yet_saves_nothing(tmp_path):
    ws = tmp_path / "empty"
    ws.mkdir()
    git(ws, "init", "-q", "-b", "main")
    (ws / "a.txt").write_text("a")
    assert wip.save(ws) is None


def test_git_failure_is_not_fatal(tmp_path):
    assert wip.save(tmp_path / "not-a-repo-at-all") is None


def test_restore_brings_the_work_back_and_drops_the_ref(tmp_path):
    ws = _repo(tmp_path)
    head = _out(ws, "rev-parse", "HEAD")
    _dirty(ws)
    assert wip.save(ws)
    # a fresh workspace from the bundle: branches only (checkpoint.restore_repo), then fetch the ref
    bundle = tmp_path / "repo.bundle"
    git(ws, "bundle", "create", str(bundle), "--all")
    assert wip.WIP_REF in _out(ws, "bundle", "list-heads", str(bundle))
    fresh = tmp_path / "fresh"
    fresh.mkdir()
    git(fresh, "init", "-q", "-b", "main")
    git(fresh, "fetch", "-q", "--update-head-ok", str(bundle), "+refs/heads/*:refs/heads/*")
    git(fresh, "checkout", "-q", "-f", "main")
    (fresh / ".code0").mkdir()
    (fresh / ".code0" / "mcp.json").write_text("{}")       # rewritten by workspace.prepare: kept

    class Bucket:
        def get_file(self, key, dest):
            assert key == bundle_key("b_x")
            shutil.copyfile(bundle, dest)
            return True

    assert wip.fetch(fresh, Bucket(), "b_x") is True
    assert wip.restore(fresh) is True
    assert (fresh / "app.py").read_text() == "print('v2 — uncommitted')\n"
    assert (fresh / "new_module.py").read_text() == "X = 1\n"
    assert (fresh / "staged.txt").exists()
    assert not (fresh / "old.txt").exists()
    assert (fresh / ".code0" / "mcp.json").read_text() == "{}"
    assert _out(fresh, "rev-parse", "HEAD") == head                         # main has no wip commit
    assert "code0 wip" not in _out(fresh, "log", "--all", "--format=%s")
    assert git(fresh, "rev-parse", "--verify", "-q", wip.WIP_REF, check=False).returncode != 0
    # index = HEAD: the modification / deletion are unstaged, the new files untracked
    status = dict((line[3:], line[:2]) for line in git(fresh, "status", "--porcelain").stdout.splitlines())
    assert status == {"app.py": " M", "old.txt": " D", "new_module.py": "??", "staged.txt": "??"}


def test_restore_without_a_ref_is_a_no_op(tmp_path):
    ws = _repo(tmp_path)
    (ws / "app.py").write_text("local edit\n")
    assert wip.restore(ws) is False
    assert (ws / "app.py").read_text() == "local edit\n"


def test_a_tracked_file_that_is_now_ignored_survives_save_and_restore(tmp_path):
    """HEAD tracks data/seed.json, then ``.gitignore`` adds ``data/``: the wip tree must keep it (the
    temporary index is seeded from HEAD), or ``restore``'s ``read-tree -u --reset`` deletes it."""
    ws = tmp_path / "ws"
    ws.mkdir()
    git(ws, "init", "-q", "-b", "main")
    git(ws, "config", "user.name", "t")
    git(ws, "config", "user.email", "t@t")
    git(ws, "config", "commit.gpgsign", "false")
    (ws / "data").mkdir()
    (ws / "data" / "seed.json").write_text('{"seed": 1}\n')
    (ws / "app.py").write_text("v1\n")
    git(ws, "add", "-A")
    git(ws, "commit", "-q", "-m", "app + seed")
    (ws / ".gitignore").write_text("data/\n")
    git(ws, "add", ".gitignore")
    git(ws, "commit", "-q", "-m", "ignore data")
    (ws / "app.py").write_text("v2 wip\n")                       # the uncommitted edit
    sha = wip.save(ws)
    assert sha
    assert "data/seed.json" in _out(ws, "ls-tree", "-r", "--name-only", sha).splitlines()
    git(ws, "checkout", "-q", "--", "app.py")                    # back to HEAD, as a fresh workspace
    assert wip.restore(ws) is True
    assert (ws / "data" / "seed.json").read_text() == '{"seed": 1}\n'
    assert (ws / "app.py").read_text() == "v2 wip\n"
    status = git(ws, "status", "--porcelain").stdout.splitlines()
    assert status == [" M app.py"]                               # no deletion of data/seed.json


def test_restore_git_failure_is_logged_and_the_run_continues(tmp_path, caplog):
    """A broken wip ref (here: it points at a blob, so ``read-tree`` fails) → ``wip_restore_failed`` is
    logged, ``restore`` returns False instead of raising (the worker carries on without the wip), the work
    tree is untouched and the ref is dropped."""
    import logging

    ws = _repo(tmp_path)
    blob = subprocess.run(["git", "hash-object", "-w", "--stdin"], cwd=ws, input="not a tree\n",
                          capture_output=True, text=True, check=True).stdout.strip()
    git(ws, "update-ref", wip.WIP_REF, blob)
    caplog.set_level(logging.WARNING, logger="code0.worker")
    assert wip.restore(ws) is False
    assert any(r.getMessage() == "wip_restore_failed" for r in caplog.records)
    assert (ws / "app.py").read_text() == "print('v1')\n"
    assert git(ws, "status", "--porcelain").stdout == ""
    assert git(ws, "rev-parse", "--verify", "-q", wip.WIP_REF, check=False).returncode != 0


@pytest.mark.parametrize("case", ["no_ref_in_bundle", "no_bundle"])
def test_fetch_without_the_ref_or_bundle(tmp_path, case):
    ws = _repo(tmp_path)
    if case == "no_bundle":
        class Missing:
            def get_file(self, key, dest):
                return False

        assert wip.fetch(ws, Missing(), "b_x") is False
        return
    bundle = tmp_path / "plain.bundle"
    git(ws, "bundle", "create", str(bundle), "--all")

    class Bucket:
        def get_file(self, key, dest):
            shutil.copyfile(bundle, dest)
            return True

    assert wip.fetch(ws, Bucket(), "b_x") is False


def test_a_force_added_ignored_file_survives_save_and_restore(tmp_path):
    """5G follow-up (b): the agent force-added an ignored file (``git add -f data/schema.sql``) without
    committing it. The temporary index is seeded from a copy of the real index, so the wip tree keeps it
    (a HEAD-seeded index + ``add -A`` would skip it as ignored)."""
    ws = _repo(tmp_path)
    (ws / "data").mkdir()
    (ws / "data" / "schema.sql").write_text("create table todo (id int);\n")
    git(ws, "add", "-f", "data/schema.sql")
    (ws / "data" / "junk.db").write_text("ignored, never added\n")
    index_before = (ws / ".git" / "index").read_bytes()
    sha = wip.save(ws)
    assert sha
    files = _out(ws, "ls-tree", "-r", "--name-only", sha).splitlines()
    assert "data/schema.sql" in files and "data/junk.db" not in files
    assert (ws / ".git" / "index").read_bytes() == index_before            # real index untouched
    fresh = _restored_from_bundle(tmp_path, ws)
    assert wip.restore(fresh) is True
    assert (fresh / "data" / "schema.sql").read_text() == "create table todo (id int);\n"
    assert not (fresh / "data" / "junk.db").exists()


def test_save_without_an_index_seeds_from_head(tmp_path):
    """No ``.git/index`` (e.g. a fresh clone's index removed): fall back to ``read-tree HEAD``."""
    ws = _repo(tmp_path)
    (ws / ".git" / "index").unlink()
    (ws / "app.py").write_text("print('v3')\n")
    sha = wip.save(ws)
    assert sha
    assert set(_out(ws, "ls-tree", "-r", "--name-only", sha).splitlines()) == {".gitignore", "app.py",
                                                                               "old.txt"}
    assert _out(ws, "show", f"{sha}:app.py") == "print('v3')"


class _CountingBucket:
    def __init__(self, bundle: Path):
        self.bundle = bundle
        self.downloads: list[str] = []

    def get_file(self, key, dest):
        self.downloads.append(key)
        shutil.copyfile(self.bundle, dest)
        return True


def _restored_from_bundle(tmp_path: Path, ws: Path, name: str = "fresh", *,
                          with_wip: bool = True) -> Path:
    """``checkpoint.restore_repo`` into a new workspace from a bundle of ``ws`` (one download)."""
    from code0.worker import checkpoint

    bundle = tmp_path / f"{name}.bundle"
    git(ws, "bundle", "create", str(bundle), "--all")
    bucket = _CountingBucket(bundle)
    fresh = tmp_path / name
    checkpoint.restore_repo(fresh, bucket, "b_x", with_wip=with_wip)
    assert bucket.downloads == [bundle_key("b_x")]
    return fresh


def test_restore_repo_fetches_the_wip_ref_with_the_branches_in_one_download(tmp_path):
    """5G follow-up (a): ``checkpoint.restore_repo`` brings ``refs/code0/wip`` when the bundle has it;
    ``wip.fetch`` then finds it and downloads nothing."""
    ws = _repo(tmp_path)
    head = _out(ws, "rev-parse", "HEAD")
    _dirty(ws)
    sha = wip.save(ws)
    fresh = _restored_from_bundle(tmp_path, ws)
    assert _out(fresh, "rev-parse", wip.WIP_REF) == sha
    assert _out(fresh, "rev-parse", "HEAD") == head and _out(fresh, "status", "--porcelain") == ""

    class NoDownload:
        def get_file(self, key, dest):
            raise AssertionError("wip.fetch must not download the bundle a second time")

    assert wip.fetch(fresh, NoDownload(), "b_x") is True
    assert wip.restore(fresh) is True
    assert (fresh / "new_module.py").read_text() == "X = 1\n"


def test_restore_repo_leaves_the_wip_ref_out_unless_asked(tmp_path):
    """5G audit L2: only the after-limit start applies the wip, so only it fetches the ref — a crash
    resume / retry restore leaves it out and it can't ride along in later bundles."""
    ws = _repo(tmp_path)
    head = _out(ws, "rev-parse", "HEAD")
    _dirty(ws)
    assert wip.save(ws)
    fresh = _restored_from_bundle(tmp_path, ws, with_wip=False)
    assert git(fresh, "rev-parse", "--verify", "-q", wip.WIP_REF, check=False).returncode != 0
    assert _out(fresh, "rev-parse", "HEAD") == head and _out(fresh, "status", "--porcelain") == ""
    again = tmp_path / "again.bundle"
    git(fresh, "bundle", "create", str(again), "--all")
    assert wip.WIP_REF not in _out(fresh, "bundle", "list-heads", str(again))


def test_restore_repo_from_a_bundle_without_the_wip_ref(tmp_path):
    ws = _repo(tmp_path)
    fresh = _restored_from_bundle(tmp_path, ws)
    assert git(fresh, "rev-parse", "--verify", "-q", wip.WIP_REF, check=False).returncode != 0
    assert wip.restore(fresh) is False


def test_module_is_db_free():
    out = subprocess.run(
        [sys.executable, "-c", "import sys, code0.worker.wip; "
                         "print(any(m in sys.modules for m in ('code0.db.engine', 'psycopg')))"],
        capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "False"
