"""Internal-caller auth for ``/internal/demos/*`` (role ``demos``) and ``/internal/tick`` (role
``scheduler``) — Phase 5; spec/api.md → "Phase 5 — internal callers", spec/architecture.md →
Interfaces.

**5B: the local-token branch.** With ``CODE0_ENV=local`` the per-process local token — 32 random bytes
generated lazily on first use (only when ``CODE0_ENV=local``), compared in constant time — is accepted
for either role. It exists only in memory: the in-process demos app
(``demos.source.LocalProcessTokenProvider``) is its only holder. In production it never exists: it is
not generated, ``local_token()`` refuses, and it is never accepted.

**→ 5D** (Google ID tokens: RS256 against ``CODE0_GOOGLE_CERTS_URL``, ``iss`` ∈ ``CODE0_GOOGLE_ISSUERS``,
``aud`` exactly ``CODE0_INTERNAL_URL``, ``email`` = the role's SA, ``email_verified``). Until then every
other caller is refused: 401 ``unauthenticated`` "Not allowed." — never saying why.
"""

from __future__ import annotations

import hmac
import secrets
import threading
from dataclasses import dataclass
from typing import Literal

from code0.config import Settings, get_settings
from code0.errors import AppError
from code0.logging import get_logger

log = get_logger("code0.auth")

InternalRole = Literal["demos", "scheduler"]
NOT_ALLOWED = "Not allowed."
LOCAL_EMAIL = "local-process"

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
    # 5D: Google ID tokens of the role's service account.
    raise _refuse(role, "invalid")
