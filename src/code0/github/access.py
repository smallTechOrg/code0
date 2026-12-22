"""The GitHub access layer: borrow a token for a person, build a client (spec/architecture.md → "Borrowing").

``get_access()`` is ``Zer0Access`` (the default: a token borrowed from Zer0 for one person, through the
person's delegation) or ``PatAccess`` (``CODE0_GITHUB_SOURCE=pat``, local development only). Every caller
passes the user it acts for — the session user for interactive calls, the build's ``acting_user_id`` for
background ones. A borrowed token is cached in-process only (never stored, never logged) until 5 minutes
before it expires.
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from collections.abc import Sequence
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Protocol

from code0.errors import AppError
from code0.export.github import GitHubClient, GitHubError, HttpGitHubClient, RepoInfo
from code0.github import delegations
from code0.github.exchange import (
    BorrowedToken, GitHubAccessError, access_error, is_configured, reset_shared_exchanges,
    shared_exchange,
)
from code0.logging import get_logger

if TYPE_CHECKING:  # pragma: no cover
    from sqlalchemy.orm import Session

    from code0.config import Settings
    from code0.db.models import User

log = get_logger("code0.github.access")

CACHE_MAX = 256
CACHE_MARGIN = timedelta(minutes=5)
STATUS_TTL_S = 60.0
REPOS_MAX_PAGES = 10
REPOS_RETURNED = 100


class GitHubAccess(Protocol):
    def borrow(self, session: Session, user: User, scopes: Sequence[str]) -> BorrowedToken: ...

    def available_hint(self, session: Session, user: User) -> bool:
        """No network."""
        ...


def _utcnow():
    from code0.db.models import utcnow

    return utcnow()


def _settings(settings: Settings | None) -> Settings:
    if settings is not None:
        return settings
    from code0.config import get_settings

    return get_settings()


class Zer0Access:
    """Tokens borrowed from Zer0 for one person (their delegation), cached per (tenant, user, scopes)."""

    def __init__(self, settings: Settings | None = None):
        self._settings = settings
        self._cache: OrderedDict[tuple, BorrowedToken] = OrderedDict()
        self._lock = threading.Lock()

    @property
    def settings(self) -> Settings:
        return _settings(self._settings)

    def __repr__(self) -> str:
        return "Zer0Access()"

    def borrow(self, session: Session, user: User, scopes: Sequence[str]) -> BorrowedToken:
        settings = self.settings
        if not is_configured(settings):
            raise access_error("not_configured")
        wanted = tuple(sorted(set(scopes)))
        key = (user.tenant, user.id, settings.zer0_issuer, wanted)
        with self._lock:
            hit = self._cache.get(key)
            if hit is not None and hit.expires_at - CACHE_MARGIN > _utcnow():
                self._cache.move_to_end(key)
                return hit
            self._cache.pop(key, None)
        subject = delegations.subject_for(session, user, settings)
        token = shared_exchange(settings).borrow(subject, wanted, tenant=user.tenant, sub=user.sub)
        with self._lock:
            self._cache[key] = token
            self._cache.move_to_end(key)
            while len(self._cache) > CACHE_MAX:
                self._cache.popitem(last=False)
        return token

    def available_hint(self, session: Session, user: User) -> bool:
        settings = self.settings
        if not is_configured(settings):
            return False
        try:
            delegations.subject_for(session, user, settings)
        except GitHubAccessError:
            return False
        return True

    def clear(self) -> None:
        with self._lock:
            self._cache.clear()


class PatAccess:
    """``CODE0_GITHUB_SOURCE=pat`` (local only): ``CODE0_GITHUB_TOKEN`` in ``CODE0_GITHUB_ORG``."""

    def __init__(self, settings: Settings | None = None):
        self._settings = settings

    @property
    def settings(self) -> Settings:
        return _settings(self._settings)

    def __repr__(self) -> str:
        return "PatAccess()"

    def borrow(self, session: Session, user: User, scopes: Sequence[str]) -> BorrowedToken:
        s = self.settings
        if s.github_token is None:
            raise access_error("not_configured")
        return BorrowedToken(token=s.github_token.get_secret_value(),
                             expires_at=_utcnow() + timedelta(hours=1),
                             scopes=tuple(sorted(set(scopes))), account=s.github_org)

    def available_hint(self, session: Session, user: User) -> bool:
        return self.settings.github_token is not None


_override: GitHubAccess | None = None
_default: dict[tuple, GitHubAccess] = {}
_default_lock = threading.Lock()


def get_access(settings: Settings | None = None) -> GitHubAccess:
    """``Zer0Access`` | ``PatAccess`` by ``CODE0_GITHUB_SOURCE`` (tests may install one: ``set_access``)."""
    if _override is not None:
        return _override
    s = _settings(settings)
    cls = PatAccess if s.github_source == "pat" else Zer0Access
    key = (cls,)
    with _default_lock:
        access = _default.get(key)
        if access is None:
            access = _default[key] = cls()
        return access


def set_access(access: GitHubAccess | None) -> None:
    """Tests: install an access; ``None`` restores the default."""
    global _override
    _override = access


def reset_caches() -> None:
    """Tests: forget cached tokens and status answers."""
    with _default_lock:
        for access in _default.values():
            clear = getattr(access, "clear", None)
            if clear is not None:
                clear()
    with _status_lock:
        _status_cache.clear()
    reset_shared_exchanges()


def client_for(token: BorrowedToken, settings: Settings | None = None) -> GitHubClient:
    return HttpGitHubClient(token.token, _settings(settings).github_api_url)


def to_app_error(e: GitHubAccessError) -> AppError:
    """spec/api.md → "GitHub access errors": 409 ``conflict`` (503 ``unavailable``), ``detail.reason =
    github_<reason>``, ``detail.zer0`` = Zer0's own sentence when it gave one."""
    detail: dict[str, Any] = {"reason": f"github_{e.reason}"}
    if e.zer0_message:
        detail["zer0"] = e.zer0_message
    code = "unavailable" if e.status == 503 else "conflict"
    return AppError(code, e.message, status=e.status, detail=detail)


