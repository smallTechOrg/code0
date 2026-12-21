"""The GitHub access layer: borrow a token for a person, build a client (R3-C). R3-B: signatures only."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:  # pragma: no cover
    from sqlalchemy.orm import Session

    from code0.config import Settings
    from code0.db.models import User
    from code0.errors import AppError
    from code0.export.github import GitHubClient
    from code0.github.exchange import BorrowedToken, GitHubAccessError


class GitHubAccess(Protocol):
    def borrow(self, session: Session, user: User, scopes: Sequence[str]) -> BorrowedToken: ...

    def available_hint(self, session: Session, user: User) -> bool:
        """No network."""
        ...


def get_access(settings: Settings | None = None) -> GitHubAccess:
    """``Zer0Access`` | ``PatAccess`` by ``CODE0_GITHUB_SOURCE`` (R3-C)."""
    raise NotImplementedError("R3-C")


def set_access(access: GitHubAccess | None) -> None:
    """Tests: install an access; ``None`` restores the default (R3-C)."""
    raise NotImplementedError("R3-C")


def client_for(token: BorrowedToken, settings: Settings | None = None) -> GitHubClient:
    raise NotImplementedError("R3-C")


def status(session: Session, user: User) -> dict[str, Any]:
    """``GET /api/github/status`` body (60 s cache per user) (R3-C)."""
    raise NotImplementedError("R3-C")


def list_repos(session: Session, user: User, q: str | None = None) -> list[dict[str, Any]]:
    raise NotImplementedError("R3-C")


def to_app_error(e: GitHubAccessError) -> AppError:
    raise NotImplementedError("R3-C")
