"""Fixtures for the R4-D code-question tests: the fake GitHub seeded with ``acme-org/greeter`` (the ``repo_pyapp``
fixture repo) behind the fake Zer0 exchange, a live service (the worker subprocess reaches ``/internal/asks``
over HTTP), the env probe as ``CODE0_WORKER_CMD``, and the fake CLI with an ``ask_*`` scenario.

Dev-login users (``make_user``) borrow with the local stand-in subject ``dev:<tenant>:<sub>`` the fake exchange
accepts, so no delegation row has to be written."""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"
STREAMS = FIXTURES / "streams"
PROBE = Path(__file__).resolve().parents[2] / "e2e" / "worker_env_probe.py"
APP = FIXTURES / "repo_pyapp"
ACME_REPO = "acme-org/greeter"
OTHER_REPO = "smallTechOrg/app"
CONNECTED = {"smalltech": "smallTechOrg", "acme": "acme-org"}
QUESTION = "What does /api/greet return?"


@pytest.fixture(autouse=True)
def _access_caches():
    from code0.asks import service
    from code0.github import access

    yield
    access.set_access(None)
    access.reset_caches()
    service.set_runner(None)
    with service._process_lock:
        service._mine.clear()


@pytest.fixture
def gh(fake_github, fake_exchange):
    fake_exchange.connected.update(CONNECTED)
    fake_github.seed_repo(ACME_REPO, APP)
    fake_github.seed_repo(OTHER_REPO, APP)
    fake_github.exchange = fake_exchange
    return fake_github


@pytest.fixture
def ask_cli(monkeypatch, tmp_path):
    """``ask_cli("ask_ok")`` — the fake CLI answers with ``tests/fixtures/streams/ask_ok/ask.json`` and records its
    calls in ``ask_cli.record`` (parsed lines: ``ask_cli.calls()``)."""
    record = tmp_path / "fake-claude-record.jsonl"
    monkeypatch.setenv("FAKE_CLAUDE_RECORD", str(record))

    def use(scenario: str = "ask_ok") -> None:
        monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", str(STREAMS / scenario))

    def calls() -> list[dict]:
        return [json.loads(ln) for ln in record.read_text().splitlines()] if record.exists() else []

    use("ask_ok")
    return SimpleNamespace(use=use, calls=calls, record=record)


@pytest.fixture
def probe(monkeypatch, tmp_path):
    """Every ask worker is started through ``tests/e2e/worker_env_probe.py`` (records which variables it got)."""
    out = tmp_path / "probe.jsonl"
    monkeypatch.setenv("CODE0_WORKER_CMD", f"{sys.executable} {PROBE}")
    monkeypatch.setenv("CODE0_E2E_WORKER_PROBE", str(out))
    from code0.config import reset_settings

    reset_settings()

    def records() -> list[dict]:
        return [json.loads(ln) for ln in out.read_text().splitlines()] if out.exists() else []

    return SimpleNamespace(records=records, path=out)


@pytest.fixture
def live(monkeypatch):
    """The real app on a free port (the worker's ``CODE0_INTERNAL_URL``)."""
    import importlib.util

    name = "code0_tests_worker_harness"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, FIXTURES / "worker_harness.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    mod = sys.modules[name]
    service = mod.start_live_service(monkeypatch)
    service.harness_module = mod
    yield service
    service.stop()


@pytest.fixture
def person(make_user):
    """An ``acme`` person (a users row; the fake exchange accepts their dev stand-in subject)."""
    return make_user(email="ana@acme.example", name="Ana", tenant="acme")


def ask_rows() -> list:
    from sqlalchemy import select

    from code0.db.engine import session_scope
    from code0.db.models import CodeAsk

    with session_scope() as s:
        rows = list(s.execute(select(CodeAsk).order_by(CodeAsk.created_at)).scalars())
        for r in rows:
            s.expunge(r)
        return rows


def get_ask(ask_id: str):
    from code0.db.engine import session_scope
    from code0.db.models import CodeAsk

    with session_scope() as s:
        row = s.get(CodeAsk, ask_id)
        if row is not None:
            s.expunge(row)
        return row


def wait_final(ask_id: str, timeout: float = 90.0):
    deadline = time.monotonic() + timeout
    while True:
        row = get_ask(ask_id)
        if row is not None and row.status in ("answered", "failed"):
            return row
        if time.monotonic() > deadline:
            raise AssertionError(f"ask {ask_id} still {row.status if row else None}")
        time.sleep(0.1)


def start(user, repo=ACME_REPO, question=QUESTION):
    """``asks.service.start_ask`` as ``user`` → the ask id."""
    from code0.asks import service
    from code0.db.engine import session_scope
    from code0.db.models import User

    with session_scope() as s:
        row = s.get(User, user.id)
        return service.start_ask(s, row, repo, question).id


@pytest.fixture
def helpers():
    return SimpleNamespace(rows=ask_rows, get=get_ask, wait_final=wait_final, start=start, QUESTION=QUESTION,
                           ACME_REPO=ACME_REPO, OTHER_REPO=OTHER_REPO)


@pytest.fixture
def make_ask(make_user):
    """``make_ask(status="queued", tenant="acme", user=None, pool="owner", age_s=0, tree=False, **fields)`` → a
    ``CodeAsk`` row without a worker: ``.id``, ``.claim`` (a fresh one-time code while ``queued``), ``.token`` (the live
    ask token while ``running``)."""
    from datetime import timedelta

    from code0.builds import worker_ops
    from code0.db.engine import session_scope
    from code0.db.models import CodeAsk, new_ask_id, utcnow
    from code0.storage import get_storage
    from code0.storage.base import ask_tree_key
    from code0.tokens import hash_token, new_token

    def _make(status="queued", tenant="acme", user=None, pool="owner", age_s=0, tree=False, **fields):
        user = user or make_user(email=f"asker-{new_token()[:6]}@{tenant}.example", name="Asker", tenant=tenant)
        ask_id = fields.pop("id", None) or new_ask_id()
        now = utcnow()
        created = now - timedelta(seconds=age_s)
        claim, token = new_token(), new_token()
        row = dict(id=ask_id, tenant=tenant, user_id=user.id, repo_full_name=ACME_REPO, repo_id=7,
                   repo_url="https://github.com/acme-org/greeter", base_branch="main", base_sha="a" * 40,
                   question=QUESTION, status=status, claude_pool=pool, created_at=created, files=[])
        if status == "queued":
            row.update(claim_hash=worker_ops.hash_claim(claim), claim_expires_at=now + timedelta(minutes=15))
        if status == "running":
            row.update(token_hash=hash_token(token), started_at=created)
        row.update(fields)
        with session_scope() as s:
            s.add(CodeAsk(**row))
        if tree:
            get_storage().put_bytes(ask_tree_key(ask_id), b"\x1f\x8b not really a tarball")
        return SimpleNamespace(id=ask_id, claim=claim, token=token, user=user)

    return _make
