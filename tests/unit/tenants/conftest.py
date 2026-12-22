"""Fixtures for slice 4C unit tests: credential-store selection and the fake Secret Manager."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"
SENTINEL = "sk-ant-oat01-SENTINEL" + "Zq7" * 12      # a token-shaped value we grep for everywhere


def load_fake_secretmanager():
    name = "code0_tests_fake_secretmanager"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, FIXTURES / "fake_secretmanager.py")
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
    """``use_store("db"|"secretmanager"|"env", **env)`` → fresh settings with that store."""
    from code0.config import get_settings, reset_settings

    def _use(name: str, **env: str):
        monkeypatch.setenv("CODE0_CREDENTIALS_STORE", name)
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        reset_settings()
        return get_settings()

    return _use


@pytest.fixture
def fake_sm():
    server = load_fake_secretmanager().FakeSecretManager().start()
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture
def sm_store(fake_sm):
    """``sm_store(**kw)`` → a ``SecretManagerStore`` (real REST client) on the fake, fast retries."""
    from google.api_core import retry as gretry
    from google.auth.credentials import AnonymousCredentials
    from google.cloud import secretmanager

    from code0.tenants.store import SecretManagerStore

    def make(**kw):
        client = secretmanager.SecretManagerServiceClient(
            transport="rest", credentials=AnonymousCredentials(),
            client_options={"api_endpoint": fake_sm.url})
        kw.setdefault("retry", gretry.Retry(predicate=gretry.if_transient_error, initial=0.01,
                                            maximum=0.05, timeout=1.0))
        kw.setdefault("timeout", 5.0)
        return SecretManagerStore("test-project", client=client, **kw)

    return make
