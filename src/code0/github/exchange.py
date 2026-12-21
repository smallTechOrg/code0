"""Zer0 token exchange (RFC 8693; zer0 ``spec/identity.md`` C.1/C.5). R3-B: the constants and value types
are final; ``Zer0Exchange``'s methods are stubs that R3-C replaces."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover
    import httpx

    from code0.config import Settings

GRANT_TOKEN_EXCHANGE = "urn:ietf:params:oauth:grant-type:token-exchange"
TYPE_JWT = "urn:ietf:params:oauth:token-type:jwt"
TYPE_DELEGATION = "urn:zer0:params:oauth:token-type:delegation"
TYPE_ACCESS_TOKEN = "urn:ietf:params:oauth:token-type:access_token"
SCOPE_READ, SCOPE_WRITE = "github:read", "github:write"
SCOPE_CODE_WRITE, SCOPE_REPO_CREATE = "github:code.write", "github:repo.create"

REASONS = ("not_configured", "no_delegation", "not_connected", "scope", "unavailable", "refused")


@dataclass(frozen=True)
class Delegation:
    token: str = field(repr=False)
    expires_at: datetime


@dataclass(frozen=True)
class BorrowedToken:
    token: str = field(repr=False)
    expires_at: datetime
    scopes: tuple[str, ...]
    account: str


class GitHubAccessError(Exception):
    """Why GitHub access could not be had (``reason`` ∈ ``REASONS``); ``status`` is 409, or 503 for
    ``unavailable``."""

    def __init__(self, reason: str, message: str, *, zer0_message: str | None = None,
                 status: int | None = None):
        super().__init__(message)
        self.reason = reason
        self.message = message
        self.zer0_message = zer0_message
        self.status = status if status is not None else (503 if reason == "unavailable" else 409)


class Zer0Exchange:
    def __init__(self, settings: Settings, *, transport: httpx.BaseTransport | None = None):
        self.settings = settings
        self.transport = transport

    def delegate(self, id_token: str) -> Delegation:
        """Exchange 1: a person's ID token → a Zer0 delegation (R3-C)."""
        raise NotImplementedError("R3-C")

    def borrow(self, subject_token: str, scopes: Sequence[str]) -> BorrowedToken:
        """Exchange 2: a delegation → a GitHub installation token (R3-C)."""
        raise NotImplementedError("R3-C")
