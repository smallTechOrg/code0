"""Fixtures for the R3-E repo-change tests: the fake GitHub seeded with ``acme-org/greeter`` (the
``repo_pyapp`` fixture repo) behind the fake Zer0 exchange, signed-in editors per tenant, and helpers to
make a repo change in any state without running a worker.

Dev-login users (``sign_in``) borrow with the local stand-in subject ``dev:<tenant>:<sub>`` that the fake
exchange accepts, so no delegation row has to be written."""

from __future__ import annotations

import os
import secrets
import shutil
import subprocess
from pathlib import Path

import pytest

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"
APP = FIXTURES / "repo_pyapp"
STREAMS = FIXTURES / "streams"
ACME_REPO = "acme-org/greeter"
OTHER_REPO = "smallTechOrg/app"
CONNECTED = {"smalltech": "smallTechOrg", "acme": "acme-org"}
GIT_ENV = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@example.com", "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_CONFIG_NOSYSTEM": "1"}

VALID_PLAN = {
    "summary": "Change the home heading to Hello there",
    "approach": "Change the HEADING constant in greet/app.py and update the home page test.",
    "files": [{"path": "greet/app.py", "change": "modify", "why": "the heading lives here"},
              {"path": "tests/test_app.py", "change": "modify", "why": "the test pins the heading"}],
    "risks": ["Anything that matches the old heading text breaks."], "questions": [],
    "test_command": "python3 -m unittest discover -s tests -q", "test_reason": "unittest in tests/",
    "ui_change": False, "pages": [], "app_command": None, "mock_html": None}


def git(cwd, *args) -> str:
    return subprocess.run(["git", *args], cwd=cwd, env=GIT_ENV, check=True, capture_output=True,
                          text=True).stdout.strip()


@pytest.fixture(autouse=True)
def _access_caches():
    from code0.github import access

    yield
    access.set_access(None)
    access.reset_caches()


@pytest.fixture
def gh(fake_github, fake_exchange):
    """The fake GitHub seeded with ``acme-org/greeter`` and ``smallTechOrg/app``; both teams connected
    (``gh.exchange`` is the fake Zer0)."""
    fake_exchange.connected.update(CONNECTED)
    fake_github.seed_repo(ACME_REPO, APP)
    fake_github.seed_repo(OTHER_REPO, APP)
    fake_github.exchange = fake_exchange
    return fake_github


@pytest.fixture
def acme(sign_in):
    return sign_in("editor", tenant="acme")


def hdr(who) -> dict[str, str]:
    return {**who.cookie_header, **who.headers}


@pytest.fixture
def post_change(client):
    async def _post(who, repo=ACME_REPO, request="Change the home heading to Hello there", **extra):
        return await client.post("/api/changes", json={"repo": repo, "request": request, **extra},
                                 headers=hdr(who))

    return _post


@pytest.fixture
def fixture_bundle(tmp_path):
    """``fixture_bundle()`` → ``(bundle_path, head_sha)``: ``repo_pyapp`` as a one-commit ``main`` bundle."""
    def _make(files=None):
        repo = tmp_path / f"src-{secrets.token_hex(3)}"
        shutil.copytree(APP, repo, ignore=shutil.ignore_patterns(".git", "__pycache__", ".venv"))
        for rel, text in (files or {}).items():
            (repo / rel).write_text(text)
        git(repo, "init", "-q", "-b", "main")
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "-m", "initial commit")
        bundle = tmp_path / f"{repo.name}.bundle"
        git(repo, "bundle", "create", str(bundle), "refs/heads/main")
        return bundle, git(repo, "rev-parse", "HEAD")

    return _make


