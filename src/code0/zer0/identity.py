"""``X-Zer0-Identity`` verification — exactly zer0 ``spec/identity.md`` §A (spec/architecture.md →
"Zer0 MCP surface").

Rules, in order (every refusal is an ``IdentityRefused`` carrying the plain sentence the tool result
shows and a short ``decision`` for the ``event=auth`` log line):

1. No ``CODE0_ZER0_ISSUER`` → nothing can be verified: refused ("code0's Zer0 link isn't configured").
   code0 behaves as ``REQUIRE_IDENTITY=true`` always — every code0 tool acts for a person.
2. Header missing/blank → refused ("code0 needs to know who is asking — ask through Zer0").
3. RS256 signature with the key named by ``kid`` from Zer0's JWKS (discovery of the issuer, cached
   ≤ 1 h in the shared ``auth.oidc.OidcClient``). An unknown ``kid`` refetches the JWKS exactly once,
   and such refetches are rate-limited (``KID_REFETCH_MIN_INTERVAL_S``) so a stream of tokens with
   made-up ``kid``s cannot hammer Zer0.
4. ``iss`` = the issuer, ``aud`` = code0's own name (``CODE0_ZER0_CLIENT_ID``, ``code0``), ``exp``,
   ``iat``, ``sub`` and ``jti`` required, 60 s leeway, ``exp - iat ≤ 300``, ``typ == "zer0-identity"``.
5. ``tenant`` is a valid Zer0 tenant slug (``tenancy.valid_slug``; any tenant is accepted — missing or invalid
   → ``INVALID``, decision ``invalid:bad_tenant``).
6. role = ``roles[0]`` in ``viewer < editor < admin``; unknown/missing → no access.

Extra claims read: ``linked`` (only ``true`` counts; a ``slack:`` subject is never linked),
``slack_user_id``, ``email`` (absent for unlinked people). The token itself is never logged or kept.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any

import jwt
from jwt.algorithms import RSAAlgorithm

from code0.auth.oidc import OidcClient, OidcError
from code0.config import Settings
from code0.db.models import Role
from code0.tenancy import valid_slug

TYP = "zer0-identity"
LEEWAY_S = 60
MAX_LIFETIME_S = 300
MAX_HEADER_LEN = 8192              # a Zer0 identity token is ~1 KB; anything huge is not one
KID_REFETCH_MIN_INTERVAL_S = 10.0  # at most one unknown-kid JWKS refetch per issuer per 10 s
REPLAY_TTL_S = 600                 # jtis of accepted start_build calls are remembered 10 min
REPLAY_MAX = 100_000

NO_ISSUER = "code0's Zer0 link isn't configured."
MISSING = "code0 needs to know who is asking — ask through Zer0."
INVALID = "Your Zer0 identity couldn't be verified. Try again."
NO_ROLE = "You don't have access to code0. Ask a Zer0 admin."
REPLAYED = "That request was already used once. Ask Zer0 again."


class IdentityRefused(Exception):
    """A refused identity. ``reason`` = the plain sentence for the tool result; ``decision`` = the
    short code logged with ``event=auth``; ``sub`` when it was known (a verified token)."""

    def __init__(self, reason: str, decision: str, sub: str | None = None,
                 tenant: str | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.decision = decision
        self.sub = sub
        self.tenant = tenant


@dataclass(frozen=True)
class Zer0Identity:
    sub: str
    tenant: str
    email: str | None
    name: str
    role: Role | None
    linked: bool
    slack_user_id: str | None
    jti: str
    exp: int = 0


def first_role(roles: Any) -> Role | None:
    """``roles[0]`` as a code0 role (Zer0 sends a one-element list); anything else → None."""
    if not isinstance(roles, list) or not roles:
        return None
    first = roles[0]
    if isinstance(first, str) and first in Role.__members__:
        return Role(first)
    return None


# ---- JWKS with a rate-limited unknown-kid refetch ---------------------------------------------------

_refetch_lock = threading.Lock()
_last_refetch: dict[int, float] = {}


def _may_refetch(oidc: OidcClient) -> bool:
    now = time.monotonic()
    with _refetch_lock:
        last = _last_refetch.get(id(oidc))
        if last is not None and now - last < KID_REFETCH_MIN_INTERVAL_S:
            return False
        _last_refetch[id(oidc)] = now
        return True


def reset_refetch_limit() -> None:
    """Tests: forget when the last unknown-kid refetch happened."""
    with _refetch_lock:
        _last_refetch.clear()


async def signing_key(oidc: OidcClient, kid: str | None):
    """The RSA public key for ``kid``, from the OidcClient's JWKS cache (≤ 1 h). An unknown ``kid``
    triggers exactly one refetch — unless the cache was fetched just now for this call, or another
    unknown-kid refetch happened within ``KID_REFETCH_MIN_INTERVAL_S``. Raises ``OidcError``."""
    # The OidcClient owns the cache (``_jwks``) and the fetch; code0's web sign-in shares them.
    fetched_now = False
    if oidc._jwks.fresh():  # noqa: SLF001 — the shared cache of auth.oidc (same issuer)
        keys = oidc._jwks.value  # noqa: SLF001
    else:
        keys = await oidc._fetch_jwks()  # noqa: SLF001
        fetched_now = True
    if not isinstance(kid, str) or not kid:
        raise OidcError(INVALID, "no_kid")
    if kid not in keys and not fetched_now:
        if not _may_refetch(oidc):
            raise OidcError(INVALID, "unknown_kid_rate_limited")
        keys = await oidc._fetch_jwks()  # noqa: SLF001 — the one refetch
    if kid not in keys:
        raise OidcError(INVALID, "unknown_kid")
    try:
        return RSAAlgorithm.from_jwk(keys[kid])
    except Exception:  # noqa: BLE001 — a malformed JWK
        raise OidcError(INVALID, "bad_jwk") from None


# ---- verification -------------------------------------------------------------------------------------


async def verify_identity(header: str | None, settings: Settings, oidc: OidcClient | None
                          ) -> Zer0Identity:
    """Verify one ``X-Zer0-Identity`` header (zer0 identity.md §A). Raises ``IdentityRefused``."""
    if not settings.zer0_issuer or oidc is None:
        raise IdentityRefused(NO_ISSUER, "no_issuer")
    token = (header or "").strip()
    if not token:
        raise IdentityRefused(MISSING, "missing")
    if len(token) > MAX_HEADER_LEN:
        raise IdentityRefused(INVALID, "invalid:too_long")
    try:
        unverified = jwt.get_unverified_header(token)
    except jwt.PyJWTError:
        raise IdentityRefused(INVALID, "invalid:malformed") from None
    if unverified.get("alg") != "RS256":
        raise IdentityRefused(INVALID, "invalid:alg")
    try:
        key = await signing_key(oidc, unverified.get("kid"))
    except OidcError as exc:
        raise IdentityRefused(INVALID, f"invalid:{exc.decision}") from None
    except Exception as exc:  # noqa: BLE001 — a malformed discovery/JWKS document must refuse, not 500
        raise IdentityRefused(INVALID, f"invalid:keys_failed:{type(exc).__name__}") from None
    issuer = settings.zer0_issuer.rstrip("/")
    try:
        claims = jwt.decode(
            token, key, algorithms=["RS256"], audience=settings.zer0_client_id, issuer=issuer,
            leeway=LEEWAY_S,
            # strict_aud: ``aud`` must EQUAL our name as a string (zer0 identity.md:55) — a list such
            # as ["code0", "sales0"] (or even ["code0"]) is refused. PyJWT ≥ 2.10.
            options={"require": ["iss", "aud", "sub", "exp", "iat", "jti"], "strict_aud": True},
        )
    except jwt.ExpiredSignatureError:
        raise IdentityRefused(INVALID, "invalid:expired") from None
    except jwt.InvalidAudienceError:
        raise IdentityRefused(INVALID, "invalid:wrong_aud") from None
    except jwt.InvalidIssuerError:
        raise IdentityRefused(INVALID, "invalid:wrong_iss") from None
    except jwt.InvalidSignatureError:
        raise IdentityRefused(INVALID, "invalid:bad_signature") from None
    except jwt.ImmatureSignatureError:
        raise IdentityRefused(INVALID, "invalid:not_yet_valid") from None
    except jwt.MissingRequiredClaimError as exc:
        raise IdentityRefused(INVALID, f"invalid:missing_{exc.claim}") from None
    except jwt.PyJWTError as exc:
        raise IdentityRefused(INVALID, f"invalid:{type(exc).__name__}") from None
    aud = claims.get("aud")
    if not isinstance(aud, str) or aud != settings.zer0_client_id:  # belt and braces to strict_aud
        raise IdentityRefused(INVALID, "invalid:wrong_aud")
    sub = claims.get("sub")
    if not isinstance(sub, str) or not sub:
        raise IdentityRefused(INVALID, "invalid:bad_sub")
    iat, exp, jti = claims.get("iat"), claims.get("exp"), claims.get("jti")
    if not isinstance(iat, (int, float)) or not isinstance(exp, (int, float)) \
            or isinstance(iat, bool) or isinstance(exp, bool):
        raise IdentityRefused(INVALID, "invalid:bad_times", sub=sub)
    if exp - iat > MAX_LIFETIME_S:
        raise IdentityRefused(INVALID, "invalid:lifetime", sub=sub)
    if not isinstance(jti, str) or not jti or len(jti) > 200:
        raise IdentityRefused(INVALID, "invalid:bad_jti", sub=sub)
    if claims.get("typ") != TYP:
        raise IdentityRefused(INVALID, "invalid:wrong_typ", sub=sub)
    tenant = claims.get("tenant")
    if not valid_slug(tenant):
        raise IdentityRefused(INVALID, "invalid:bad_tenant", sub=sub,
                              tenant=tenant if isinstance(tenant, str) and len(tenant) <= 64 else None)
    role = first_role(claims.get("roles"))
    if role is None:
        raise IdentityRefused(NO_ROLE, "no_role", sub=sub, tenant=tenant)
    linked = claims.get("linked") is True and not sub.startswith("slack:")
    email = claims.get("email") if linked and isinstance(claims.get("email"), str) else None
    name = claims.get("name") if isinstance(claims.get("name"), str) else ""
    slack = claims.get("slack_user_id")
    return Zer0Identity(sub=sub, tenant=tenant, email=email or None,
                        name=(name or email or "").strip() or "Zer0 user", role=role, linked=linked,
                        slack_user_id=slack if isinstance(slack, str) and slack else None, jti=jti,
                        exp=int(exp))


# ---- jti replay cache (start_build) ---------------------------------------------------------------------


class ReplayCache:
    """In-memory set of accepted ``jti``s with expiry (``REPLAY_TTL_S``). One per process: code0 runs
    as a single Cloud Run instance; a second instance would only widen the window, never let a token
    outlive its ``exp`` (≤ 300 s + leeway, shorter than the TTL)."""

    def __init__(self, ttl_s: float = REPLAY_TTL_S, max_entries: int = REPLAY_MAX,
                 clock=time.monotonic) -> None:
        self.ttl_s = ttl_s
        self.max_entries = max_entries
        self._clock = clock
        self._seen: dict[str, float] = {}
        self._lock = threading.Lock()

    def _purge(self, now: float) -> None:
        for key in [k for k, until in self._seen.items() if until <= now]:
            del self._seen[key]

    def accept(self, jti: str) -> bool:
        """True (and remembered) the first time; False for a replay within the TTL."""
        now = self._clock()
        with self._lock:
            until = self._seen.get(jti)
            if until is not None and until > now:
                return False
            if len(self._seen) >= self.max_entries:
                self._purge(now)
                if len(self._seen) >= self.max_entries:   # still full: drop the oldest
                    oldest = min(self._seen, key=self._seen.__getitem__)
                    del self._seen[oldest]
            self._seen[jti] = now + self.ttl_s
            return True

    def clear(self) -> None:
        with self._lock:
            self._seen.clear()

    def __len__(self) -> int:
        with self._lock:
            self._purge(self._clock())
            return len(self._seen)


replay_cache = ReplayCache()


__all__ = ["Zer0Identity", "IdentityRefused", "verify_identity", "signing_key", "first_role",
           "ReplayCache", "replay_cache", "reset_refetch_limit", "NO_ISSUER", "MISSING", "INVALID",
           "NO_ROLE", "REPLAYED", "MAX_LIFETIME_S", "LEEWAY_S"]
