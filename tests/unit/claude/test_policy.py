"""R2-A: the Claude login policy (spec/architecture.md → "The Claude login policy"). Real Postgres — the
policy reads ``tenant_settings`` — and a spy credential store proving it never touches the store."""

from __future__ import annotations

import pytest
from cryptography.fernet import Fernet

from code0.claude import policy
from code0.claude.policy import (
    CHECK_SHARED,
    NO_LOGIN_MESSAGE,
    OwnerFallbackPolicy,
    describe,
    get_policy,
    require_login,
    reset_policy,
    set_policy,
)
from code0.config import get_settings, reset_settings
from code0.db.engine import session_scope
from code0.db.models import TenantSettings
from code0.errors import AppError
from code0.tenants import store as store_mod


class SpyStore:
    name = "db"

    def __init__(self):
        self.calls: list[tuple] = []

    def get(self, tenant):
        self.calls.append(("get", tenant))

    def put(self, tenant, token):
        self.calls.append(("put", tenant))

    def delete(self, tenant):
        self.calls.append(("delete", tenant))


@pytest.fixture
def spy():
    s = SpyStore()
    store_mod.set_store(s)
    yield s
    store_mod.reset_store()


@pytest.fixture
def db_mode(monkeypatch):
    monkeypatch.setenv("CODE0_CREDENTIALS_STORE", "db")
    monkeypatch.setenv("CODE0_CREDENTIALS_KEY", Fernet.generate_key().decode())
    monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
    reset_settings()


@pytest.fixture
def production(monkeypatch, db_mode):
    monkeypatch.setenv("CODE0_ENV", "production")
    monkeypatch.setenv("CODE0_SESSION_SECRET", "p" * 40)
    monkeypatch.setenv("CODE0_DEMOS_URL", "https://demos.example.test")
    reset_settings()
    assert not get_settings().is_local


def flag(tenant: str, value: bool = True) -> None:
    with session_scope() as s:
        s.merge(TenantSettings(tenant=tenant, claude_token_set=value))


def decide(tenant, kind="build"):
    return get_policy().decide(tenant, kind)


def test_owner_tenant_builds_on_the_owner_pool(db_mode, spy):
    d = decide("smalltech")
    assert (d.source, d.pool, d.shared, d.allowed, d.reason) == ("owner", "owner", False, True, None)
    assert spy.calls == []


def test_a_tenant_without_a_login_falls_back_to_the_owner(db_mode, spy):
    d = decide("acme")
    assert (d.source, d.pool, d.shared, d.allowed) == ("owner", "owner", True, True)
    assert spy.calls == []


def test_a_tenant_with_its_own_login_gets_its_own_pool(db_mode, spy):
    flag("beta")
    d = decide("beta")
    assert (d.tenant, d.source, d.pool, d.shared, d.allowed) == ("beta", "tenant", "tenant:beta", False, True)
    assert decide("acme").pool == "owner"      # an unflagged neighbour is unaffected
    flag("beta", False)
    assert decide("beta").source == "owner"    # removing the login moves new work to the shared pool
    assert spy.calls == []


def test_check_is_refused_on_the_shared_login_only(db_mode, spy):
    d = decide("acme", "check")
    assert d.allowed is False and d.reason == CHECK_SHARED and d.shared is True
    assert decide("smalltech", "check").allowed is True
    flag("beta")
    assert decide("beta", "check").allowed is True and decide("beta", "check").pool == "tenant:beta"
    assert spy.calls == []


@pytest.mark.parametrize("kind", ["intake", "build", "iterate", "retry", "mcp"])
def test_every_non_check_kind_decides_alike(db_mode, kind):
    assert decide("acme", kind).pool == "owner" and decide("acme", kind).allowed


def test_env_store_ignores_a_tenants_flag(monkeypatch, spy):
    monkeypatch.setenv("CODE0_CREDENTIALS_STORE", "env")
    reset_settings()
    flag("beta")
    d = decide("beta")
    assert (d.source, d.pool, d.shared, d.allowed) == ("owner", "owner", True, True)
    with session_scope() as s:
        assert get_policy().pools(s, {"beta"}) == {"beta": "owner"}
    assert spy.calls == []


def test_production_without_an_owner_login_refuses_everyone(production, spy):
    for tenant in ("smalltech", "acme"):
        d = decide(tenant)
        assert (d.source, d.pool, d.shared, d.allowed, d.reason) == ("none", None, False, False,
                                                                      NO_LOGIN_MESSAGE)
    flag("beta")                                  # a team's own login still works
    assert decide("beta").allowed and decide("beta").pool == "tenant:beta"
    assert spy.calls == []


