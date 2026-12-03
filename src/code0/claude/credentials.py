"""Per-tenant Claude credential seam (spec/agent.md §4.2).

Phase 1: ``OwnerLoginProvider`` — the tenant owner's Pro login. Locally the logged-in CLI uses its
own credentials (empty env); in the cloud ``CLAUDE_CODE_OAUTH_TOKEN`` (from ``claude setup-token``)
is passed through. Values are never logged.
"""

from __future__ import annotations

from typing import Protocol

from code0.config import Settings, get_settings


class ClaudeCredentialProvider(Protocol):
    def env_for(self, tenant: str) -> dict[str, str]: ...


class OwnerLoginProvider:
    def __init__(self, settings: Settings | None = None):
        self._settings = settings

    def env_for(self, tenant: str) -> dict[str, str]:
        settings = self._settings or get_settings()
        token = settings.claude_code_oauth_token
        if token is not None and token.get_secret_value():
            return {"CLAUDE_CODE_OAUTH_TOKEN": token.get_secret_value()}
        return {}


def get_credential_provider() -> ClaudeCredentialProvider:
    return OwnerLoginProvider()
