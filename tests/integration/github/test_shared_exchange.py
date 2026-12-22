"""R3-C audit low (folded into R3-D): one ``Zer0Exchange`` per settings, so the discovery document is
fetched once however many borrows (and sign-in exchanges) follow."""

from __future__ import annotations

from datetime import timedelta

import pytest

from code0.auth.sessions import upsert_user
from code0.db.engine import session_scope
from code0.db.models import utcnow
from code0.github import access, delegations
from code0.github.exchange import Delegation, Zer0Exchange, shared_exchange


@pytest.fixture(autouse=True)
def _reset():
    access.reset_caches()
    yield
    access.reset_caches()


@pytest.fixture
def discovery_gets(monkeypatch):
    seen: list[str] = []
    real = Zer0Exchange._read

    def spy(self, client, method, url, **kw):
        if method == "GET":
            seen.append(url)
        return real(self, client, method, url, **kw)

    monkeypatch.setattr(Zer0Exchange, "_read", spy)
    return seen


def test_two_borrows_make_one_discovery_get(fake_exchange, discovery_gets):
    fake_exchange.connected["acme"] = "acme-org"
    with session_scope() as s:
        user = upsert_user(s, tenant="acme", sub="u_shared", email="shared@acme.example", name="Shared")
        delegations.save(s, user, Delegation(token=fake_exchange.make_delegation("acme", user.sub),
                                             expires_at=utcnow() + timedelta(hours=12)))
        acc = access.get_access()
        a = acc.borrow(s, user, ["github:read"])
        b = acc.borrow(s, user, ["github:code.write"])      # another scope set: a second POST, same discovery
    assert a.token != b.token
    assert len([r for r in fake_exchange.requests if r["kind"] == "github"]) == 2
    assert len(discovery_gets) == 1


def test_the_instance_is_shared_per_settings_and_reset_with_the_caches(fake_exchange):
    from code0.config import get_settings

    one = shared_exchange(get_settings())
    assert shared_exchange(get_settings()) is one
    access.reset_caches()
    assert shared_exchange(get_settings()) is not one