def test_check_on_a_fallback_team_with_no_owner_login_is_none_not_shared(production, spy):
    d = decide("acme", "check")
    assert (d.source, d.pool, d.shared, d.allowed, d.reason) == ("none", None, False, False,
                                                                  NO_LOGIN_MESSAGE)
    with pytest.raises(AppError) as e:
        require_login("acme", "check")
    assert e.value.message == NO_LOGIN_MESSAGE and e.value.detail == {"reason": "no_claude_login"}
    flag("smalltech")                             # an owner login exists again: the shared refusal returns
    d = decide("acme", "check")
    assert d.allowed is False and d.reason == CHECK_SHARED and d.source == "owner" and d.shared
    assert spy.calls == []


def test_production_env_store_with_the_owner_flag_set_is_still_none(production, monkeypatch, spy):
    monkeypatch.setenv("CODE0_CREDENTIALS_STORE", "env")
    reset_settings()
    flag("smalltech")                             # rule 1: the flag counts only when the store is not env
    for tenant, kind in (("smalltech", "build"), ("acme", "build"), ("acme", "check")):
        d = decide(tenant, kind)
        assert (d.source, d.pool, d.allowed, d.reason) == ("none", None, False, NO_LOGIN_MESSAGE)
    assert spy.calls == []


def test_production_with_the_owner_flag_allows_fallback(production, spy):
    flag("smalltech")
    assert decide("smalltech").allowed
    d = decide("acme")
    assert (d.source, d.pool, d.shared, d.allowed) == ("owner", "owner", True, True)
    assert spy.calls == []


def test_production_with_the_oauth_token_env_allows_it(production, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat01-" + "x" * 30)
    reset_settings()
    assert decide("acme").allowed and decide("smalltech").allowed


def test_pools_maps_tenants_without_the_store(db_mode, spy):
    flag("beta")
    flag("smalltech")                             # the owner tenant is always the owner pool
    with session_scope() as s:
        got = get_policy().pools(s, {"smalltech", "acme", "beta"})
        assert get_policy().pools(s, set()) == {}
    assert got == {"smalltech": "owner", "acme": "owner", "beta": "tenant:beta"}
    assert spy.calls == []


def test_require_login_without_any_login_is_a_409(production):
    with pytest.raises(AppError) as e:
        require_login("acme", "build")
    assert e.value.status == 409 and e.value.code == "conflict"
    assert e.value.message == NO_LOGIN_MESSAGE and e.value.detail == {"reason": "no_claude_login"}


def test_require_login_passes_an_allowed_decision(db_mode):
    d = require_login("acme", "iterate")
    assert d.pool == "owner" and d.shared


class QuotaPolicy:
    name = "quota"

    def decide(self, tenant, kind, *, session=None):
        return policy.LoginDecision(tenant, "owner", "owner", True, False, "Quota used")

    def pools(self, session, tenants):
        return {t: "owner" for t in tenants}


def test_a_refusing_policy_is_a_409_with_its_reason_and_reset_restores_the_default(db_mode):
    set_policy(QuotaPolicy())
    with pytest.raises(AppError) as e:
        require_login("acme", "build")
    assert e.value.status == 409 and e.value.message == "Quota used"
    assert e.value.detail == {"reason": "claude_login_refused"}
    reset_policy()
    assert isinstance(get_policy(), OwnerFallbackPolicy) and get_policy().name == "owner_fallback"
    assert require_login("acme", "build").allowed
    set_policy(QuotaPolicy())
    set_policy(None)
    assert isinstance(get_policy(), OwnerFallbackPolicy)


def test_describe(db_mode, spy):
    flag("smalltech")
    s = describe("smalltech")
    assert (s.source, s.default_for_others, s.shared) == ("tenant", True, False)
    a = describe("acme")
    assert (a.source, a.shared, a.default_for_others) == ("owner", True, False)
    flag("beta")
    b = describe("beta")
    assert (b.source, b.shared, b.default_for_others) == ("tenant", False, False)
    assert spy.calls == []


def test_describe_of_the_owner_tenant_without_a_flag_is_the_owner_login(db_mode):
    s = describe("smalltech")
    assert (s.source, s.shared, s.default_for_others) == ("owner", False, True)


def test_describe_in_production_without_a_login_is_none(production):
    s = describe("acme")
    assert (s.source, s.shared) == ("none", False)
