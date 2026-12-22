"""R4-D required test 3 — ``worker.ask.extract_tree`` (safe extraction of the snapshot) and ``cited_files``
(spec/agent.md §4.12 steps 2 and 4)."""

from __future__ import annotations

import io
import tarfile
from pathlib import Path

import pytest

from code0.worker import ask
from code0.worker.ask import ExtractError, cited_files, extract_tree, extract_tree_stats

TOO_BIG = "This repository is too big to read here."


def _tar(path: Path, members: list[tuple[tarfile.TarInfo, bytes | None]]) -> Path:
    with tarfile.open(path, "w:gz") as tar:
        for info, data in members:
            tar.addfile(info, io.BytesIO(data) if data is not None else None)
    return path


def _file(name: str, data: bytes = b"x") -> tuple[tarfile.TarInfo, bytes]:
    info = tarfile.TarInfo(name)
    info.size = len(data)
    return info, data


def _special(name: str, type_: bytes, link: str = "") -> tuple[tarfile.TarInfo, None]:
    info = tarfile.TarInfo(name)
    info.type = type_
    info.linkname = link
    return info, None


def _dir(name: str) -> tuple[tarfile.TarInfo, None]:
    info = tarfile.TarInfo(name)
    info.type = tarfile.DIRTYPE
    return info, None


def test_regular_files_and_directories_land_under_the_target_only(tmp_path):
    archive = _tar(tmp_path / "t.tar.gz", [_dir("greet"), _file("greet/app.py", b"print(1)\n"),
                                           _file("README.md", b"hi\n")])
    dest = tmp_path / "repo"
    assert extract_tree(archive, dest) == 3
    assert (dest / "greet" / "app.py").read_bytes() == b"print(1)\n"
    assert (dest / "README.md").read_text() == "hi\n"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["repo", "t.tar.gz"]
    assert not (dest / ".git").exists()


@pytest.mark.parametrize("member", [
    _special("link", tarfile.SYMTYPE, "/etc/passwd"),
    _special("hard", tarfile.LNKTYPE, "README.md"),
    _special("dev", tarfile.CHRTYPE),
    _special("fifo", tarfile.FIFOTYPE),
    _file("/abs/evil.txt"),
    _file("../escape.txt"),
    _file("a/../../escape.txt"),
    _file("a/./../../escape2.txt"),
], ids=["symlink", "hardlink", "device", "fifo", "absolute", "dotdot", "nested-dotdot", "dot-dotdot"])
def test_unsafe_members_are_skipped_and_counted(tmp_path, member):
    archive = _tar(tmp_path / "t.tar.gz", [_file("ok.txt", b"ok"), member])
    dest = tmp_path / "out" / "repo"
    written, skipped = extract_tree_stats(archive, dest)
    assert (written, skipped) == (1, 1)
    assert sorted(p.name for p in dest.rglob("*")) == ["ok.txt"]
    assert not (tmp_path / "escape.txt").exists() and not (tmp_path / "out" / "escape.txt").exists()
    assert not Path("/abs/evil.txt").exists()
    assert extract_tree(archive, tmp_path / "again") == 1


def test_a_repos_own_claude_config_is_never_extracted(tmp_path):
    archive = _tar(tmp_path / "t.tar.gz", [
        _dir(".claude"), _file(".claude/settings.json", b'{"hooks": {}}'), _file(".mcp.json", b"{}"),
        _file("sub/.claude/settings.json", b"{}"), _file("ok.txt", b"ok")])
    dest = tmp_path / "repo"
    written, skipped = extract_tree_stats(archive, dest)
    assert not (dest / ".claude").exists() and not (dest / ".mcp.json").exists()
    assert (dest / "ok.txt").exists() and skipped == 3 and written == 2   # ok.txt + sub/.claude/… (only the root config is skipped)


def test_a_file_cannot_be_written_through_an_earlier_symlink(tmp_path):
    archive = _tar(tmp_path / "t.tar.gz", [_special("evil", tarfile.SYMTYPE, str(tmp_path / "outside")),
                                           _file("evil/pwned.txt", b"x")])
    dest = tmp_path / "repo"
    (tmp_path / "outside").mkdir()
    extract_tree(archive, dest)
    assert not (tmp_path / "outside" / "pwned.txt").exists()
    assert not (dest / "evil").is_symlink()


def test_more_than_50000_members_is_too_big(tmp_path):
    members = [_file(f"d/f{i}.txt", b"") for i in range(ask.MAX_MEMBERS + 1)]
    archive = _tar(tmp_path / "t.tar.gz", members)
    with pytest.raises(ExtractError, match=TOO_BIG):
        extract_tree(archive, tmp_path / "repo")


