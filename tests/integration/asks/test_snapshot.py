"""R4-D required test 2 — ``repo.clone.snapshot_tree`` against the fake GitHub (REST + git smart HTTP):
``asks/<id>/tree.tar.gz`` holds the files of ``acme-org/greeter`` and nothing else; depth-1 clone argv; the
head sha is recorded; a second ask of the same head copies server-side (no ``git-upload-pack``); a new commit
means a fresh clone; the token appears in no argv and no log line."""

from __future__ import annotations

import io
import logging
import os
import subprocess
import tarfile
from pathlib import Path

import pytest

from code0.config import get_settings
from code0.export.github import HttpGitHubClient
from code0.repo import clone
from code0.storage import get_storage
from code0.storage.base import ask_tree_key

APP = Path(__file__).resolve().parents[2] / "fixtures" / "repo_pyapp"
REPO = "acme-org/greeter"
ASK1, ASK2, ASK3 = "a_aaaaaaaaaa", "a_bbbbbbbbbb", "a_cccccccccc"
GIT_ENV = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@example.com", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}


@pytest.fixture
def world(fake_github):
    fake_github.seed_repo(REPO, APP)
    settings = get_settings()
    client = HttpGitHubClient(fake_github.token, settings.github_api_url)
    return fake_github, client, settings


def _info(client):
    info = client.get_repo(REPO)
    assert info is not None
    return info


def _members(storage, ask_id, tmp_path):
    data = storage.get_bytes(ask_tree_key(ask_id))
    assert data is not None
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as tar:
        return tar.getmembers()


def _fixture_files() -> set[str]:
    out = set()
    for p in APP.rglob("*"):
        rel = p.relative_to(APP)
        if p.is_file() and not {".git", "__pycache__", ".venv"} & set(rel.parts):
            out.add(str(rel))
    return out


def _upload_packs(gh) -> list:
    return [r for r in gh.requests if r[1].endswith("/git-upload-pack")]


def test_the_snapshot_holds_exactly_the_files_of_the_repo(world, tmp_path):
    gh, client, settings = world
    storage = get_storage()
    result = clone.snapshot_tree(client, _info(client), ASK1, storage, settings)
    assert result.base_branch == "main" and result.base_sha == gh.ref(REPO, "refs/heads/main")
    assert result.reused is False and result.size_bytes > 0
    members = _members(storage, ASK1, tmp_path)
    files = {m.name for m in members if m.isfile()}
    assert files == _fixture_files()
    assert all(not m.issym() and not m.islnk() and not m.isdev() for m in members)
    assert not any(m.name.startswith(("/", "./")) or ".git" in Path(m.name).parts for m in members)
    assert "greet/app.py" in files and "tests/test_app.py" in files
    assert not (settings.data_path / "tmp" / f"ask-{ASK1}").exists()


def test_the_clone_is_depth_one_single_branch_without_tags_and_the_token_is_not_in_argv(world, monkeypatch, caplog):
    gh, client, settings = world
    seen: list[list[str]] = []
    real = clone.run_git

    def recording(argv, *, cwd, env, timeout):
        seen.append(list(argv))
        return real(argv, cwd=cwd, env=env, timeout=timeout)

    monkeypatch.setattr(clone, "run_git", recording)
    caplog.set_level(logging.DEBUG)
    clone.snapshot_tree(client, _info(client), ASK1, get_storage(), settings)
    [clone_argv] = [a for a in seen if a[:2] == ["git", "clone"]]
    assert clone_argv[:9] == ["git", "clone", "--depth", "1", "--single-branch", "--branch", "main", "--no-tags",
                              "--quiet"]
    assert any("ls-remote" in a for a in seen) and any(a[:2] == ["git", "archive"] for a in seen)
    for argv in seen:
        assert not any(gh.token in a or "Authorization" in a or "x-access-token" in a for a in argv)
    assert gh.token not in caplog.text


def test_a_second_ask_of_the_same_head_is_copied_not_cloned(world):
    gh, client, settings = world
    storage = get_storage()
    first = clone.snapshot_tree(client, _info(client), ASK1, storage, settings)
    packs = len(_upload_packs(gh))
    assert packs >= 1
    again = clone.snapshot_tree(client, _info(client), ASK2, storage, settings,
                                reuse_from=lambda sha: ASK1 if sha == first.base_sha else None)
    assert again.reused is True and again.base_sha == first.base_sha
    assert len(_upload_packs(gh)) == packs                              # no second clone
    assert storage.get_bytes(ask_tree_key(ASK2)) == storage.get_bytes(ask_tree_key(ASK1))


def test_a_new_commit_on_main_means_a_fresh_clone(world, tmp_path):
    gh, client, settings = world
    storage = get_storage()
    first = clone.snapshot_tree(client, _info(client), ASK1, storage, settings)
    packs = len(_upload_packs(gh))
    work = tmp_path / "work"
    subprocess.run(["git", "clone", "-q", str(gh.bare_path(REPO)), str(work)], check=True, env=GIT_ENV)
    (work / "NEW.md").write_text("new\n")
    subprocess.run(["git", "add", "-A"], cwd=work, check=True, env=GIT_ENV)
    subprocess.run(["git", "commit", "-q", "-m", "more"], cwd=work, check=True, env=GIT_ENV)
    subprocess.run(["git", "push", "-q", "origin", "HEAD:main"], cwd=work, check=True, env=GIT_ENV)
    assert gh.ref(REPO, "refs/heads/main") != first.base_sha
    second = clone.snapshot_tree(client, _info(client), ASK2, storage, settings,
                                 reuse_from=lambda sha: ASK1 if sha == first.base_sha else None)
    assert second.reused is False and second.base_sha == gh.ref(REPO, "refs/heads/main")
    assert len(_upload_packs(gh)) > packs
    assert "NEW.md" in {m.name for m in _members(storage, ASK2, tmp_path)}


def test_too_big_an_archive_is_refused_and_nothing_is_stored(world, monkeypatch):
    gh, client, settings = world
    object.__setattr__(settings, "repo_max_mb", 0)
    from code0.errors import AppError

    with pytest.raises(AppError) as exc:
        clone.snapshot_tree(client, _info(client), ASK3, get_storage(), settings)
    assert exc.value.detail["reason"] == "repo_too_big"
    assert get_storage().get_bytes(ask_tree_key(ASK3)) is None
    assert not (settings.data_path / "tmp" / f"ask-{ASK3}").exists()


def test_an_empty_repo_is_refused(world):
    gh, client, settings = world
    gh.stub_repo("acme-org/empty")
    from code0.errors import AppError

    info = client.get_repo("acme-org/empty")
    with pytest.raises(AppError) as exc:
        clone.snapshot_tree(client, info, ASK3, get_storage(), settings)
    assert exc.value.detail["reason"] in ("repo_empty", "clone_failed")


def test_a_third_concurrent_clone_is_refused(world):
    gh, client, settings = world
    held = [clone._slots.acquire(blocking=False) for _ in range(clone.MAX_CLONES)]
    try:
        from code0.errors import AppError

        with pytest.raises(AppError) as exc:
            clone.snapshot_tree(client, _info(client), ASK3, get_storage(), settings)
        assert exc.value.message == clone.BUSY and exc.value.status == 503
    finally:
        for ok in held:
            if ok:
                clone._slots.release()
