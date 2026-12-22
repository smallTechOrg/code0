"""Zer0 token exchange (RFC 8693; zer0 ``spec/identity.md`` C.1/C.5; spec/api.md → "Zer0 token exchange").

Two exchanges at Zer0's token endpoint (``token_endpoint`` of the discovery document of
``CODE0_ZER0_ISSUER``), authenticated as code0's own OIDC client (``client_secret_basic``):

1. ``delegate(id_token)`` — a person's ID token → a 12 h Zer0 *delegation* (at sign-in);
2. ``borrow(subject_token, scopes)`` — a delegation → a GitHub installation token for the person's team
   (``audience=github``).

Rules: 10 s timeout, no redirects (a 3xx is "unavailable"), proxy env ignored, response read up to 64 KB,
parameters only in the form body. Tokens are never logged, never in a ``repr`` and never in an error
message; ``event=zer0_exchange`` log lines carry ``kind``, ``tenant``, ``sub``, ``scope``, ``decision``,
``error`` and ``ms`` only.
"""

from __future__ import annotations

import base64
import re
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import quote

import httpx

from code0.logging import get_logger

if TYPE_CHECKING:  # pragma: no cover
    from code0.config import Settings

log = get_logger("code0.github.exchange")

GRANT_TOKEN_EXCHANGE = "urn:ietf:params:oauth:grant-type:token-exchange"
TYPE_JWT = "urn:ietf:params:oauth:token-type:jwt"
TYPE_DELEGATION = "urn:zer0:params:oauth:token-type:delegation"
TYPE_ACCESS_TOKEN = "urn:ietf:params:oauth:token-type:access_token"
SCOPE_READ, SCOPE_WRITE = "github:read", "github:write"
SCOPE_CODE_WRITE, SCOPE_REPO_CREATE = "github:code.write", "github:repo.create"

REASONS = ("not_configured", "no_delegation", "not_connected", "scope", "unavailable", "refused")

#: spec/api.md → "GitHub access errors" (the sentences shown to people)
MESSAGES = {
    "not_configured": "GitHub via Zer0 isn't set up for this code0 yet.",
    "no_delegation": "Sign out and sign in again so code0 can use GitHub for you.",
    "not_connected": "Connect GitHub for your team in Zer0 first.",
    "scope": "Your team's Zer0 admin needs to allow this for code0 on GitHub.",
    "unavailable": "GitHub or Zer0 is unavailable right now. Try again in a minute.",
    "refused": "code0 couldn't get GitHub access for you.",
}

TIMEOUT = 10.0                      # seconds, per exchange (discovery + token call); tests lower it
MAX_RESPONSE = 64 * 1024
DISCOVERY_TTL = 3600.0
ACCOUNT_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")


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


def access_error(reason: str, zer0_message: str | None = None) -> GitHubAccessError:
    """The error of ``reason`` with its standard sentence."""
    return GitHubAccessError(reason, MESSAGES[reason], zer0_message=zer0_message)


def clean_message(value: Any) -> str | None:
    """Zer0's ``error_description`` for display: control characters removed, ≤ 300 chars."""
    if not isinstance(value, str):
        return None
    text = _CONTROL.sub(" ", value).strip()
    return text[:300] or None


def is_configured(settings: Settings) -> bool:
    return bool(settings.zer0_issuer and settings.zer0_client_secret is not None)


def _utcnow() -> datetime:
    from code0.db.models import utcnow

    return utcnow()


