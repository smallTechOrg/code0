"""``/api/github/*`` (R3-C; spec/api.md → "Round 2 R3 — GitHub via Zer0 and repo changes").

- ``GET /api/github/status`` (viewer) — whether GitHub works for the session user; always 200, problems
  are in ``reason`` / ``message``; never a token.
- ``GET /api/github/repos?q=`` (editor) — the repositories Zer0's App installation on the team's org can
  see; GitHub access errors are 409/503 (``detail.reason = github_<reason>``).
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, FastAPI, Query

from code0.auth.routes import require_editor, require_viewer
from code0.auth.sessions import CurrentUser
from code0.db.engine import session_scope
from code0.db.models import User
from code0.errors import not_found
from code0.github import access
from code0.github.exchange import GitHubAccessError

router = APIRouter()


def _user(db, current: CurrentUser) -> User:
    user = db.get(User, current.user_id)
    if user is None or user.tenant != current.tenant:
        raise not_found("Not found.")
    return user


@router.get("/api/github/status")
def github_status(current: CurrentUser = Depends(require_viewer)):
    with session_scope() as db:
        return access.status(db, _user(db, current))


@router.get("/api/github/repos")
def github_repos(q: str | None = Query(default=None, max_length=100),
                 current: CurrentUser = Depends(require_editor)):
    with session_scope() as db:
        user = _user(db, current)
        try:
            return access.repos_view(db, user, q)
        except GitHubAccessError as e:
            raise access.to_app_error(e) from None


def start(app: FastAPI) -> None:
    """No lifespan work."""


def stop(app: FastAPI) -> None:
    """No lifespan work."""
