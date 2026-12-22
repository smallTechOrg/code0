"""Internal-caller auth for ``/internal/demos/*`` (role ``demos``) and ``/internal/tick`` (role
``scheduler``) — Phase 5; spec/api.md → "Phase 5 — internal callers", spec/architecture.md →
Interfaces.

**5B: the local-token branch.** With ``CODE0_ENV=local`` the per-process local token — 32 random bytes
generated lazily on first use (only when ``CODE0_ENV=local``), compared in constant time — is accepted
for either role. It exists only in memory: the in-process demos app
(``demos.source.LocalProcessTokenProvider``) is its only holder. In production it never exists: it is
not generated, ``local_token()`` refuses, and it is never accepted.

**5D: Google ID tokens** (the demos service's and Cloud Scheduler's identities). ``Authorization: Bearer
<Google ID token>`` is verified: RS256 against the JWKS at ``CODE0_GOOGLE_CERTS_URL``; ``iss`` ∈
``CODE0_GOOGLE_ISSUERS``; ``aud`` exactly ``CODE0_INTERNAL_URL`` (a list is refused); ``exp``/``iat`` with
60 s leeway; ``email_verified`` true; ``email`` = the role's SA (``CODE0_DEMOS_SA_EMAIL`` for ``demos``,
``CODE0_SCHEDULER_SA_EMAIL`` for ``scheduler``; unset → every Google token refused, no key fetch).
Verified keys are cached ≤ 1 h; an unknown ``kid`` triggers one refetch, at most once per 10 s per
process. **5E:** when the TTL has passed and the refetch fails, the last good keys keep being served —
stale for up to ``KEYS_MAX_STALE_S`` (24 h) past their TTL — and ``google_certs_stale`` is logged; a
failed refetch does not reset the unknown-``kid`` throttle. Anything else → 401 ``unauthenticated`` "Not allowed." — never saying why. Logged
``internal_auth`` (role, decision, reason, email when verified) — never the token.

``verify_internal_caller`` is sync (spec/architecture.md → Interfaces): the key fetch is a blocking
httpx call with a 5 s timeout, made at most once per hour (plus a rare unknown-``kid`` refetch). Async
routes call it through ``run_in_threadpool`` (5E), never on the event loop.
"""

from __future__ import annotations

import hmac
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Any, Literal

import httpx
import jwt
from jwt.algorithms import RSAAlgorithm

from code0.config import Settings, get_settings
from code0.errors import AppError
from code0.logging import get_logger

log = get_logger("code0.auth")

InternalRole = Literal["demos", "scheduler"]
NOT_ALLOWED = "Not allowed."
LOCAL_EMAIL = "local-process"

KEYS_TTL_S = 3600.0            # verified keys cached ≤ 1 h
KEYS_MAX_STALE_S = 86400.0     # 5E: …and served stale ≤ 24 h past that while every refetch fails
UNKNOWN_KID_REFETCH_S = 10.0   # ≤ 1 refetch per 10 s for an unknown kid
CERTS_TIMEOUT_S = 5.0
LEEWAY_S = 60
_clock = time.monotonic        # tests replace it

# The per-process local token (never logged, never written anywhere); None until first use with
# CODE0_ENV=local — never generated in production.
_local_token: str | None = None
_local_token_lock = threading.Lock()


@dataclass(frozen=True)
class InternalCaller:
    role: InternalRole
    email: str


def local_token(settings: Settings | None = None) -> str:
    """The per-process local token (for the in-process demos app only), generated on first use.

    Raises ``RuntimeError`` unless ``CODE0_ENV=local`` — in production the token does not exist."""
    global _local_token
    settings = settings if settings is not None else get_settings()
    if settings.env != "local":
        raise RuntimeError("the local token exists only with CODE0_ENV=local")
    if _local_token is None:
        with _local_token_lock:
            if _local_token is None:
                _local_token = secrets.token_urlsafe(32)
    return _local_token


def _bearer(authorization: str | None) -> str | None:
    if not authorization:
        return None
    scheme, _, value = authorization.partition(" ")
    if scheme.lower() != "bearer" or not value.strip():
        return None
    return value.strip()


class _KeysUnavailable(Exception):
    """The certs could not be fetched recently: refuse without blocking on another fetch."""


