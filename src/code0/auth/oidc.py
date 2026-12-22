"""Zer0 OIDC client — authorization code + PKCE (zer0/spec/identity.md section B, spec/capabilities/sign-in.md).

- Discovery and JWKS are cached for at most 1 h; an unknown ``kid`` triggers exactly one JWKS refetch.
- The login state (``state``, ``nonce``, PKCE ``code_verifier``, ``next``) lives in the signed, HttpOnly,
  10-minute ``code0_login`` cookie (itsdangerous, keyed by ``CODE0_SESSION_SECRET``).
- ID token checks: RS256 signature, ``iss``, ``aud == client_id``, ``exp``/``iat`` (60 s skew),
  no ``typ`` (Zer0 ID tokens carry none; a ``typ`` — e.g. the section-A ``"zer0-identity"`` header token — is refused so one kind can never be used as the other), ``nonce``, a ``tenant`` claim that is a valid Zer0 tenant slug (any tenant may sign in; the claim — never a setting — names the tenant), a known ``code0`` role.
- Every refusal is an ``OidcError`` carrying a plain-English reason for the user. Tokens are never logged.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote, urlencode

import httpx
import jwt
from itsdangerous import BadSignature, URLSafeTimedSerializer
from jwt.algorithms import RSAAlgorithm

from code0.config import Settings
from code0.db.models import ROLE_ORDER, Role
from code0.tenancy import valid_slug

LOGIN_COOKIE = "code0_login"
LOGIN_MAX_AGE = 600  # seconds
CACHE_TTL = 3600.0  # discovery + JWKS
CLOCK_SKEW = 60  # seconds
HTTP_TIMEOUT = 10.0
CALLBACK_PATH = "/auth/zer0/callback"

NO_ACCESS = "You don't have access to code0 in {tenant}. Ask a Zer0 admin."
EXPIRED = "Sign-in expired, try again."
UNAVAILABLE = "Zer0 sign-in is unavailable right now."


class OidcError(Exception):
    """A refused sign-in. ``reason`` is shown to the user; ``decision`` is logged."""

    def __init__(self, reason: str, decision: str, tenant: str | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.decision = decision
        self.tenant = tenant  # the verified claim's tenant when known (for the auth log line)


# ---- small helpers --------------------------------------------------------------------------


def safe_next(value: str | None) -> str:
    """Path-only redirect target (open-redirect protection): anything else becomes ``/``."""
    if not value or not isinstance(value, str):
        return "/"
    if not value.startswith("/") or value.startswith("//") or value.startswith("/\\"):
        return "/"
    if any(ord(c) < 0x20 or c in "\\\x7f" for c in value):
        return "/"
    return value


def code_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def map_role(roles: Any) -> Role | None:
    """Highest known role in the ``roles`` claim; unknown values are ignored (least privilege)."""
    if not isinstance(roles, list):
        return None
    known = [Role(r) for r in roles if isinstance(r, str) and r in Role.__members__]
    return max(known, key=lambda r: ROLE_ORDER[r]) if known else None


def redirect_uri(settings: Settings) -> str:
    return settings.public_url.rstrip("/") + CALLBACK_PATH


def is_configured(settings: Settings) -> bool:
    return bool(settings.zer0_issuer and settings.zer0_client_secret is not None)


# ---- login state cookie ---------------------------------------------------------------------


@dataclass(frozen=True)
class LoginState:
    state: str
    nonce: str
    verifier: str
    next: str = "/"

    @classmethod
    def new(cls, next_path: str | None) -> "LoginState":
        return cls(state=secrets.token_urlsafe(32), nonce=secrets.token_urlsafe(32),
                   verifier=secrets.token_urlsafe(64), next=safe_next(next_path))


def _serializer(settings: Settings) -> URLSafeTimedSerializer:
    secret = settings.session_secret.get_secret_value() if settings.session_secret else ""
    return URLSafeTimedSerializer(secret, salt="code0-login")


def dump_login_state(settings: Settings, ls: LoginState) -> str:
    return _serializer(settings).dumps(
        {"s": ls.state, "n": ls.nonce, "v": ls.verifier, "x": ls.next})


def load_login_state(settings: Settings, cookie: str | None) -> LoginState:
    if not cookie:
        raise OidcError(EXPIRED, "no_login_state")
    try:
        data = _serializer(settings).loads(cookie, max_age=LOGIN_MAX_AGE)
        return LoginState(state=data["s"], nonce=data["n"], verifier=data["v"], next=safe_next(data["x"]))
    except (BadSignature, KeyError, TypeError):
        raise OidcError(EXPIRED, "bad_login_state") from None


def check_state(ls: LoginState, returned: str | None) -> None:
    if not returned or not hmac.compare_digest(returned.encode(), ls.state.encode()):
        raise OidcError(EXPIRED, "state_mismatch")


# ---- verified identity ----------------------------------------------------------------------


@dataclass(frozen=True)
class Identity:
    sub: str
    tenant: str
    email: str
    name: str
    picture: str | None
    role: Role


# ---- the client -----------------------------------------------------------------------------


@dataclass
class _Cached:
    value: Any = None
    at: float = 0.0

    def fresh(self) -> bool:
        return self.value is not None and time.monotonic() - self.at < CACHE_TTL


@dataclass
class OidcClient:
    """One per (issuer); holds the discovery + JWKS caches."""

    settings: Settings
    transport: httpx.AsyncBaseTransport | None = None
    _discovery: _Cached = field(default_factory=_Cached)
    _jwks: _Cached = field(default_factory=_Cached)

    @property
    def issuer(self) -> str:
        assert self.settings.zer0_issuer
        return self.settings.zer0_issuer.rstrip("/")

    def _http(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(timeout=HTTP_TIMEOUT, transport=self.transport)

    async def discovery(self) -> dict[str, Any]:
        if self._discovery.fresh():
            return self._discovery.value
        try:
            async with self._http() as http:
                resp = await http.get(f"{self.issuer}/.well-known/openid-configuration")
            resp.raise_for_status()
            doc = resp.json()
            for key in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
                if not isinstance(doc.get(key), str):
                    raise ValueError(f"discovery lacks {key}")
            iss = doc.get("issuer")  # required (OIDC Discovery §3); never defaulted to ours
            if not isinstance(iss, str) or iss.rstrip("/") != self.issuer:
                raise ValueError("discovery issuer missing or mismatched")
        except (httpx.HTTPError, ValueError, AttributeError, TypeError) as exc:
            # AttributeError/TypeError: a malformed document (a list, null, a string…) — the same
            # plain "sign-in unavailable" as a missing field, never a 500.
            raise OidcError(UNAVAILABLE, f"discovery_failed:{type(exc).__name__}") from None
        self._discovery = _Cached(doc, time.monotonic())
        return doc

    async def _fetch_jwks(self) -> dict[str, Any]:
        doc = await self.discovery()
        try:
            async with self._http() as http:
                resp = await http.get(doc["jwks_uri"])
            resp.raise_for_status()
            keys = {k["kid"]: k for k in resp.json().get("keys", []) if isinstance(k, dict) and "kid" in k}
        except (httpx.HTTPError, ValueError, AttributeError) as exc:
            raise OidcError(UNAVAILABLE, f"jwks_failed:{type(exc).__name__}") from None
        self._jwks = _Cached(keys, time.monotonic())
        return keys

    async def signing_key(self, kid: str | None):
        keys = self._jwks.value if self._jwks.fresh() else await self._fetch_jwks()
        if kid not in keys:
            keys = await self._fetch_jwks()  # exactly one refetch on an unknown kid
        if kid not in keys:
            raise OidcError("This sign-in could not be verified. Try again.", "unknown_kid")
        try:
            return RSAAlgorithm.from_jwk(keys[kid])
        except Exception:  # noqa: BLE001 — any malformed JWK (InvalidKeyError, KeyError, ValueError…)
            raise OidcError("This sign-in could not be verified. Try again.", "bad_jwk") from None

    async def authorize_url(self, ls: LoginState) -> str:
        doc = await self.discovery()
        params = {
            "response_type": "code", "client_id": self.settings.zer0_client_id,
            "redirect_uri": redirect_uri(self.settings), "scope": "openid email profile",
            "state": ls.state, "nonce": ls.nonce, "code_challenge": code_challenge(ls.verifier),
            "code_challenge_method": "S256",
        }
        sep = "&" if "?" in doc["authorization_endpoint"] else "?"
        return doc["authorization_endpoint"] + sep + urlencode(params)

    async def exchange_code(self, code: str, verifier: str) -> str:
        """POST the code (client_secret_basic) → the raw ID token."""
        doc = await self.discovery()
        secret = self.settings.zer0_client_secret.get_secret_value() if self.settings.zer0_client_secret else ""
        basic = base64.b64encode(
            f"{quote(self.settings.zer0_client_id, safe='')}:{quote(secret, safe='')}".encode()
        ).decode()
        form = {"grant_type": "authorization_code", "code": code,
                "redirect_uri": redirect_uri(self.settings), "code_verifier": verifier}
        try:
            async with self._http() as http:
                resp = await http.post(doc["token_endpoint"], data=form,
                                       headers={"Authorization": f"Basic {basic}",
                                                "Accept": "application/json"})
        except httpx.HTTPError as exc:
            raise OidcError(UNAVAILABLE, f"token_unreachable:{type(exc).__name__}") from None
        if resp.status_code != 200:
            raise OidcError(EXPIRED, f"code_exchange_{resp.status_code}")
        try:
            token = resp.json()["id_token"]
            if not isinstance(token, str):
                raise TypeError
        except (ValueError, KeyError, TypeError):
            raise OidcError(EXPIRED, "token_response_invalid") from None
        return token

    async def verify_id_token(self, token: str, nonce: str) -> Identity:
        try:
            kid = jwt.get_unverified_header(token).get("kid")
        except jwt.PyJWTError:
            raise OidcError("This sign-in could not be verified. Try again.", "malformed_token") from None
        key = await self.signing_key(kid)
        try:
            claims = jwt.decode(
                token, key, algorithms=["RS256"], audience=self.settings.zer0_client_id,
                issuer=self.issuer, leeway=CLOCK_SKEW,
                options={"require": ["iss", "aud", "sub", "exp", "iat"], "strict_aud": True},
            )
        except jwt.ExpiredSignatureError:
            raise OidcError(EXPIRED, "expired") from None
        except jwt.InvalidAudienceError:
            raise OidcError("This sign-in was not issued for code0.", "wrong_aud") from None
        except jwt.InvalidIssuerError:
            raise OidcError("This sign-in came from an unexpected issuer.", "wrong_iss") from None
        except jwt.InvalidSignatureError:
            raise OidcError("This sign-in could not be verified. Try again.", "bad_signature") from None
        except jwt.ImmatureSignatureError:
            raise OidcError("This sign-in is not valid yet. Check your clock and try again.",
                            "not_yet_valid") from None
        except jwt.PyJWTError as exc:
            raise OidcError("This sign-in could not be verified. Try again.",
                            f"invalid_token:{type(exc).__name__}") from None
        # zer0 IdentityTokens.java: an ID token is minted with typ=null ("an ID token is not an identity
        # token", contract section B); only the X-Zer0-Identity header token carries typ="zer0-identity".
        if claims.get("typ") is not None:
            raise OidcError("This sign-in could not be verified. Try again.", "wrong_typ")
        # L1: ``azp``, when the issuer sends one, must be this client (same strictness as the MCP identity)
        if "azp" in claims and claims["azp"] != self.settings.zer0_client_id:
            raise OidcError("This sign-in was not issued for code0.", "wrong_azp")
        sent = claims.get("nonce")
        if not isinstance(sent, str) or not hmac.compare_digest(sent.encode(), nonce.encode()):
            raise OidcError(EXPIRED, "nonce_mismatch")
        tenant = claims.get("tenant")
        if not valid_slug(tenant):
            raise OidcError("This sign-in could not be verified. Try again.", "bad_tenant")
        role = map_role(claims.get("roles"))
        if role is None:
            raise OidcError(NO_ACCESS.format(tenant=tenant), "no_role", tenant=tenant)
        sub = claims["sub"]
        if not isinstance(sub, str) or not sub:
            raise OidcError("This sign-in could not be verified. Try again.", "bad_sub")
        email = claims.get("email") if isinstance(claims.get("email"), str) else ""
        name = claims.get("name") if isinstance(claims.get("name"), str) else ""
        picture = claims.get("picture") if isinstance(claims.get("picture"), str) else None
        return Identity(sub=sub, tenant=tenant, email=email, name=name or email, picture=picture,
                        role=role)
