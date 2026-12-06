"""Fixtures for slice 4C integration tests: store selection, the fake Secret Manager, users in other
tenants, and a "claude" wrapper that records (as a hash) which login reached the CLI."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import shlex
import sys
import uuid
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
FIXTURES = HERE.parents[1] / "fixtures"
PROBE = HERE / "claude_env_probe.py"


def sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _load(name: str, file: str):
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, FIXTURES / file)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


@pytest.fixture(autouse=True)
def _reset_store():
    from code0.tenants.store import reset_store

    reset_store()
    yield
    reset_store()


@pytest.fixture
def use_store(monkeypatch):
    from code0.config import get_settings, reset_settings

    def _use(name: str, **env: str):
        monkeypatch.setenv("CODE0_CREDENTIALS_STORE", name)
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        reset_settings()
        return get_settings()

    return _use


@pytest.fixture
def db_store(use_store):
    """``CODE0_CREDENTIALS_STORE=db`` with a generated local key in the test's temp data dir."""
    return use_store("db")


@pytest.fixture
def fake_sm():
    server = _load("code0_tests_fake_secretmanager", "fake_secretmanager.py").FakeSecretManager().start()
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture
def sm_store(fake_sm, use_store):
    """Switch the app to a ``SecretManagerStore`` on the fake (real REST client)."""
    from google.api_core import retry as gretry
    from google.auth.credentials import AnonymousCredentials
    from google.cloud import secretmanager

    from code0.tenants.store import SecretManagerStore, set_store

    use_store("secretmanager", CODE0_GCP_PROJECT="test-project")
    client = secretmanager.SecretManagerServiceClient(
        transport="rest", credentials=AnonymousCredentials(), client_options={"api_endpoint": fake_sm.url})
    store = SecretManagerStore("test-project", client=client, timeout=5.0,
                               retry=gretry.Retry(predicate=gretry.if_transient_error, initial=0.01,
                                                  maximum=0.05, timeout=1.0))
    set_store(store)
    return store


@pytest.fixture
def sign_in_tenant(make_user):
    """``sign_in_tenant("admin", tenant="acme")`` → a signed-in user of that tenant with
    ``.user_id``, ``.name`` and ``.h`` (cookie + CSRF headers)."""
    from types import SimpleNamespace

    from code0.auth.sessions import create_session
    from code0.db.engine import session_scope

    def _sign_in(role: str = "admin", tenant: str = "smalltech", name: str | None = None):
        name = name or f"{role.title()} of {tenant}"
        user = make_user(email=f"{role}-{uuid.uuid4().hex[:6]}@{tenant}.example", name=name,
                         tenant=tenant)
        with session_scope() as s:
            cookie, row = create_session(s, user.id, role)
            return SimpleNamespace(user_id=user.id, name=name, tenant=tenant,
                                   h={"Cookie": f"code0_session={cookie}",
                                      "X-CSRF-Token": row.csrf_token})

    return _sign_in


@pytest.fixture
def probe(tmp_path, fake_claude, monkeypatch):
    """Route the CLI through ``claude_env_probe.py``; ``probe.calls()`` → recorded calls."""
    from code0.config import reset_settings

    path = tmp_path / "claude_env_probe.jsonl"
    monkeypatch.setenv("CODE0_CLAUDE_BIN", f"{shlex.quote(sys.executable)} {shlex.quote(str(PROBE))}")
    monkeypatch.setenv("FAKE_CLAUDE_ENV_PROBE", str(path))
    reset_settings()

    class Probe:
        def calls(self) -> list[dict]:
            if not path.exists():
                return []
            return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]

    return Probe()
