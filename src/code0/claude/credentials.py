"""Claude credentials per login pool (spec/architecture.md → "Credentials (R2-D)"; spec/agent.md §4.2).

A **pool** is one Claude login (``tenancy.OWNER_POOL`` or ``tenant:<t>``). Which pool a call runs on is the
policy's decision (``claude.policy``) or, for a running build, the pool the dispatcher recorded in
``builds.claude_pool``; this module only turns a pool into the credential env.

- ``PoolCredentialProvider.env_for_pool("owner")`` = the **owner login**: the owner tenant's stored token
  (store ≠ ``env``; read whatever ``claude_token_set`` says) → else ``CLAUDE_CODE_OAUTH_TOKEN`` → else, locally,
  ``{}`` (the developer's logged-in CLI) → else ``NoClaudeLogin``.
- ``env_for_pool("tenant:<t>")`` = ``{"CLAUDE_CODE_OAUTH_TOKEN": store.get(t)}``; a missing value →
  ``NoClaudeLogin`` (the login was removed after dispatch).
- ``OwnerLoginProvider`` stays only as ``cli.child_env``'s default (the ``CLAUDE_CODE_OAUTH_TOKEN``
  pass-through, no store).

Values are never logged.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

from code0.config import Settings, get_settings
from code0.tenancy import OWNER_POOL

if TYPE_CHECKING:  # pragma: no cover
    from code0.tenants.store import TenantCredentialStore

TOKEN_ENV = "CLAUDE_CODE_OAUTH_TOKEN"
TENANT_PREFIX = "tenant:"
MISSING_LOGIN = ("This team's saved Claude login is missing — a code0 admin can save it again in "
                 "Settings; then retry the build.")


class NoClaudeLogin(Exception):
    """The pool's login is gone. ``reason`` is a plain sentence fit for a card / failure reason."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class ClaudeCredentialProvider(Protocol):
    def env_for_pool(self, pool: str) -> dict[str, str]: ...   # raises NoClaudeLogin / CredentialStoreError


class TenantEnvProvider(Protocol):
    def env_for(self, tenant: str) -> dict[str, str]: ...


class OwnerLoginProvider:
    """``CLAUDE_CODE_OAUTH_TOKEN`` pass-through (``cli.child_env``'s default)."""

    def __init__(self, settings: Settings | None = None):
        self._settings = settings

    def __repr__(self) -> str:
        return "OwnerLoginProvider()"

    def env_for(self, tenant: str) -> dict[str, str]:
        settings = self._settings or get_settings()
        token = settings.claude_code_oauth_token
        if token is not None and token.get_secret_value():
            return {TOKEN_ENV: token.get_secret_value()}
        return {}


class PoolCredentialProvider:
    def __init__(self, store: "TenantCredentialStore | None", settings: Settings | None = None):
        self.store = store
        self._settings = settings

    def __repr__(self) -> str:
        return f"PoolCredentialProvider(store={getattr(self.store, 'name', None)!r})"

    def _owner_env(self, settings: Settings) -> dict[str, str]:
        if self.store is not None:
            stored = self.store.get(settings.owner_tenant)
            if stored:
                return {TOKEN_ENV: stored}
        token = settings.claude_code_oauth_token
        if token is not None and token.get_secret_value():
            return {TOKEN_ENV: token.get_secret_value()}
        if settings.is_local:
            return {}
        from code0.claude.policy import NO_LOGIN_MESSAGE

        raise NoClaudeLogin(NO_LOGIN_MESSAGE)

    def env_for_pool(self, pool: str) -> dict[str, str]:
        settings = self._settings or get_settings()
        if pool == OWNER_POOL:
            return self._owner_env(settings)
        if pool.startswith(TENANT_PREFIX) and len(pool) > len(TENANT_PREFIX):
            token = self.store.get(pool[len(TENANT_PREFIX):]) if self.store is not None else None
            if token:
                return {TOKEN_ENV: token}
        raise NoClaudeLogin(MISSING_LOGIN)


def get_credential_provider(settings: Settings | None = None) -> ClaudeCredentialProvider:
    """``PoolCredentialProvider`` over the process-wide store (``None`` for ``CODE0_CREDENTIALS_STORE=env``)."""
    from code0.tenants.store import get_store

    settings = settings or get_settings()
    return PoolCredentialProvider(get_store(settings), settings)
