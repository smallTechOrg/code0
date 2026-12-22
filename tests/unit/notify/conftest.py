"""Fake Zer0 notify endpoint fixture (tests/fixtures/fake_zer0_notify.py) for the 3B tests."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[2] / "fixtures" / "fake_zer0_notify.py"


def load_fake_module():
    name = "code0_tests_fake_zer0_notify"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, _PATH)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


@pytest.fixture
def fake_notify():
    """The fake endpoint alone (not wired into settings)."""
    fake = load_fake_module().FakeZer0Notify().start()
    try:
        yield fake
    finally:
        fake.stop()


@pytest.fixture
def zer0_notify(fake_notify, monkeypatch):
    """``CODE0_NOTIFIER=zer0`` pointed at the fake, with the fake's client secret (fresh settings)."""
    from code0.config import reset_settings
    from code0.notify.base import reset_notifier

    monkeypatch.setenv("CODE0_NOTIFIER", "zer0")
    monkeypatch.setenv("CODE0_ZER0_NOTIFY_URL", fake_notify.url)
    monkeypatch.setenv("CODE0_ZER0_CLIENT_ID", fake_notify.client_id)
    monkeypatch.setenv("CODE0_ZER0_CLIENT_SECRET", fake_notify.client_secret)
    monkeypatch.setenv("CODE0_PUBLIC_URL", "https://code0.example.test")
    reset_settings()
    reset_notifier()
    yield fake_notify
    reset_notifier()


@pytest.fixture
def use_notifier(monkeypatch):
    """``use_notifier("log")`` → switch CODE0_NOTIFIER (fresh settings + notifier)."""
    from code0.config import reset_settings
    from code0.notify.base import reset_notifier

    def _use(name: str) -> None:
        monkeypatch.setenv("CODE0_NOTIFIER", name)
        reset_settings()
        reset_notifier()

    yield _use
    reset_notifier()
