"""Per-person Zer0 delegations, encrypted at rest (spec/data.md → zer0_delegations). Stubs (R3-C)."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover
    from sqlalchemy.orm import Session

    from code0.config import Settings
    from code0.db.models import User
    from code0.github.exchange import Delegation


def save(session: Session, user: User, d: Delegation) -> None:
    raise NotImplementedError("R3-C")


def load(session: Session, user: User) -> Delegation | None:
    """None: missing / expired / undecryptable / tenant mismatch."""
    raise NotImplementedError("R3-C")


def subject_for(session: Session, user: User, settings: Settings) -> str:
    """The delegation, or a local ``dev:<tenant>:<sub>``; else ``GitHubAccessError(no_delegation)``."""
    raise NotImplementedError("R3-C")


def exchange_at_sign_in(id_token: str, user: User, settings: Settings) -> None:
    """Never raises (R3-C). Until then a no-op so sign-in is unaffected."""
    return None


def prune(session: Session, now: datetime | None = None) -> int:
    raise NotImplementedError("R3-C")
