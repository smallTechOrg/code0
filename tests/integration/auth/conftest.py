"""Fake Zer0 issuer fixture for the auth tests (a real local HTTP OIDC provider)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[2] / "fixtures" / "fake_issuer.py"


def load_fake_issuer_module():
    name = "code0_tests_fake_issuer"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, _PATH)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


@pytest.fixture
def fake_issuer(monkeypatch):
    """Starts the fake issuer and points CODE0_ZER0_* at it (fresh settings)."""
    from code0.config import reset_settings

    mod = load_fake_issuer_module()
    issuer = mod.FakeIssuer().start()
    monkeypatch.setenv("CODE0_ZER0_ISSUER", issuer.url)
    monkeypatch.setenv("CODE0_ZER0_CLIENT_ID", mod.CLIENT_ID)
    monkeypatch.setenv("CODE0_ZER0_CLIENT_SECRET", mod.CLIENT_SECRET)
    monkeypatch.setenv("CODE0_ZER0_TENANT", mod.TENANT)
    reset_settings()
    try:
        yield issuer
    finally:
        issuer.stop()
        reset_settings()