@pytest.fixture
def make_change(make_build, fixture_bundle):
    """``make_change(status, tenant=…, user=…, plan=…, …)`` → the build: a repo change in any state, with
    its ``repo_changes`` row and (``bundle=True``) ``builds/<id>/base.bundle`` = the fixture repo."""
    from code0.db.engine import session_scope
    from code0.db.models import RepoChange, utcnow
    from code0.storage import base_bundle_key, get_storage

    def _make(status="awaiting_approval", tenant="acme", user=None, *, plan=VALID_PLAN, plan_version=1,
              next_session="plan", bundle=True, build_fields=None, base_files=None, **change):
        now = utcnow()
        fields = dict(kind="repo_change", status=status, skip_intake=True, bundle_kind="base",
                      queued_at=now, tenant=tenant, title=f"acme-org/greeter: heading", idea="heading",
                      stage="queued", user=user)
        if status in ("running", "waiting"):
            fields.update(started_at=now, heartbeat_at=now)
        fields.update(build_fields or {})
        b = make_build(**fields)
        path, sha = fixture_bundle(base_files) if bundle else (None, "a" * 40)
        row = dict(build_id=b.id, tenant=tenant, repo_full_name=ACME_REPO, repo_id=7,
                   repo_url="https://github.com/acme-org/greeter", base_branch="main", base_sha=sha,
                   branch=f"code0/{b.id}", request="Change the home heading to Hello there",
                   next_session=next_session, shots_key=secrets.token_urlsafe(32),
                   plan=dict(plan) if plan is not None else None, plan_version=plan_version)
        row.update(change)
        with session_scope() as s:
            s.add(RepoChange(**row))
        if bundle:
            get_storage().put_file(base_bundle_key(b.id), path)
        return b

    return _make


def load_change(build_id: str):
    """``(Build, RepoChange)`` as stored."""
    from code0.db.engine import session_scope
    from code0.db.models import Build, RepoChange

    with session_scope() as s:
        b, rc = s.get(Build, build_id), s.get(RepoChange, build_id)
        s.expunge(b)
        s.expunge(rc)
        return b, rc


def event_kinds(build_id: str) -> list[tuple[str, str]]:
    from code0 import events
    from code0.db.engine import session_scope

    with session_scope() as s:
        return [(e.kind, e.title) for e in events.since(s, build_id, 0)]


@pytest.fixture
def rt():
    """The helpers above as one namespace (conftest modules can't be imported under importlib mode)."""
    from types import SimpleNamespace

    return SimpleNamespace(hdr=hdr, load=load_change, go_running=go_running, kinds=event_kinds, VALID_PLAN=VALID_PLAN,
                           STREAMS=STREAMS, APP=APP, ACME_REPO=ACME_REPO, OTHER_REPO=OTHER_REPO, git=git)


def _harness():
    import importlib.util
    import sys

    name = "code0_tests_worker_harness"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, FIXTURES / "worker_harness.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


@pytest.fixture
def run_worker(monkeypatch, tmp_path):
    """``run_worker(build_id, env=…)`` → the status the real worker (a subprocess with no database access,
    driven by the fake CLI) ended with, against a live service on a free port. ``run_worker.last`` is the
    harness's last ``RunResult``; ``run_worker.live`` the service."""
    mod = _harness()
    live = mod.start_live_service(monkeypatch)
    harness = mod.WorkerHarness(live.url, tmp_path / "worker-harness")

    def run(build_id: str, claim: str | None = None, **kw):
        status = harness.run(build_id, claim, **kw)
        run.last = harness.last
        return status

    run.live, run.harness, run.last = live, harness, None
    yield run
    live.stop()


def go_running(build_id: str) -> str:
    """The dispatcher's job for a queued build: ``running`` + a one-time claim code."""
    from code0.db.engine import session_scope
    from code0.db.models import Build, utcnow

    with session_scope() as s:
        b = s.get(Build, build_id)
        now = utcnow()
        b.status, b.started_at, b.heartbeat_at = "running", now, now
    return _harness().issue_claim(build_id)


@pytest.fixture
def snap_build():
    """``snap_build(id)`` → everything stored about a repo change (build columns, repo_changes columns,
    events) for byte-for-byte "unchanged" assertions."""
    from sqlalchemy import select

    from code0.db.engine import session_scope
    from code0.db.models import Build, Event, RepoChange

    def _snap(build_id: str) -> dict:
        with session_scope() as s:
            b, rc = s.get(Build, build_id), s.get(RepoChange, build_id)
            cols = {c.key: getattr(b, c.key) for c in Build.__mapper__.column_attrs}
            rc_cols = {c.key: getattr(rc, c.key) for c in RepoChange.__mapper__.column_attrs}
            evs = [(e.seq, e.kind, e.title) for e in s.execute(
                select(Event).where(Event.build_id == build_id).order_by(Event.seq)).scalars()]
            return {"build": cols, "change": rc_cols, "events": evs}

    return _snap
