"""Fixtures for the slice 4E export/download tests.

- ``fake_github`` — ``tests/fixtures/fake_github.py`` on a free port (REST + git smart HTTP);
  ``github_on`` points ``CODE0_GITHUB_API_URL`` at it and sets ``CODE0_GITHUB_TOKEN`` (= ``TOKEN``) with
  ``CODE0_GITHUB_SOURCE=pat`` (R3: the local PAT source; the Zer0 path is ``test_export_zer0.py``).
- ``lineage`` — real git repos built from ``tests/fixtures/mvp_fastapi``: ``lineage.root()`` → a
  succeeded revision 1 with ``builds/<id>/repo.bundle``; ``lineage.revise(parent, files)`` → the next
  revision (a child build whose bundle has one more commit on top of the parent's).
- ``git_calls`` — every argv + env the export passes to ``service.run_git`` (recorded, then run).
- autouse: export threads are joined and the GitHub access reset after every test.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

HERE = Path(__file__).resolve().parent
FIXTURES = HERE.parents[1] / "fixtures"
TOKEN = "ghp_SENTINEL_export_token_4e_" + "Z" * 12
GIT_ENV = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
           "GIT_AUTHOR_NAME": "Dev", "GIT_AUTHOR_EMAIL": "dev@example.com",
           "GIT_COMMITTER_NAME": "Dev", "GIT_COMMITTER_EMAIL": "dev@example.com",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}


def git(cwd, *args, input: bytes | None = None) -> str:
    out = subprocess.run(["git", *args], cwd=cwd, env=GIT_ENV, check=True, capture_output=True,
                         input=input)
    return out.stdout.decode().strip()


def load_fake_github():
    name = "code0_tests_fake_github"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, FIXTURES / "fake_github.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


@pytest.fixture(autouse=True)
def _export_threads():
    from code0.export import service
    from code0.github import access

    yield
    assert service.join_all(60), "an export thread is still running"
    access.set_access(None)
    access.reset_caches()


@pytest.fixture
def fake_github(tmp_path):
    fake = load_fake_github().FakeGitHub(token=TOKEN, root=tmp_path / "github").start()
    try:
        yield fake
    finally:
        fake.stop()


@pytest.fixture
def github_on(fake_github, monkeypatch):
    from code0.config import reset_settings

    monkeypatch.setenv("CODE0_GITHUB_SOURCE", "pat")
    monkeypatch.setenv("CODE0_GITHUB_TOKEN", TOKEN)
    monkeypatch.setenv("CODE0_GITHUB_API_URL", fake_github.url)
    monkeypatch.delenv("CODE0_GITHUB_ORG", raising=False)
    monkeypatch.delenv("CODE0_GITHUB_PRIVATE", raising=False)
    reset_settings()
    return fake_github


@pytest.fixture
def git_calls(monkeypatch):
    from code0.export import service

    calls: list[SimpleNamespace] = []
    real = service.run_git

    def recording(argv, *, cwd, env, timeout):
        calls.append(SimpleNamespace(argv=list(argv), env=dict(env), timeout=timeout))
        return real(argv, cwd=cwd, env=env, timeout=timeout)

    monkeypatch.setattr(service, "run_git", recording)
    return calls


@pytest.fixture
def lineage(make_build, tmp_path):
    from code0.db.models import utcnow
    from code0.storage import bundle_key, get_storage

    repos: dict[str, Path] = {}

    def _store(build_id: str, repo: Path) -> str:
        path = tmp_path / f"{build_id}.bundle"
        git(repo, "bundle", "create", str(path), "--all")
        get_storage().put_file(bundle_key(build_id), path)
        return git(repo, "rev-parse", "HEAD")

    def root(status: str = "succeeded", bundle: bool = True, title: str = "Item list",
             extra: dict[str, str] | None = None, **fields):
        now = utcnow()
        defaults = dict(title=title, brief="A list of items.", queued_at=now, started_at=now,
                        finished_at=now, stage="done")
        defaults.update(fields)
        b = make_build(idea="an item list", status=status, **defaults)
        repo = tmp_path / f"repo-{b.id}"
        shutil.copytree(FIXTURES / "mvp_fastapi", repo)
        for rel, text in (extra or {}).items():
            (repo / rel).parent.mkdir(parents=True, exist_ok=True)
            (repo / rel).write_text(text)
        git(repo, "init", "-q", "-b", "main")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "revision 1")
        repos[b.id] = repo
        head = _store(b.id, repo) if bundle else git(repo, "rev-parse", "HEAD")
        return SimpleNamespace(build=b, head=head, repo=repo)

    def revise(parent, files: dict[str, str] | None = None, status: str = "succeeded", **fields):
        p = parent.build
        now = utcnow()
        child = make_build(idea="add a footer", status=status, title=p.title, brief=p.brief,
                           parent_build_id=p.id, root_build_id=p.root_build_id or p.id,
                           revision=(p.revision or 1) + 1, change_request="add a footer",
                           queued_at=now, started_at=now, finished_at=now, stage="done", **fields)
        repo = tmp_path / f"repo-{child.id}"
        git(tmp_path, "clone", "-q", str(repos[p.id]), str(repo))
        for rel, text in (files or {"FOOTER.md": f"footer for revision {child.revision}\n"}).items():
            (repo / rel).parent.mkdir(parents=True, exist_ok=True)
            (repo / rel).write_text(text)
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", f"revision {child.revision}")
        repos[child.id] = repo
        head = _store(child.id, repo)
        return SimpleNamespace(build=child, head=head, repo=repo)

    return SimpleNamespace(root=root, revise=revise, repos=repos, store=_store)


@pytest.fixture
def wait_export(client):
    async def _wait(build_id: str, export_id: str, who, timeout: float = 60.0) -> dict:
        deadline = time.monotonic() + timeout
        while True:
            r = await client.get(f"/api/builds/{build_id}/exports/{export_id}", headers=who.h)
            assert r.status_code == 200, r.text
            body = r.json()
            if body["status"] in ("done", "failed"):
                return body
            assert time.monotonic() < deadline, f"export still {body['status']}"
            import asyncio

            await asyncio.sleep(0.05)

    return _wait


@pytest.fixture
def sign_in_tenant(make_user):
    """``sign_in_tenant("editor", tenant="acme")`` → SimpleNamespace(user_id, tenant, h)."""
    from code0.auth.sessions import create_session
    from code0.db.engine import session_scope

    def _sign_in(role: str = "editor", tenant: str = "smalltech"):
        user = make_user(email=f"{role}-{uuid.uuid4().hex[:6]}@{tenant}.example",
                         name=f"{role.title()} of {tenant}", tenant=tenant)
        with session_scope() as s:
            cookie, row = create_session(s, user.id, role)
            return SimpleNamespace(user_id=user.id, tenant=tenant,
                                   h={"Cookie": f"code0_session={cookie}",
                                      "X-CSRF-Token": row.csrf_token})

    return _sign_in


@pytest.fixture
def zer0_on(fake_github, fake_exchange, monkeypatch):
    """R3-D: export through the fake Zer0 exchange (``CODE0_GITHUB_SOURCE=zer0``, the default) into the
    fake GitHub. ``.connected`` maps a tenant to its org (the test adds the teams it needs)."""
    from code0.config import reset_settings

    monkeypatch.setenv("CODE0_GITHUB_API_URL", fake_github.url)
    monkeypatch.delenv("CODE0_GITHUB_SOURCE", raising=False)
    monkeypatch.delenv("CODE0_GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("CODE0_GITHUB_ORG", raising=False)
    monkeypatch.delenv("CODE0_GITHUB_PRIVATE", raising=False)
    reset_settings()
    return fake_exchange


@pytest.fixture
def zer0_tenant(sign_in_tenant, zer0_on):
    """``zer0_tenant("editor", "acme")`` → ``sign_in_tenant`` plus a stored Zer0 delegation (what the
    sign-in exchange leaves); ``delegate=False`` leaves the person without one (their ``sub`` is never a
    ``dev:`` one, so the local dev stand-in subject doesn't apply)."""
    from datetime import timedelta

    from code0.db.engine import session_scope
    from code0.db.models import User, utcnow
    from code0.github import delegations
    from code0.github.exchange import Delegation

    def _make(role: str = "editor", tenant: str = "smalltech", delegate: bool = True):
        who = sign_in_tenant(role, tenant)
        with session_scope() as s:
            user = s.get(User, who.user_id)
            user.sub = f"u_{uuid.uuid4().hex[:10]}"     # a real sign-in's sub, not a ``dev:`` stand-in
            s.flush()
            if delegate:
                delegations.save(s, user, Delegation(
                    token=zer0_on.make_delegation(tenant, user.sub),
                    expires_at=utcnow() + timedelta(hours=12)))
        who.sub = user.sub
        return who

    return _make
