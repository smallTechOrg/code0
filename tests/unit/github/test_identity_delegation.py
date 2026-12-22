"""R4-B required test 2: ``delegations.ensure_for_identity`` — an MCP identity becomes a short Zer0 delegation,
but never replaces one that lives longer; Zer0's refusals become ``no_delegation``; no token is ever logged."""

from __future__ import annotations

import importlib.util
import logging
import sys
from datetime import timedelta
from pathlib import Path

import pytest

from code0.config import get_settings, reset_settings
from code0.db.engine import session_scope
from code0.db.models import Zer0Delegation, utcnow
from code0.github import delegations
from code0.github.exchange import Delegation, GitHubAccessError, reset_shared_exchanges

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"


def _load(name: str, filename: str):
    key = f"code0_tests_{name}"
    if key not in sys.modules:
        spec = importlib.util.spec_from_file_location(key, FIXTURES / filename)
        module = importlib.util.module_from_spec(spec)
        sys.modules[key] = module
        spec.loader.exec_module(module)
    return sys.modules[key]


@pytest.fixture
def zer0(monkeypatch):
    signer = _load("fake_zer0_signer", "fake_zer0_signer.py").FakeZer0Signer(tenant="acme").start()
    exchange = _load("fake_zer0_exchange", "fake_zer0_exchange.py").FakeZer0Exchange(
        client_id="code0", client_secret="unit-secret", signer=signer)
    signer.exchange = exchange
    monkeypatch.setenv("CODE0_ZER0_ISSUER", signer.url)
    monkeypatch.setenv("CODE0_ZER0_CLIENT_ID", "code0")
    monkeypatch.setenv("CODE0_ZER0_CLIENT_SECRET", "unit-secret")
    reset_settings()
    reset_shared_exchanges()
    try:
        yield signer, exchange
    finally:
        signer.stop()
        reset_shared_exchanges()
        reset_settings()


@pytest.fixture
def user(make_user):
    return make_user(email="ana@acme.example", tenant="acme")


@pytest.fixture(autouse=True)
def _no_tokens_in_logs(caplog):
    caplog.set_level(logging.DEBUG)
    yield
    blob = caplog.text + " ".join(str(r.__dict__) for r in caplog.records)
    assert "z0d_" not in blob and "ghs_" not in blob and "eyJ" not in blob


def _store(user, token, left: timedelta):
    with session_scope() as s:
        delegations.save(s, user, Delegation(token=token, expires_at=utcnow() + left))


def _ensure(user, identity):
    with session_scope() as s:
        row = s.get(type(user), user.id)
        return delegations.ensure_for_identity(s, row, identity)


def _expiry(user):
    with session_scope() as s:
        return s.get(Zer0Delegation, user.id).expires_at


def _token(user):
    with session_scope() as s:
        return delegations.load(s, user).token


def test_a_web_sign_in_delegation_is_used_without_any_exchange(zer0, user):
    signer, exchange = zer0
    _store(user, "z0d_web_signin_0001", timedelta(hours=12))
    before = _expiry(user)
    got = _ensure(user, signer.mint_identity(sub=user.sub, tenant="acme"))
    assert got.token == "z0d_web_signin_0001"
    assert exchange.requests == [] and _expiry(user) == before


def test_a_delegation_with_five_minutes_left_is_exchanged_for_thirty(zer0, user):
    signer, exchange = zer0
    _store(user, "z0d_short_0001", timedelta(minutes=5))
    got = _ensure(user, signer.mint_identity(sub=user.sub, tenant="acme"))
    assert got.token != "z0d_short_0001"
    left = _expiry(user) - utcnow()
    assert timedelta(minutes=29) < left <= timedelta(minutes=30, seconds=60)
    (req,) = exchange.requests
    assert (req["kind"], req["subject_kind"], req["tenant"], req["decision"]) == (
        "delegation", "identity", "acme", "ok")
    assert _token(user) == got.token


def test_a_missing_delegation_is_exchanged_and_stored(zer0, user):
    signer, exchange = zer0
    got = _ensure(user, signer.mint_identity(sub=user.sub, tenant="acme"))
    assert _token(user) == got.token
    assert [r["subject_kind"] for r in exchange.requests] == ["identity"]


def test_an_identity_delegation_never_replaces_one_that_lives_longer(zer0, user):
    signer, exchange = zer0
    exchange.identity_ttl_s = 60                       # Zer0 answers shorter than the 10-minute margin…
    _store(user, "z0d_ten_minutes_0001", timedelta(minutes=9))
    got = _ensure(user, signer.mint_identity(sub=user.sub, tenant="acme"))
    assert got.token == "z0d_ten_minutes_0001"          # …the stored, longer-lived row is kept and returned…
    assert _token(user) == "z0d_ten_minutes_0001"       # …so what is returned is what borrow will use
    assert timedelta(minutes=8) < _expiry(user) - utcnow() <= timedelta(minutes=9)


def test_zer0_refusing_the_identity_is_no_delegation_and_keeps_the_old_row(zer0, user):
    signer, exchange = zer0
    _store(user, "z0d_old_0001", timedelta(minutes=5))
    before = _expiry(user)
    exchange.fail_next(1, "invalid_grant", 400)
    with pytest.raises(GitHubAccessError) as e:
        _ensure(user, signer.mint_identity(sub=user.sub, tenant="acme"))
    assert e.value.reason == "no_delegation"
    assert _token(user) == "z0d_old_0001" and _expiry(user) == before


def test_an_unlinked_identity_is_refused_by_zer0(zer0, user):
    signer, exchange = zer0
    with pytest.raises(GitHubAccessError) as e:
        _ensure(user, signer.mint_unlinked())
    assert e.value.reason == "no_delegation" and "not linked to Zer0" in (e.value.zer0_message or "")
    assert exchange.requests[0]["decision"] == "invalid_grant"
    with session_scope() as s:
        assert s.get(Zer0Delegation, user.id) is None


def test_the_same_identity_cannot_be_exchanged_twice(zer0, user):
    signer, exchange = zer0
    token = signer.mint_identity(sub=user.sub, tenant="acme")
    _ensure(user, token)
    _store(user, "z0d_short_0002", timedelta(minutes=1))
    with pytest.raises(GitHubAccessError) as e:
        _ensure(user, token)
    assert e.value.reason == "no_delegation"


def test_an_unconfigured_code0_is_not_configured(user, monkeypatch):
    monkeypatch.delenv("CODE0_ZER0_ISSUER", raising=False)
    monkeypatch.delenv("CODE0_ZER0_CLIENT_SECRET", raising=False)
    reset_settings()
    try:
        with pytest.raises(GitHubAccessError) as e:
            _ensure(user, "not-a-token")
        assert e.value.reason == "not_configured"
    finally:
        reset_settings()


def test_the_exchange_log_line_carries_the_source(zer0, user, caplog):
    signer, _ = zer0
    _ensure(user, signer.mint_identity(sub=user.sub, tenant="acme"))
    lines = [r for r in caplog.records if r.name == "code0.github.exchange" and r.getMessage() == "zer0_exchange"]
    assert [(r.kind, r.decision, r.source) for r in lines] == [("delegation", "ok", "identity")]
    assert get_settings().zer0_issuer == signer.url