class Zer0Exchange:
    def __init__(self, settings: Settings, *, transport: httpx.BaseTransport | None = None):
        self.settings = settings
        self.transport = transport
        self._discovery: tuple[dict[str, Any], float] | None = None

    def __repr__(self) -> str:   # never the client secret
        return f"Zer0Exchange(issuer={self.settings.zer0_issuer!r})"

    __str__ = __repr__

    # ---- public -----------------------------------------------------------------------------------

    def delegate(self, id_token: str, *, tenant: str | None = None, sub: str | None = None,
                 source: Literal["id_token", "identity"] = "id_token") -> Delegation:
        """Exchange 1: a person's ID token (``source="id_token"``, 12 h) or an MCP identity
        (``source="identity"``, 30 min; R4-B) → a Zer0 delegation. ``source`` is logged."""
        form = {"grant_type": GRANT_TOKEN_EXCHANGE, "subject_token": id_token,
                "subject_token_type": TYPE_JWT, "requested_token_type": TYPE_DELEGATION}
        body = self._exchange("delegation", form, tenant=tenant, sub=sub, scope=None, source=source)
        token, expires_in = self._token_and_ttl(body)
        return Delegation(token=token, expires_at=_utcnow() + timedelta(seconds=expires_in))

    def borrow(self, subject_token: str, scopes: Sequence[str], *, tenant: str | None = None,
               sub: str | None = None) -> BorrowedToken:
        """Exchange 2: a delegation → a GitHub installation token."""
        scope_list = tuple(scopes)
        form = {"grant_type": GRANT_TOKEN_EXCHANGE, "subject_token": subject_token,
                "subject_token_type": TYPE_DELEGATION, "requested_token_type": TYPE_ACCESS_TOKEN,
                "audience": "github", "scope": " ".join(scope_list)}
        body = self._exchange("github", form, tenant=tenant, sub=sub, scope=form["scope"])
        token, expires_in = self._token_and_ttl(body)
        account = body.get("github_account")
        if not isinstance(account, str) or not ACCOUNT_RE.match(account):
            self._note("github", tenant, sub, form["scope"], "error", "bad_github_account", None)
            raise access_error("refused")
        return BorrowedToken(token=token, expires_at=_utcnow() + timedelta(seconds=expires_in),
                             scopes=tuple(sorted(set(scope_list))), account=account)

    # ---- internals --------------------------------------------------------------------------------

    def _token_and_ttl(self, body: dict[str, Any]) -> tuple[str, int]:
        token, expires_in = body.get("access_token"), body.get("expires_in")
        if (not isinstance(token, str) or not token or isinstance(expires_in, bool)
                or not isinstance(expires_in, int) or expires_in <= 0):
            raise access_error("refused")
        return token, expires_in

    def _note(self, kind: str, tenant: str | None, sub: str | None, scope: str | None,
              decision: str, error: str | None, started: float | None, source: str | None = None) -> None:
        ms = int((time.monotonic() - started) * 1000) if started is not None else None
        extra = {"kind": kind, "tenant": tenant, "sub": sub, "scope": scope,
                 "decision": decision, "error": error, "ms": ms}
        if source is not None:
            extra["source"] = source
        log.info("zer0_exchange", extra=extra)

    def _client(self, timeout: float) -> httpx.Client:
        return httpx.Client(timeout=timeout, follow_redirects=False, trust_env=False,
                            transport=self.transport)

    def _basic(self) -> str:
        s = self.settings
        secret = s.zer0_client_secret.get_secret_value() if s.zer0_client_secret else ""
        raw = f"{quote(s.zer0_client_id, safe='')}:{quote(secret, safe='')}".encode()
        return "Basic " + base64.b64encode(raw).decode("ascii")

    def _read(self, client: httpx.Client, method: str, url: str, **kw) -> tuple[int, dict[str, Any] | None]:
        """One request; (status, parsed JSON object or None). Body read up to 64 KB (more → None)."""
        with client.stream(method, url, **kw) as resp:
            status = resp.status_code
            if 300 <= status < 400:
                return status, None
            data = bytearray()
            for chunk in resp.iter_bytes():
                data += chunk
                if len(data) > MAX_RESPONSE:
                    return status, None
        try:
            import json

            parsed = json.loads(bytes(data))
        except ValueError:
            return status, None
        return status, parsed if isinstance(parsed, dict) else None

    def _token_endpoint(self, client: httpx.Client) -> str:
        now = time.monotonic()
        if self._discovery is not None and now - self._discovery[1] < DISCOVERY_TTL:
            doc = self._discovery[0]
        else:
            issuer = (self.settings.zer0_issuer or "").rstrip("/")
            status, doc = self._read(client, "GET", f"{issuer}/.well-known/openid-configuration",
                                     headers={"Accept": "application/json"})
            if (status != 200 or doc is None or not isinstance(doc.get("token_endpoint"), str)
                    or str(doc.get("issuer", "")).rstrip("/") != issuer):
                raise access_error("unavailable")
            self._discovery = (doc, now)
        return doc["token_endpoint"]

    def _exchange(self, kind: str, form: dict[str, str], *, tenant: str | None, sub: str | None,
                  scope: str | None, source: str | None = None) -> dict[str, Any]:
        if not is_configured(self.settings):
            raise access_error("not_configured")
        started = time.monotonic()
        timeout = float(TIMEOUT)
        try:
            with self._client(timeout) as client:
                endpoint = self._token_endpoint(client)
                remaining = max(0.1, timeout - (time.monotonic() - started))
                status, body = self._read(
                    client, "POST", endpoint, data=form, timeout=remaining,
                    headers={"Authorization": self._basic(), "Accept": "application/json"})
        except GitHubAccessError as err:
            self._note(kind, tenant, sub, scope, "error", err.reason, started, source)
            raise
        except (httpx.HTTPError, OSError, ValueError) as exc:
            self._note(kind, tenant, sub, scope, "error", type(exc).__name__, started, source)
            raise access_error("unavailable") from None
        if status == 200 and body is not None:
            self._note(kind, tenant, sub, scope, "ok", None, started, source)
            return body
        err = self._map_error(status, body)
        self._note(kind, tenant, sub, scope, "error",
                   (body or {}).get("error") if isinstance((body or {}).get("error"), str)
                   else f"http_{status}", started, source)
        if status == 401:
            log.error("zer0_exchange_unauthorized", extra={"kind": kind, "status": status})
        raise err

    @staticmethod
    def _map_error(status: int, body: dict[str, Any] | None) -> GitHubAccessError:
        if 300 <= status < 400 or status >= 500 or status == 429:
            return access_error("unavailable")
        code = body.get("error") if body else None
        desc = clean_message(body.get("error_description")) if body else None
        if status == 401 or code == "invalid_client":
            return access_error("refused")
        if code == "invalid_grant":
            return access_error("no_delegation", desc)
        if code == "invalid_target":
            return access_error("not_connected", desc)
        if code == "invalid_scope":
            return access_error("scope", desc)
        if code == "temporarily_unavailable":
            return access_error("unavailable")
        return access_error("refused", desc)


# ---- one shared instance per settings (so the discovery document is fetched once) -------------------------

_shared: dict[tuple, Zer0Exchange] = {}
_shared_lock = threading.Lock()


def shared_exchange(settings: Settings) -> Zer0Exchange:
    """One ``Zer0Exchange`` per (issuer, client id, client secret): its discovery cache is reused across
    borrows instead of being rebuilt on every call."""
    secret = settings.zer0_client_secret.get_secret_value() if settings.zer0_client_secret else ""
    key = (settings.zer0_issuer, settings.zer0_client_id, secret)
    with _shared_lock:
        ex = _shared.get(key)
        if ex is None:
            ex = _shared[key] = Zer0Exchange(settings)
        return ex


def reset_shared_exchanges() -> None:
    """Tests: forget the shared instances (and their discovery caches)."""
    with _shared_lock:
        _shared.clear()