class _KeyCache:
    """Google's JWKS per certs URL (thread-safe): ``{kid: public key}``, fetched ≤ once per hour, plus
    one refetch per unknown ``kid`` at most every ``UNKNOWN_KID_REFETCH_S`` (whether that refetch
    succeeded or failed). After a failed fetch no new fetch is tried for ``UNKNOWN_KID_REFETCH_S`` (the
    call is sync, so an outage must not block every internal call for the full timeout).

    5E — stale while the refetch fails: past the TTL, a failed refetch keeps serving the last good keys
    of the same URL for up to ``KEYS_MAX_STALE_S`` after the TTL ran out (logged ``google_certs_stale``);
    only with no good keys, or keys older than TTL + 24 h, does the failure surface (→ 401)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._url: str | None = None
        self._keys: dict[str, Any] = {}
        self._fetched_at: float | None = None
        self._unknown_refetch_at: float | None = None
        self._failed_at: float | None = None

    def reset(self) -> None:
        with self._lock:
            self._url, self._keys, self._fetched_at, self._unknown_refetch_at = None, {}, None, None
            self._failed_at = None

    def _fetch(self, url: str) -> None:
        if self._failed_at is not None and _clock() - self._failed_at < UNKNOWN_KID_REFETCH_S:
            raise _KeysUnavailable("certs fetch failed moments ago")
        try:
            self._fetch_now(url)
        except Exception:
            self._failed_at = _clock()
            raise
        self._failed_at = None

    def _fetch_now(self, url: str) -> None:
        with httpx.Client(timeout=CERTS_TIMEOUT_S, follow_redirects=False) as client:
            r = client.get(url)
        r.raise_for_status()
        keys: dict[str, Any] = {}
        for jwk in r.json().get("keys", []):
            if not isinstance(jwk, dict) or not isinstance(jwk.get("kid"), str):
                continue
            if jwk.get("kty") != "RSA" or jwk.get("alg", "RS256") != "RS256":
                continue
            keys[jwk["kid"]] = RSAAlgorithm.from_jwk(jwk)
        self._url, self._keys, self._fetched_at = url, keys, _clock()

    def _stale_usable(self, url: str, now: float) -> bool:
        return (self._url == url and self._fetched_at is not None and bool(self._keys)
                and now - self._fetched_at < KEYS_TTL_S + KEYS_MAX_STALE_S)

    def key(self, url: str, kid: str) -> Any | None:
        """The public key for ``kid`` (None = unknown). Raises on a failed fetch with no usable keys."""
        with self._lock:
            now = _clock()
            if self._url != url or self._fetched_at is None or now - self._fetched_at >= KEYS_TTL_S:
                try:
                    self._fetch(url)
                except Exception as exc:
                    if not self._stale_usable(url, now):
                        raise
                    log.warning("google_certs_stale", extra={
                        "age_s": int(now - self._fetched_at), "error": type(exc).__name__})
            elif kid not in self._keys and (self._unknown_refetch_at is None
                                            or now - self._unknown_refetch_at >= UNKNOWN_KID_REFETCH_S):
                self._unknown_refetch_at = now   # set before the fetch: a failure keeps the throttle
                try:
                    self._fetch(url)
                except Exception as exc:  # the cached keys are still fresh: the kid stays unknown
                    log.warning("google_certs_refetch_failed", extra={"error": type(exc).__name__})
            return self._keys.get(kid)


_keys = _KeyCache()


def reset_key_cache() -> None:
    """Forget the cached Google keys (tests)."""
    _keys.reset()


def _refuse(role: InternalRole, reason: str) -> AppError:
    log.info("internal_auth", extra={"role": role, "decision": "refused", "reason": reason})
    return AppError("unauthenticated", NOT_ALLOWED)


def verify_internal_caller(authorization: str | None, role: InternalRole,
                           settings: Settings) -> InternalCaller:
    """Raises ``AppError`` 401 for anything not a valid caller of ``role``."""
    token = _bearer(authorization)
    if token is None:
        raise _refuse(role, "no_token")
    if settings.env == "local" and hmac.compare_digest(token.encode(), local_token(settings).encode()):
        log.info("internal_auth", extra={"role": role, "decision": "ok", "email": LOCAL_EMAIL})
        return InternalCaller(role=role, email=LOCAL_EMAIL)
    return _verify_google(token, role, settings)


def _role_email(role: InternalRole, settings: Settings) -> str | None:
    email = settings.demos_sa_email if role == "demos" else settings.scheduler_sa_email
    email = (email or "").strip().lower()
    return email or None


def _verify_google(token: str, role: InternalRole, settings: Settings) -> InternalCaller:
    """A Google ID token of the role's service account, or 401."""
    expected_email = _role_email(role, settings)
    if expected_email is None:
        raise _refuse(role, "no_role_email")
    try:
        header = jwt.get_unverified_header(token)
    except jwt.PyJWTError:
        raise _refuse(role, "malformed") from None
    kid = header.get("kid")
    if header.get("alg") != "RS256" or not isinstance(kid, str) or not kid:
        raise _refuse(role, "bad_header")
    try:
        key = _keys.key(settings.google_certs_url, kid)
    except (_KeysUnavailable, httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError) as exc:
        log.warning("internal_auth_keys_unavailable", extra={"role": role, "error": type(exc).__name__})
        raise _refuse(role, "keys_unavailable") from None
    if key is None:
        raise _refuse(role, "unknown_kid")
    try:
        claims = jwt.decode(token, key, algorithms=["RS256"], leeway=LEEWAY_S,
                            options={"verify_aud": False, "verify_iss": False,
                                     "require": ["exp", "iat", "iss", "aud"]})
    except jwt.ExpiredSignatureError:
        raise _refuse(role, "expired") from None
    except jwt.ImmatureSignatureError:
        raise _refuse(role, "not_yet_valid") from None
    except jwt.InvalidSignatureError:
        raise _refuse(role, "bad_signature") from None
    except jwt.PyJWTError:
        raise _refuse(role, "invalid") from None
    if claims.get("iss") not in settings.google_issuer_list:
        raise _refuse(role, "wrong_iss")
    aud = claims.get("aud")
    if not isinstance(aud, str) or aud != settings.effective_internal_url:
        raise _refuse(role, "wrong_aud")
    if claims.get("email_verified") is not True:
        raise _refuse(role, "email_unverified")
    email = claims.get("email")
    if not isinstance(email, str) or email.strip().lower() != expected_email:
        raise _refuse(role, "wrong_email")
    log.info("internal_auth", extra={"role": role, "decision": "ok", "email": email})
    return InternalCaller(role=role, email=email)
