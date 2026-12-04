"""Per-tenant Claude credential seam (spec/agent.md §4.2; spec/architecture.md → "Tenant Claude logins").

- ``OwnerLoginProvider`` (Phases 1–3, and ``CODE0_CREDENTIALS_STORE=env``): the owner's Pro login.
  Locally the logged-in CLI uses its own credentials (empty env); in the cloud
  ``CLAUDE_CODE_OAUTH_TOKEN`` (from ``claude setup-token``) is passed through.
- ``TenantCredentialProvider`` (Phase 4, slice 4C; stores ``db``/``secretmanager``): for tenant T,
  T's stored token → ``{"CLAUDE_CODE_OAUTH_TOKEN": token}`` (source ``tenant``); else, for the home
  tenant (``CODE0_ZER0_TENANT``) the owner provider (source ``owner``; locally ``{}`` = the logged-in
  CLI); else ``{}`` with source ``none`` — callers refuse with 409 before any CLI call
  (``code0.tenants.service.require_claude_login``).

Values are never logged.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal, Protocol

from code0.config import Settings, get_settings

if TYPE_CHECKING:  # pragma: no cover
    from code0.tenants.store import TenantCredentialStore

Source = Literal["tenant", "owner", "none"]
TOKEN_ENV = "CLAUDE_CODE_OAUTH_TOKEN"


class ClaudeCredentialProvider(Protocol):
    def env_for(self, tenant: str) -> dict[str, str]: ...

    def source(self, tenant: str) -> Source: ...


class OwnerLoginProvider:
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

    def source(self, tenant: str) -> Source:
        return "owner"


class TenantCredentialProvider:
    """Tenant store → else the owner login for the home tenant → else nothing."""

    def __init__(self, store: "TenantCredentialStore", owner: OwnerLoginProvider,
                 settings: Settings | None = None):
        self.store = store
        self.owner = owner
        self._settings = settings

    def __repr__(self) -> str:
        return f"TenantCredentialProvider(store={self.store.name!r})"

    def _home(self, tenant: str) -> bool:
        return tenant == (self._settings or get_settings()).zer0_tenant

    def source(self, tenant: str) -> Source:
        if self.store.get(tenant):
            return "tenant"
        return "owner" if self._home(tenant) else "none"

    def env_for(self, tenant: str) -> dict[str, str]:
        token = self.store.get(tenant)
        if token:
            return {TOKEN_ENV: token}
        if self._home(tenant):
            return self.owner.env_for(tenant)
        return {}


def get_credential_provider(settings: Settings | None = None) -> ClaudeCredentialProvider:
    """By ``CODE0_CREDENTIALS_STORE``: ``env`` → ``OwnerLoginProvider`` (Phases 1–3 behaviour);
    ``db`` / ``secretmanager`` → ``TenantCredentialProvider`` over the process-wide store."""
    from code0.tenants.store import get_store

    settings = settings or get_settings()
    store = get_store(settings)
    if store is None:
        return OwnerLoginProvider(settings)
    return TenantCredentialProvider(store, OwnerLoginProvider(settings), settings)
