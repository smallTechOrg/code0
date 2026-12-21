"""R2-D — ``PoolCredentialProvider.env_for_pool`` (spec/architecture.md → "Credentials (R2-D)")."""

from __future__ import annotations

import pytest
from cryptography.fernet import Fernet

from code0.claude.credentials import (
    MISSING_LOGIN,
    NoClaudeLogin,
    OwnerLoginProvider,
    PoolCredentialProvider,
    get_credential_provider,
)
from code0.claude.policy import NO_LOGIN_MESSAGE
from code0.config import get_settings, reset_settings
from code0.tenants.store import CredentialKeyError, get_store

OWNER = "sk-ant-oat01-OWNER" + "Ow9" * 12
SMALLTECH = "sk-ant-oat01-SMALLTECH" + "St1" * 12
BETA = "sk-ant-oat01-BETA" + "Be2" * 12
T = "CLAUDE_CODE_OAUTH_TOKEN"


@pytest.fixture
def use(monkeypatch):
    def _use(store="db", **env):
        monkeypatch.setenv("CODE0_CREDENTIALS_STORE", store)
        monkeypatch.setenv("CODE0_CREDENTIALS_KEY", Fernet.generate_key().decode())
        monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        reset_settings()
        from code0.tenants.store import reset_store

        reset_store()
        return get_credential_provider()

    return _use


PROD = {"CODE0_ENV": "production", "CODE0_SESSION_SECRET": "p" * 40,
        "CODE0_DEMOS_URL": "https://demos.example.test"}


def test_owner_pool_is_the_oauth_token(use):
    p = use(CLAUDE_CODE_OAUTH_TOKEN=OWNER)
    assert p.env_for_pool("owner") == {T: OWNER}


def test_owner_pool_prefers_the_owner_tenants_stored_token(use):
    p = use(CLAUDE_CODE_OAUTH_TOKEN=OWNER)
    get_store().put("smalltech", SMALLTECH)           # read whatever claude_token_set says
    assert p.env_for_pool("owner") == {T: SMALLTECH}


def test_owner_pool_follows_the_owner_tenant_setting(use):
    p = use(CODE0_ZER0_TENANT="acme", CLAUDE_CODE_OAUTH_TOKEN=OWNER)
    get_store().put("smalltech", SMALLTECH)           # not the owner tenant now
    get_store().put("acme", BETA)
    assert p.env_for_pool("owner") == {T: BETA}


def test_owner_pool_locally_without_any_token_is_the_logged_in_cli(use):
    assert get_settings().is_local
    assert use().env_for_pool("owner") == {}


def test_owner_pool_in_production_without_a_token_is_no_login(use):
    p = use(**PROD)
    with pytest.raises(NoClaudeLogin) as e:
        p.env_for_pool("owner")
    assert e.value.reason == NO_LOGIN_MESSAGE


def test_tenant_pool_is_that_tenants_stored_token(use):
    p = use(CLAUDE_CODE_OAUTH_TOKEN=OWNER)
    get_store().put("beta", BETA)
    assert p.env_for_pool("tenant:beta") == {T: BETA}
    assert BETA not in repr(p) and OWNER not in repr(p)


def test_tenant_pool_without_a_stored_token_is_the_missing_login_sentence(use):
    p = use(CLAUDE_CODE_OAUTH_TOKEN=OWNER)
    with pytest.raises(NoClaudeLogin) as e:
        p.env_for_pool("tenant:beta")
    assert e.value.reason == MISSING_LOGIN
    assert MISSING_LOGIN.startswith("This team's saved Claude login is missing — a code0 admin can save it")


@pytest.mark.parametrize("pool", ["", "tenant:", "bogus", "owner2"])
def test_a_malformed_pool_is_no_login(use, pool):
    p = use(CLAUDE_CODE_OAUTH_TOKEN=OWNER)
    with pytest.raises(NoClaudeLogin):
        p.env_for_pool(pool)


def test_env_store_has_no_tenant_logins(use):
    p = use("env", CLAUDE_CODE_OAUTH_TOKEN=OWNER)
    assert isinstance(p, PoolCredentialProvider) and p.store is None
    assert p.env_for_pool("owner") == {T: OWNER}
    with pytest.raises(NoClaudeLogin):
        p.env_for_pool("tenant:beta")


def test_an_unreadable_store_raises_the_store_error(use):
    p = use()
    get_store().put("beta", BETA)
    p = use()                                           # a new key: the stored value can't be decrypted
    with pytest.raises(CredentialKeyError):
        p.env_for_pool("tenant:beta")


def test_owner_login_provider_stays_the_cli_default(use):
    use(CLAUDE_CODE_OAUTH_TOKEN=OWNER)
    assert OwnerLoginProvider().env_for("any") == {T: OWNER}
    use()
    assert OwnerLoginProvider().env_for("any") == {}
