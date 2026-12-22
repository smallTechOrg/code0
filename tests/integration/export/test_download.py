"""Slice 4E — ``GET /api/builds/{id}/download.zip`` (spec/api.md → Phase 4). Real app over ASGI, real
Postgres, real git bundles in the real ``LocalBucket``."""

from __future__ import annotations

import io
import os
import stat
import zipfile

from code0.db.engine import session_scope
from code0.db.models import Build
from code0.export import download
from code0.storage import bundle_key, get_storage

from .conftest import FIXTURES, git


async def _get(client, who, build_id):
    return await client.get(f"/api/builds/{build_id}/download.zip", headers=who.h)


def _zip(resp) -> zipfile.ZipFile:
    return zipfile.ZipFile(io.BytesIO(resp.content))


def _tmp_dirs(settings) -> list[str]:
    tmp = settings.data_path / "tmp"
    return sorted(p.name for p in tmp.iterdir()) if tmp.exists() else []


async def test_viewer_downloads_a_zip_of_head_with_code0_json(client, sign_in_tenant, lineage,
                                                              settings):
    viewer = sign_in_tenant("viewer")
    r1 = lineage.root(extra={".code0/state.json": "{}", "docs/notes.md": "notes\n"})
    resp = await _get(client, viewer, r1.build.id)
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"] == "application/zip"
    assert resp.headers["content-disposition"] == 'attachment; filename="item-list-r1.zip"'
    assert resp.headers["cache-control"] == "private, no-store"
    z = _zip(resp)
    assert z.testzip() is None
    names = z.namelist()
    assert all(n.startswith("item-list/") for n in names)
    assert "item-list/code0.json" in names and "item-list/docs/notes.md" in names
    assert z.read("item-list/code0.json") == (FIXTURES / "mvp_fastapi" / "code0.json").read_bytes()
    assert not any("/.git/" in n or n.endswith("/.git") for n in names)
    assert not any(n.startswith("item-list/.code0") for n in names)
    # exactly the committed files of HEAD (minus .code0/)
    tracked = sorted(f"item-list/{p}" for p in git(r1.repo, "ls-files").splitlines()
                     if not p.startswith(".code0/"))
    assert sorted(names) == tracked
    for n in names:
        assert z.read(n) == git_show_bytes(r1.repo, n.split("/", 1)[1])
    assert "download-" not in " ".join(_tmp_dirs(settings))   # temp clone removed


def git_show_bytes(repo, path) -> bytes:
    import subprocess

    from .conftest import GIT_ENV

    return subprocess.run(["git", "show", f"HEAD:{path}"], cwd=repo, env=GIT_ENV, check=True,
                          capture_output=True).stdout


async def test_download_of_revision_2_is_its_own_head(client, sign_in_tenant, lineage):
    viewer = sign_in_tenant("viewer")
    r1 = lineage.root()
    r2 = lineage.revise(r1, {"FOOTER.md": "hello footer\n"})
    resp = await _get(client, viewer, r2.build.id)
    assert resp.status_code == 200
    assert resp.headers["content-disposition"] == 'attachment; filename="item-list-r2.zip"'
    z = _zip(resp)
    assert z.read("item-list/FOOTER.md") == b"hello footer\n"
    resp1 = await _get(client, viewer, r1.build.id)
    assert "item-list/FOOTER.md" not in _zip(resp1).namelist()


async def test_download_is_tenant_scoped_and_needs_sign_in(client, sign_in_tenant, lineage):
    r1 = lineage.root()
    acme = sign_in_tenant("admin", tenant="acme")
    resp = await _get(client, acme, r1.build.id)
    assert resp.status_code == 404 and resp.json()["error"]["code"] == "not_found"
    resp = await client.get(f"/api/builds/{r1.build.id}/download.zip")
    assert resp.status_code == 401
    resp = await _get(client, sign_in_tenant("viewer"), "b_doesnotexist")
    assert resp.status_code == 404


async def test_no_bundle_is_404(client, sign_in_tenant, lineage, make_build):
    viewer = sign_in_tenant("viewer")
    nocode = lineage.root(status="failed", bundle=False)
    resp = await _get(client, viewer, nocode.build.id)
    assert resp.status_code == 404
    assert resp.json()["error"]["message"] == "This build has no code to download yet."
    intake = make_build(status="intake")
    assert (await _get(client, viewer, intake.id)).status_code == 404


async def test_symlinks_are_left_out_and_exec_bits_kept(client, sign_in_tenant, lineage, tmp_path):
    viewer = sign_in_tenant("viewer")
    r1 = lineage.root()
    os.symlink("/etc/passwd", r1.repo / "passwd-link")
    os.symlink("app", r1.repo / "app-link")
    script = r1.repo / "run.sh"
    script.write_text("#!/bin/sh\necho hi\n")
    script.chmod(0o755)
    git(r1.repo, "add", "-A")
    git(r1.repo, "commit", "-q", "-m", "links")
    lineage.store(r1.build.id, r1.repo)
    resp = await _get(client, viewer, r1.build.id)
    assert resp.status_code == 200
    z = _zip(resp)
    names = z.namelist()
    assert "item-list/passwd-link" not in names and "item-list/app-link" not in names
    for info in z.infolist():
        assert not stat.S_ISLNK(info.external_attr >> 16)
    assert (z.getinfo("item-list/run.sh").external_attr >> 16) & 0o111
    assert not (z.getinfo("item-list/code0.json").external_attr >> 16) & 0o111