def test_exactly_50000_members_is_fine(tmp_path):
    archive = _tar(tmp_path / "t.tar.gz", [_file(f"f{i}.txt", b"") for i in range(ask.MAX_MEMBERS)])
    assert extract_tree(archive, tmp_path / "repo") == ask.MAX_MEMBERS


def test_more_than_the_byte_cap_extracted_is_too_big(tmp_path, monkeypatch):
    assert ask.MAX_BYTES == 1024 ** 3
    monkeypatch.setattr(ask, "MAX_BYTES", 1000)
    archive = _tar(tmp_path / "t.tar.gz", [_file("a.bin", b"a" * 600), _file("b.bin", b"b" * 600)])
    with pytest.raises(ExtractError, match=TOO_BIG):
        extract_tree(archive, tmp_path / "repo")


def test_the_cap_counts_what_is_written_not_what_the_header_claims(tmp_path, monkeypatch):
    monkeypatch.setattr(ask, "MAX_BYTES", 1000)
    info = tarfile.TarInfo("lie.bin")
    info.size = 10          # header says 10 bytes; ``_file`` data below is 10 bytes — a small file passes
    archive = _tar(tmp_path / "t.tar.gz", [(info, b"0123456789")])
    assert extract_tree(archive, tmp_path / "repo") == 1


def test_a_broken_archive_is_an_extract_error(tmp_path):
    bad = tmp_path / "bad.tar.gz"
    bad.write_bytes(b"not a tarball")
    with pytest.raises(ExtractError):
        extract_tree(bad, tmp_path / "repo")


# ---- cited_files ---------------------------------------------------------------------------------------------


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    (root / "greet").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "greet" / "app.py").write_text("x\n")
    (root / "tests" / "test_app.py").write_text("x\n")
    (root / "README.md").write_text("x\n")
    (root / "docs").mkdir()
    return root


def test_cited_files_finds_backticked_and_bare_paths_with_lines(repo):
    answer = ("/api/greet is in `greet/app.py:12`, tested by tests/test_app.py and described in README.md:3.")
    assert cited_files(answer, repo) == [
        {"path": "greet/app.py", "line": 12}, {"path": "tests/test_app.py", "line": None},
        {"path": "README.md", "line": 3}]


def test_cited_files_drops_names_that_do_not_exist_or_are_not_regular_files(repo):
    answer = "See greet/missing.py, e.g. docs, ../outside.py and /etc/passwd and greet/app.py."
    assert cited_files(answer, repo) == [{"path": "greet/app.py", "line": None}]


def test_cited_files_dedupes_keeps_the_first_line_and_stops_at_twenty(repo):
    assert cited_files("greet/app.py greet/app.py:7 greet/app.py:9", repo) == [{"path": "greet/app.py", "line": 7}]
    for i in range(30):
        (repo / f"f{i:02d}.txt").write_text("x")
    answer = " ".join(f"f{i:02d}.txt" for i in range(30))
    got = cited_files(answer, repo)
    assert [c["path"] for c in got] == [f"f{i:02d}.txt" for i in range(20)]


def test_cited_files_ignores_a_symlink_that_leaves_the_directory(repo, tmp_path):
    (tmp_path / "secret.txt").write_text("s")
    (repo / "link.txt").symlink_to(tmp_path / "secret.txt")
    assert cited_files("link.txt", repo) == []


def test_cited_files_normalises_a_leading_dot_slash(repo):
    assert cited_files("./greet/app.py:2.", repo) == [{"path": "greet/app.py", "line": 2}]


def test_the_ask_worker_never_loads_the_database_engine_or_a_driver():
    """spec/agent.md §4.12: ``worker/ask.py`` imports no DB code (the §4.9 rule)."""
    import os
    import subprocess
    import sys

    env = {k: v for k, v in os.environ.items() if k not in ("CODE0_DATABASE_URL", "CODE0_TEST_DATABASE_URL")}
    code = ("import sys\n"
            "for m in ('code0.db.engine', 'code0.builds.queue', 'code0.builds.worker_ops'):\n"
            "    sys.modules[m] = None\n"
            "import code0.worker.ask, code0.worker.api, code0.worker.__main__\n"
            "bad = sorted(m for m in sys.modules if m.split('.')[0] in ('psycopg', 'psycopg2', 'asyncpg'))\n"
            "print(bad); sys.exit(1 if bad else 0)")
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
