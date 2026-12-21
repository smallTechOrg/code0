"""4C / R2-D — the credential seam's gate behaviour and token validation.

R2-D rewrote the per-tenant provider cases (``TenantCredentialProvider`` + ``require_claude_login`` are gone):
their replacements are ``tests/unit/claude/test_pool_credentials.py`` (pool → env) and
``tests/unit/claude/test_policy.py`` (``require_login``). What stays here: the ``env`` store's
pass-through default, the gate through the policy, and the 503 on an unreadable store."""

from __future__ import annotations

import pytest
from cryptography.fernet import Fernet

from code0.claude.credentials import OwnerLoginProvider, get_credential_provider
from code0.claude.policy import NO_LOGIN_MESSAGE, require_login
from code0.errors import AppError
from code0.tenants import service
from code0.tenants.store import CredentialKeyError, get_store

SENTINEL = "sk-ant-oat01-SENTINEL" + "Zq7" * 12
OWNER = "sk-ant-oat01-OWNER" + "Ow9" * 12


def test_env_store_keeps_the_phase_1_to_3_owner_login(use_store):
    use_store("env", CLAUDE_CODE_OAUTH_TOKEN=OWNER)
    assert OwnerLoginProvider().env_for("acme") == {"CLAUDE_CODE_OAUTH_TOKEN": OWNER}
    assert get_credential_provider().env_for_pool("owner") == {"CLAUDE_CODE_OAUTH_TOKEN": OWNER}
    assert require_login("acme", "build").pool == "owner"      # the env store never refuses a fallback team


def test_a_team_without_its_own_login_is_no_longer_refused(use_store):
    use_store("db", CODE0_CREDENTIALS_KEY=Fernet.generate_key().decode(), CLAUDE_CODE_OAUTH_TOKEN=OWNER)
    d = require_login("acme", "build")                          # R2-D: was a 409 before the owner fallback
    assert (d.source, d.pool, d.shared) == ("owner", "owner", True)


def test_no_owner_login_in_production_is_the_409_sentence(use_store, monkeypatch):
    use_store("db", CODE0_CREDENTIALS_KEY=Fernet.generate_key().decode(), CODE0_ENV="production",
              CODE0_SESSION_SECRET="p" * 40, CODE0_DEMOS_URL="https://demos.example.test")
    with pytest.raises(AppError) as e:
        require_login("acme", "build")
    assert e.value.status == 409 and e.value.message == NO_LOGIN_MESSAGE
    assert e.value.message.startswith("No Claude login for this team yet")


def test_store_failure_is_a_503_not_a_leak(use_store):
    use_store("db", CODE0_CREDENTIALS_KEY=Fernet.generate_key().decode())
    get_store().put("acme", SENTINEL)
    use_store("db", CODE0_CREDENTIALS_KEY=Fernet.generate_key().decode())
    with pytest.raises(CredentialKeyError):
        get_credential_provider().env_for_pool("tenant:acme")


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
