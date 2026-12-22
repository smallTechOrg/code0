"""Fixtures for the slice 4D iterate tests.

- The worker suite's live-service + DB-less worker subprocess fixtures (``live_server``,
  ``worker_harness``, ``h``) are re-exported from ``tests/integration/worker/conftest.py`` (loaded by
  path: conftest modules can't be imported under ``--import-mode=importlib``).
- ``seed_parent(...)`` → a terminal build whose ``repo.bundle`` holds ``tests/fixtures/mvp_fastapi``
  as a one-commit git repo (a hand-written app with no ``spec/``, like the Phase 4 real e2e).
- ``use_store`` switches ``CODE0_CREDENTIALS_STORE`` (``db`` makes non-home tenants have no login).
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

HERE = Path(__file__).resolve().parent
FIXTURES = HERE.parents[1] / "fixtures"
WORKER_CONFTEST = HERE.parent / "worker" / "conftest.py"
GIT_ENV = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
           "GIT_AUTHOR_NAME": "Dev", "GIT_AUTHOR_EMAIL": "dev@example.com",
           "GIT_COMMITTER_NAME": "Dev", "GIT_COMMITTER_EMAIL": "dev@example.com",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}


def _worker_conftest():
    name = "code0_tests_iterate_worker_conftest"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, WORKER_CONFTEST)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


_wc = _worker_conftest()
live_server = _wc.live_server
worker_harness = _wc.worker_harness
h = _wc.h


def git(cwd, *args) -> str:
    return subprocess.run(["git", *args], cwd=cwd, env=GIT_ENV, check=True, capture_output=True,
                          text=True).stdout.strip()


@pytest.fixture
def seed_parent(make_build, tmp_path):
    """``seed_parent(status="succeeded", **fields)`` → SimpleNamespace(build, head, bundle) with
    ``builds/<id>/repo.bundle`` stored (``bundle=False`` → no bundle)."""
    from code0.db.models import utcnow
    from code0.storage import bundle_key, get_storage

    def _seed(status: str = "succeeded", bundle: bool = True, **fields):
        now = utcnow()
        defaults = dict(title="Item list", brief="A list of items with a JSON API.",
                        phase1_path="add an item and see it", assumptions=["single user"],
                        queued_at=now, started_at=now, finished_at=now, stage="done",
                        demo_status="ready" if status == "succeeded" else "none")
        defaults.update(fields)
        b = make_build(idea="a hand-written item list", status=status, **defaults)
        head = path = None
        if bundle:
            repo = tmp_path / f"seed-{uuid.uuid4().hex[:6]}"
            shutil.copytree(FIXTURES / "mvp_fastapi", repo)
            git(repo, "init", "-q", "-b", "main")
            git(repo, "add", "-A")
            git(repo, "commit", "-q", "-m", "the hand-written app")
            head = git(repo, "rev-parse", "HEAD")
            path = tmp_path / f"{b.id}.bundle"
            git(repo, "bundle", "create", str(path), "--all")
            get_storage().put_file(bundle_key(b.id), path)
        return SimpleNamespace(build=b, head=head, bundle=path)

    return _seed


@pytest.fixture
def use_store(monkeypatch):
    from code0.config import get_settings, reset_settings
    from code0.tenants.store import reset_store

    def _use(name: str, **env: str):
        monkeypatch.setenv("CODE0_CREDENTIALS_STORE", name)
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        reset_settings()
        reset_store()
        return get_settings()

    yield _use
    reset_store()


@pytest.fixture
def sign_in_tenant(make_user):
    """``sign_in_tenant("editor", tenant="acme")`` → SimpleNamespace(user_id, name, tenant, h)."""
    from code0.auth.sessions import create_session
    from code0.db.engine import session_scope

    def _sign_in(role: str = "editor", tenant: str = "smalltech", name: str | None = None):
        name = name or f"{role.title()} of {tenant}"
        user = make_user(email=f"{role}-{uuid.uuid4().hex[:6]}@{tenant}.example", name=name,
                         tenant=tenant)
        with session_scope() as s:
            cookie, row = create_session(s, user.id, role)
            return SimpleNamespace(user_id=user.id, name=name, tenant=tenant,
                                   h={"Cookie": f"code0_session={cookie}",
                                      "X-CSRF-Token": row.csrf_token})

    return _sign_in
