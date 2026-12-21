"""R3-C required test 5: the access layer (borrow, cache, tenant binding, dev subject, PAT)."""

from __future__ import annotations

import logging
from datetime import timedelta

import pytest

from code0.config import get_settings, reset_settings
from code0.db.engine import session_scope
from code0.db.models import utcnow
from code0.github import access, delegations
from code0.github.exchange import BorrowedToken, Delegation, GitHubAccessError


@pytest.fixture(autouse=True)
def _clean(caplog):
    caplog.set_level(logging.DEBUG)
    access.reset_caches()
    yield
    access.set_access(None)
    access.reset_caches()
    blob = caplog.text + " ".join(str(r.__dict__) for r in caplog.records)
    assert "z0d_" not in blob and "ghs_" not in blob


@pytest.fixture
def world(fake_exchange, make_user):
    fake_exchange.connected.update({"acme": "acme-org", "smalltech": "smallTechOrg"})
    return fake_exchange


def _give_delegation(ex, user):
    with session_scope() as s:
        delegations.save(s, user, Delegation(token=ex.make_delegation(user.tenant, user.sub),
                                             expires_at=utcnow() + timedelta(hours=12)))


def _borrow(user, scopes):
    with session_scope() as s:
        return access.get_access().borrow(s, user, scopes)


def test_borrow_returns_the_token_the_fake_issued_for_the_tenant(world, make_user):
    ana = make_user(email="ana@acme.example", tenant="acme")
    _give_delegation(world, ana)
    got = _borrow(ana, ["github:read"])
    assert isinstance(got, BorrowedToken) and got.account == "acme-org"
    assert got.token.startswith("ghs_fake_acme_")
    assert [r["tenant"] for r in world.tokens_issued()] == ["acme"]
    assert "ghs_" not in repr(got)


def test_a_second_call_within_the_cache_window_makes_no_new_request(world, make_user):
    ana = make_user(email="ana@acme.example", tenant="acme")
    _give_delegation(world, ana)
    first = _borrow(ana, ["github:read", "github:code.write"])
    n = len(world.requests)
    again = _borrow(ana, ["github:code.write", "github:read"])      # another order: the same entry
    assert again.token == first.token and len(world.requests) == n
    other = _borrow(ana, ["github:read"])                           # another scope set: a new token
    assert other.token != first.token and len(world.requests) == n + 1


def test_a_token_close_to_expiry_is_borrowed_again(world, make_user):
    world.expires_in = 200                                          # < the 5 minute margin
    ana = make_user(email="ana@acme.example", tenant="acme")
    _give_delegation(world, ana)
    a = _borrow(ana, ["github:read"])
    b = _borrow(ana, ["github:read"])
    assert a.token != b.token and len(world.tokens_issued()) == 2


def test_the_same_zer0_sub_in_two_tenants_is_two_users_two_exchanges(world, make_user, fake_github):
    from code0.auth.sessions import upsert_user

    with session_scope() as s:
        a = upsert_user(s, tenant="smalltech", sub="sub-1", email="p@smalltech.in", name="P")
        b = upsert_user(s, tenant="acme", sub="sub-1", email="p@acme.example", name="P")
        s.expunge_all()
    for u in (a, b):
        _give_delegation(world, u)
    ta, tb = _borrow(a, ["github:read"]), _borrow(b, ["github:read"])
    assert ta.token != tb.token and (ta.account, tb.account) == ("smallTechOrg", "acme-org")
    assert fake_github.tokens[ta.token]["org"] == "smallTechOrg"
    assert fake_github.tokens[tb.token]["org"] == "acme-org"
    assert [r["tenant"] for r in world.tokens_issued()] == ["smalltech", "acme"]


def test_a_dev_user_locally_borrows_with_the_dev_subject(world, make_user):
    dev = make_user(email="dev@acme.example", tenant="acme")
    got = _borrow(dev, ["github:read"])
    assert got.account == "acme-org"
    (req,) = world.requests
    assert req["subject_kind"] == "dev" and req["tenant"] == "acme"
    assert world.issuer.exchange_requests[0]["form"]["subject_token"] == "dev:acme:dev:dev@acme.example"


