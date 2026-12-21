"""R3-C required test 4: per-person delegations, encrypted at rest."""

from __future__ import annotations

import logging
from datetime import timedelta

import pytest
from sqlalchemy import select

from code0.db.engine import session_scope
from code0.db.models import Zer0Delegation, utcnow
from code0.github import delegations
from code0.github.exchange import Delegation, GitHubAccessError


@pytest.fixture
def user(make_user):
    return make_user(email="ana@acme.example", tenant="acme")


def _save(user, token="z0d_abcdef0123456789", hours=12):
    with session_scope() as s:
        delegations.save(s, user, Delegation(token=token, expires_at=utcnow() + timedelta(hours=hours)))


def test_save_encrypts_and_load_returns_the_token(user):
    _save(user)
    with session_scope() as s:
        row = s.get(Zer0Delegation, user.id)
        assert row.tenant == "acme" and b"z0d_" not in bytes(row.ciphertext)
        assert delegations.load(s, user).token == "z0d_abcdef0123456789"


def test_a_second_save_replaces_the_row(user):
    _save(user, "z0d_first")
    _save(user, "z0d_second")
    with session_scope() as s:
        assert len(s.execute(select(Zer0Delegation)).scalars().all()) == 1
        assert delegations.load(s, user).token == "z0d_second"


def test_expired_and_missing_load_none(user):
    with session_scope() as s:
        assert delegations.load(s, user) is None
    _save(user, hours=-1)
    with session_scope() as s:
        assert delegations.load(s, user) is None


def test_a_row_for_another_tenant_is_not_usable(user):
    _save(user)
    with session_scope() as s:
        s.get(Zer0Delegation, user.id).tenant = "smalltech"
    with session_scope() as s:
        assert delegations.load(s, user) is None


def test_another_session_secret_cannot_decrypt(user, monkeypatch, caplog):
    from code0.config import reset_settings

    _save(user)
    monkeypatch.setenv("CODE0_SESSION_SECRET", "a-different-session-secret-" + "y" * 20)
    reset_settings()
    caplog.set_level(logging.DEBUG)
    with session_scope() as s:
        assert delegations.load(s, user) is None
    assert [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING] == [
        "zer0_delegation_undecryptable"]


def test_prune_deletes_only_rows_expired_over_24h_ago(make_user):
    old, recent, live = (make_user(email=f"{n}@acme.example", tenant="acme") for n in "abc")
    now = utcnow()
    for u, delta in ((old, timedelta(hours=-25)), (recent, timedelta(hours=-23)),
                     (live, timedelta(hours=5))):
        with session_scope() as s:
            delegations.save(s, u, Delegation(token="z0d_x", expires_at=now + delta))
    with session_scope() as s:
        assert delegations.prune(s, now) == 1
    with session_scope() as s:
        left = {r.user_id for r in s.execute(select(Zer0Delegation)).scalars()}
    assert left == {recent.id, live.id}


def test_subject_for_uses_the_delegation_then_the_dev_subject(make_user, settings):
    dev = make_user(email="dev@acme.example", tenant="acme")        # sub = dev:<email>
    with session_scope() as s:
        assert delegations.subject_for(s, dev, settings) == "dev:acme:dev:dev@acme.example"
    _save(dev, "z0d_real")
    with session_scope() as s:
        assert delegations.subject_for(s, dev, settings) == "z0d_real"


def test_a_dev_subject_is_never_used_outside_local(make_user, monkeypatch):
    from code0.config import get_settings, reset_settings

    dev = make_user(email="dev@acme.example", tenant="acme")
    monkeypatch.setattr(type(get_settings()), "is_local", property(lambda self: False))
    reset_settings()
    with session_scope() as s, pytest.raises(GitHubAccessError) as info:
        delegations.subject_for(s, dev, get_settings())
    assert info.value.reason == "no_delegation"


def test_exchange_at_sign_in_never_raises(make_user, settings, monkeypatch):
    user = make_user(email="x@acme.example", tenant="acme")
    # not configured: a quiet no-op
    delegations.exchange_at_sign_in("a.b.c", user, settings)

    class Boom:
        def __init__(self, *a, **k):
            raise RuntimeError("kaboom")

    monkeypatch.setattr(delegations, "Zer0Exchange", Boom)
    monkeypatch.setattr(delegations, "is_configured", lambda s: True)
    delegations.exchange_at_sign_in("a.b.c", user, settings)
    with session_scope() as s:
        assert delegations.load(s, user) is None


def test_the_hourly_tick_prune_runs_delegation_pruning(make_user):
    from code0.builds import tick

    old = make_user(email="old@acme.example", tenant="acme")
    with session_scope() as s:
        delegations.save(s, old, Delegation(token="z0d_x", expires_at=utcnow() - timedelta(hours=30)))
    assert tick._prune() >= 1
    with session_scope() as s:
        assert s.get(Zer0Delegation, old.id) is None
