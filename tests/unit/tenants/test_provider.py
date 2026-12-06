"""4C — ``TenantCredentialProvider`` resolution (spec/architecture.md → "Tenant Claude logins") and the
token validation / ``require_claude_login`` gate."""

from __future__ import annotations

import pytest
from cryptography.fernet import Fernet

from code0.claude.credentials import (
    OwnerLoginProvider,
    TenantCredentialProvider,
    get_credential_provider,
)
from code0.errors import AppError
from code0.tenants import service
from code0.tenants.store import CredentialKeyError, get_store

SENTINEL = "sk-ant-oat01-SENTINEL" + "Zq7" * 12
OWNER = "sk-ant-oat01-OWNER" + "Ow9" * 12


@pytest.fixture
def db_store(use_store):
    use_store("db", CODE0_CREDENTIALS_KEY=Fernet.generate_key().decode())
    return get_store()


def test_env_store_keeps_the_phase_1_to_3_owner_login(use_store, monkeypatch):
    use_store("env", CLAUDE_CODE_OAUTH_TOKEN=OWNER)
    p = get_credential_provider()
    assert isinstance(p, OwnerLoginProvider)
    assert p.env_for("acme") == {"CLAUDE_CODE_OAUTH_TOKEN": OWNER} and p.source("acme") == "owner"
    service.require_claude_login("acme")                     # never refuses with the env store


def test_tenant_token_wins_over_the_owner(db_store, use_store):
    use_store("db", CLAUDE_CODE_OAUTH_TOKEN=OWNER)
    store = get_store()
    store.put("smalltech", SENTINEL)
    p = get_credential_provider()
    assert isinstance(p, TenantCredentialProvider)
    assert p.env_for("smalltech") == {"CLAUDE_CODE_OAUTH_TOKEN": SENTINEL}
    assert p.source("smalltech") == "tenant"
    assert SENTINEL not in repr(p)


def test_home_tenant_without_its_own_token_falls_back_to_the_owner(use_store):
    use_store("db", CODE0_CREDENTIALS_KEY=Fernet.generate_key().decode(),
              CLAUDE_CODE_OAUTH_TOKEN=OWNER)
    p = get_credential_provider()
    assert p.source("smalltech") == "owner"
    assert p.env_for("smalltech") == {"CLAUDE_CODE_OAUTH_TOKEN": OWNER}
    assert service.require_claude_login("smalltech") == "owner"


def test_local_dev_home_tenant_with_no_token_anywhere_uses_the_logged_in_cli(db_store, settings):
    from code0.config import get_settings

    assert get_settings().claude_code_oauth_token is None
    p = get_credential_provider()
    assert p.source("smalltech") == "owner" and p.env_for("smalltech") == {}
    assert service.require_claude_login("smalltech") == "owner"


def test_other_tenant_without_a_token_has_none_and_is_refused(db_store):
    p = get_credential_provider()
    assert p.source("acme") == "none" and p.env_for("acme") == {}
    with pytest.raises(AppError) as e:
        service.require_claude_login("acme")
    assert e.value.status == 409 and e.value.code == "conflict"
    assert e.value.message == service.NO_LOGIN_MESSAGE
    assert e.value.message.startswith("No Claude login for this team yet")
    db_store.put("acme", SENTINEL)
    assert service.require_claude_login("acme") == "tenant"


def test_home_tenant_follows_code0_zer0_tenant(use_store):
    use_store("db", CODE0_CREDENTIALS_KEY=Fernet.generate_key().decode(), CODE0_ZER0_TENANT="acme")
    p = get_credential_provider()
    assert p.source("acme") == "owner" and p.source("smalltech") == "none"


def test_store_failure_is_a_503_not_a_leak(use_store):
    use_store("db", CODE0_CREDENTIALS_KEY=Fernet.generate_key().decode())
    get_store().put("acme", SENTINEL)
    use_store("db", CODE0_CREDENTIALS_KEY=Fernet.generate_key().decode())
    with pytest.raises(CredentialKeyError):
        get_credential_provider().env_for("acme")
    with pytest.raises(AppError) as e:
        service.require_claude_login("acme")
    assert e.value.status == 503 and "credentials key" in e.value.message


@pytest.mark.parametrize("raw,ok", [
    ("x" * 20, True), ("x" * 1000, True), ("  " + "x" * 30 + "\n", True),
    ("x" * 19, False), ("x" * 1001, False), ("abc def ghi jkl mno pqr", False),
    ("x" * 15 + "\n" + "x" * 15, False), ("", False), (None, False), (12345678901234567890123, False),
])
def test_token_validation(raw, ok):
    if ok:
        assert service.clean_token(raw) == raw.strip()
    else:
        with pytest.raises(AppError) as e:
            service.clean_token(raw)
        assert e.value.code == "validation" and e.value.detail["field"] == "token"
        if isinstance(raw, str) and raw:
            assert raw.strip() not in e.value.message