def test_production_shaped_settings_never_send_the_dev_subject(world, make_user, monkeypatch):
    dev = make_user(email="dev@acme.example", tenant="acme")
    monkeypatch.setattr(type(get_settings()), "is_local", property(lambda self: False))
    reset_settings()
    with pytest.raises(GitHubAccessError) as info:
        _borrow(dev, ["github:read"])
    assert info.value.reason == "no_delegation"
    assert world.requests == [] and world.issuer.exchange_requests == []


def test_without_a_delegation_a_real_user_has_none(world, make_user):
    from code0.auth.sessions import upsert_user

    with session_scope() as s:
        real = upsert_user(s, tenant="acme", sub="u_real", email="r@acme.example", name="R")
        s.expunge(real)
    with pytest.raises(GitHubAccessError) as info:
        _borrow(real, ["github:read"])
    assert info.value.reason == "no_delegation"
    with session_scope() as s:
        assert access.get_access().available_hint(s, real) is False


def test_not_configured_and_available_hint(make_user):
    ana = make_user(email="ana@acme.example", tenant="acme")
    with pytest.raises(GitHubAccessError) as info:
        _borrow(ana, ["github:read"])
    assert info.value.reason == "not_configured"
    with session_scope() as s:
        assert access.get_access().available_hint(s, ana) is False


def test_available_hint_is_true_with_a_live_delegation_and_makes_no_request(world, make_user):
    from code0.auth.sessions import upsert_user

    with session_scope() as s:
        real = upsert_user(s, tenant="acme", sub="u_real", email="r@acme.example", name="R")
        s.expunge(real)
    _give_delegation(world, real)
    with session_scope() as s:
        assert access.get_access().available_hint(s, real) is True
    assert world.requests == []


def test_pat_access_returns_the_configured_token(monkeypatch, make_user):
    monkeypatch.setenv("CODE0_GITHUB_SOURCE", "pat")
    monkeypatch.setenv("CODE0_GITHUB_TOKEN", "ghp_the_local_pat")
    monkeypatch.setenv("CODE0_GITHUB_ORG", "localOrg")
    reset_settings()
    ana = make_user(email="ana@acme.example", tenant="acme")
    assert isinstance(access.get_access(), access.PatAccess)
    got = _borrow(ana, ["github:code.write"])
    assert got.token == "ghp_the_local_pat" and got.account == "localOrg"
    with session_scope() as s:
        assert access.get_access().available_hint(s, ana) is True
    monkeypatch.delenv("CODE0_GITHUB_TOKEN")
    reset_settings()
    with pytest.raises(GitHubAccessError) as info:
        _borrow(ana, ["github:read"])
    assert info.value.reason == "not_configured"


def test_set_access_overrides_and_restores():
    marker = object()
    access.set_access(marker)
    assert access.get_access() is marker
    access.set_access(None)
    assert isinstance(access.get_access(), access.Zer0Access)


def test_client_for_uses_the_configured_api_url_and_hides_the_token(fake_github):
    token = BorrowedToken(token="ghs_x", expires_at=utcnow(), scopes=("github:read",), account="o")
    client = access.client_for(token)
    assert fake_github.url in repr(client) and "ghs_x" not in repr(client)


def test_to_app_error_maps_reason_status_and_zer0_sentence():
    from code0.github.exchange import access_error

    e = access.to_app_error(access_error("not_connected", "GitHub is not connected for beta."))
    assert (e.status, e.code, e.message) == (409, "conflict", "Connect GitHub for your team in Zer0 first.")
    assert e.detail == {"reason": "github_not_connected", "zer0": "GitHub is not connected for beta."}
    e = access.to_app_error(access_error("unavailable"))
    assert (e.status, e.code, e.detail) == (503, "unavailable", {"reason": "github_unavailable"})
    for reason in ("not_configured", "no_delegation", "scope", "refused"):
        assert access.to_app_error(access_error(reason)).status == 409