async def test_crafted_tree_cannot_zip_slip(client, sign_in_tenant, lineage, tmp_path):
    """A hand-made bundle whose tree holds a ``..`` directory, a backslash name and a submodule (git's
    fsck only warns about ``..``): those entries are left out of the zip; everything else is there."""
    viewer = sign_in_tenant("viewer")
    r1 = lineage.root()
    repo = r1.repo
    blob = git(repo, "hash-object", "-w", "--stdin", input=b"evil\n")
    head_tree = git(repo, "rev-parse", "HEAD^{tree}")
    listing = git(repo, "ls-tree", head_tree) + "\n"
    evil_dir = git(repo, "mktree", input=f"100644 blob {blob}\tevil\n".encode())
    head = git(repo, "rev-parse", "HEAD")

    def commit(entries: str) -> None:
        tree = git(repo, "mktree", input=(listing + entries).encode())
        c = git(repo, "commit-tree", tree, "-p", head, "-m", "crafted")
        git(repo, "update-ref", "refs/heads/main", c)
        lineage.store(r1.build.id, repo)

    commit(f"040000 tree {evil_dir}\t..\n100644 blob {blob}\tback\\slash\n"
           f"160000 commit {head}\tsub\n")
    assert "../evil" in git(repo, "ls-tree", "-r", "--name-only", "HEAD").splitlines()
    resp = await _get(client, viewer, r1.build.id)
    assert resp.status_code == 200, resp.text
    z = _zip(resp)
    names = z.namelist()
    assert "item-list/code0.json" in names
    assert not any("\\" in n or ".." in n or n.endswith("/sub") for n in names)
    assert sorted(names) == sorted(f"item-list/{p}" for p in
                                   git(repo, "ls-tree", "-r", "--name-only", head).splitlines())
    # extracting it with Python's zipfile stays inside the target directory
    out = tmp_path / "unzipped"
    z.extractall(out)
    assert not (tmp_path / "evil").exists()


async def test_too_big_is_refused_before_streaming(client, sign_in_tenant, lineage, monkeypatch,
                                                   settings):
    viewer = sign_in_tenant("viewer")
    r1 = lineage.root()
    monkeypatch.setattr(download, "DOWNLOAD_MAX_BYTES", 100)
    resp = await _get(client, viewer, r1.build.id)
    assert resp.status_code == 409
    assert resp.json()["error"]["message"] == "This repo is too big to download here."
    monkeypatch.setattr(download, "DOWNLOAD_MAX_BYTES", 10**9)
    monkeypatch.setattr(download, "DOWNLOAD_MAX_FILES", 2)
    assert (await _get(client, viewer, r1.build.id)).status_code == 409
    assert not any(n.startswith("download-") for n in _tmp_dirs(settings))


async def test_large_file_streams_in_many_chunks(client, sign_in_tenant, lineage):
    """A 3 MiB incompressible file goes through in chunks and round-trips byte for byte."""
    viewer = sign_in_tenant("viewer")
    payload = os.urandom(3 * 1024 * 1024)
    r1 = lineage.root()
    (r1.repo / "blob.bin").write_bytes(payload)
    git(r1.repo, "add", "-A")
    git(r1.repo, "commit", "-q", "-m", "big")
    lineage.store(r1.build.id, r1.repo)
    with session_scope() as s:
        build = s.get(Build, r1.build.id)
        s.expunge(build)
    prep = download.prepare(build, get_storage())
    chunks = list(download.stream_zip(prep))
    # streamed: many pieces, none much bigger than one read chunk (nothing held whole in memory)
    assert len(chunks) > 20
    assert max(len(c) for c in chunks) <= 2 * download.CHUNK
    assert not prep.work.exists()                       # cleaned up at the end of the stream
    z = zipfile.ZipFile(io.BytesIO(b"".join(chunks)))
    assert z.read("item-list/blob.bin") == payload
    # and over HTTP the same bytes arrive
    resp = await _get(client, viewer, r1.build.id)
    assert _zip(resp).read("item-list/blob.bin") == payload


async def test_abandoned_stream_cleans_up(sign_in_tenant, lineage):
    from code0.db.engine import session_scope
    from code0.db.models import Build

    r1 = lineage.root()
    with session_scope() as s:
        build = s.get(Build, r1.build.id)
        s.expunge(build)
    prep = download.prepare(build, get_storage())
    gen = download.stream_zip(prep)
    next(gen)
    gen.close()                                         # the client went away
    assert not prep.work.exists()
    prep.cleanup()                                      # idempotent (the background task runs too)
    # the slot was released exactly once: all MAX_CONCURRENT slots are free again
    got = [download._slots.acquire(blocking=False) for _ in range(download.MAX_CONCURRENT)]
    for ok in got:
        if ok:
            download._slots.release()
    assert all(got)


async def test_concurrent_download_cap(client, sign_in_tenant, lineage, monkeypatch):
    viewer = sign_in_tenant("viewer")
    r1 = lineage.root()
    held = []
    while download._slots.acquire(blocking=False):
        held.append(1)
    try:
        resp = await _get(client, viewer, r1.build.id)
        assert resp.status_code == 503
        assert resp.json()["error"]["code"] == "unavailable"   # code and status agree
        assert resp.json()["error"]["message"].startswith("Too many downloads")
    finally:
        for _ in held:
            download._slots.release()
    assert (await _get(client, viewer, r1.build.id)).status_code == 200


def test_bundle_key_layout_is_what_download_reads(lineage):
    r1 = lineage.root()
    assert get_storage().exists(bundle_key(r1.build.id))
