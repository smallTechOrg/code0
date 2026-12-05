"""Internal-caller auth for ``/internal/demos/*`` (role ``demos``) and ``/internal/tick`` (role
``scheduler``) — Phase 5; spec/api.md → "Phase 5 — internal callers", spec/architecture.md →
Interfaces.

**5A stub → 5B** (the local-token branch) **→ 5D** (Google ID tokens: RS256 against
``CODE0_GOOGLE_CERTS_URL``, ``iss`` ∈ ``CODE0_GOOGLE_ISSUERS``, ``aud`` exactly ``CODE0_INTERNAL_URL``,
``email`` = the role's SA, ``email_verified``). Until then every caller is refused: 401
``unauthenticated`` "Not allowed." — the same answer the real check gives, never saying why.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from code0.config import Settings
from code0.errors import AppError

InternalRole = Literal["demos", "scheduler"]
NOT_ALLOWED = "Not allowed."


@dataclass(frozen=True)
class InternalCaller:
    role: InternalRole
    email: str


def verify_internal_caller(authorization: str | None, role: InternalRole,
                           settings: Settings) -> InternalCaller:
    """Raises ``AppError`` 401 for anything not a valid caller of ``role`` (5A stub: always)."""
    raise AppError("unauthenticated", NOT_ALLOWED)