# ---- GET /api/github/status -----------------------------------------------------------------------------

_status_cache: dict[Any, tuple[float, dict[str, Any]]] = {}
_status_lock = threading.Lock()


def status(session: Session, user: User) -> dict[str, Any]:
    """``GET /api/github/status`` body: one ``github:read`` borrow, cached 60 s per user. Never a token."""
    settings = _settings(None)
    key = (user.tenant, user.id, settings.github_source, settings.zer0_issuer)
    now = time.monotonic()
    with _status_lock:
        hit = _status_cache.get(key)
        if hit is not None and now - hit[0] < STATUS_TTL_S:
            return dict(hit[1])
    body: dict[str, Any] = {"available": False, "source": settings.github_source, "account": None,
                            "reason": None, "message": None, "zer0_message": None}
    try:
        token = get_access(settings).borrow(session, user, ["github:read"])
        body.update(available=True, account=token.account)
    except GitHubAccessError as e:
        body.update(reason=e.reason, message=e.message, zer0_message=e.zer0_message)
    with _status_lock:
        _status_cache[key] = (now, body)
        if len(_status_cache) > 1024:
            _status_cache.pop(next(iter(_status_cache)))
    return dict(body)


# ---- GET /api/github/repos ------------------------------------------------------------------------------


def _repo_row(r: RepoInfo) -> dict[str, Any]:
    return {"full_name": r.full_name, "name": r.full_name.partition("/")[2], "private": r.private,
            "description": (r.description or "")[:200], "default_branch": r.default_branch,
            "pushed_at": r.pushed_at, "html_url": r.html_url}


def repos_view(session: Session, user: User, q: str | None = None) -> dict[str, Any]:
    """``{account, repos, total}`` for ``GET /api/github/repos``."""
    settings = _settings(None)
    token = get_access(settings).borrow(session, user, ["github:read"])
    client = client_for(token, settings)
    try:
        repos = client.list_installation_repos(max_pages=REPOS_MAX_PAGES)
    except GitHubError as e:
        log.warning("github", extra={"op": "list_installation_repos", "tenant": user.tenant,
                                     "status": e.code})
        raise access_error("unavailable" if e.code == "unavailable" else "refused") from None
    finally:
        close = getattr(client, "close", None)
        if close is not None:
            close()
    needle = (q or "").strip().lower()
    rows = [r for r in repos if not r.archived and (not needle or needle in r.full_name.lower())]
    rows.sort(key=lambda r: r.pushed_at or "", reverse=True)
    return {"account": token.account, "repos": [_repo_row(r) for r in rows[:REPOS_RETURNED]],
            "total": len(rows)}


def list_repos(session: Session, user: User, q: str | None = None) -> list[dict[str, Any]]:
    return repos_view(session, user, q)["repos"]
