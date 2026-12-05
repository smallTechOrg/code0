"""code0 web sessions, roles and CSRF (spec/data.md → web_sessions, spec/api.md → auth columns).

- ``upsert_user`` keys users on (tenant, sub) only — never email.
- ``create_session`` stores the SHA-256 of a random 32-byte cookie value, the role and a CSRF token;
  7-day lifetime.
- ``require_role(role)`` is a FastAPI dependency: no/expired session → 401 ``unauthenticated``;
  lower role → 403 ``forbidden``; unsafe method without the matching ``X-CSRF-Token`` → 403 ``csrf``.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import uuid
from dataclasses import dataclass
from datetime import timedelta

from fastapi import Request, Response
from sqlalchemy import delete, select

from code0.config import Settings, get_settings
from code0.db.engine import session_scope
from code0.db.models import ROLE_ORDER, Role, User, WebSession, utcnow
from code0.errors import AppError

COOKIE_NAME = "code0_session"
CSRF_HEADER = "X-CSRF-Token"
SESSION_LIFETIME = timedelta(days=7)
SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


@dataclass(frozen=True)
class CurrentUser:
    user_id: uuid.UUID
    tenant: str
    sub: str
    email: str
    name: str
    picture: str | None
    role: Role
    csrf_token: str
    session_hash: str

    def has_role(self, role: Role | str) -> bool:
        return ROLE_ORDER[self.role] >= ROLE_ORDER[Role(role)]


def hash_token(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def upsert_user(db, *, tenant: str, sub: str, email: str, name: str,
                picture: str | None = None) -> User:
    user = db.execute(select(User).where(User.tenant == tenant, User.sub == sub)).scalar_one_or_none()
    now = utcnow()
    if user is None:
        user = User(tenant=tenant, sub=sub, email=email, name=name, picture=picture,
                    created_at=now, last_login_at=now)
        db.add(user)
    else:
        user.email, user.name, user.picture, user.last_login_at = email, name, picture, now
    db.flush()
    return user


def create_session(db, user_id: uuid.UUID, role: Role | str) -> tuple[str, WebSession]:
    """Returns ``(cookie_value, row)``; only the hash of the cookie value is stored."""
    value = secrets.token_urlsafe(32)
    now = utcnow()
    row = WebSession(id_hash=hash_token(value), user_id=user_id, role=Role(role).value,
                     csrf_token=secrets.token_urlsafe(32), created_at=now,
                     expires_at=now + SESSION_LIFETIME)
    db.add(row)
    db.flush()
    return value, row


def load_session(db, cookie_value: str | None) -> CurrentUser | None:
    if not cookie_value:
        return None
    row = db.execute(
        select(WebSession, User).join(User, User.id == WebSession.user_id)
        .where(WebSession.id_hash == hash_token(cookie_value))
    ).first()
    if row is None:
        return None
    ws, user = row
    if ws.expires_at <= utcnow():
        return None
    return CurrentUser(user_id=user.id, tenant=user.tenant, sub=user.sub, email=user.email,
                       name=user.name, picture=user.picture, role=Role(ws.role),
                       csrf_token=ws.csrf_token, session_hash=ws.id_hash)


def delete_session(db, cookie_value: str | None) -> None:
    if cookie_value:
        db.execute(delete(WebSession).where(WebSession.id_hash == hash_token(cookie_value)))


SESSION_PRUNE_AFTER = timedelta(hours=24)


def prune_expired(now=None) -> int:
    """Phase 5 (L6/M4; spec/data.md → Retention): delete sessions that expired more than 24 h ago
    (``DELETE … WHERE expires_at < now() - 24 h``); run hourly by the tick. Returns the count."""
    cutoff = (now or utcnow()) - SESSION_PRUNE_AFTER
    with session_scope() as db:
        return db.execute(delete(WebSession).where(WebSession.expires_at < cutoff)).rowcount or 0


def set_session_cookie(response: Response, value: str, settings: Settings | None = None) -> None:
    settings = settings or get_settings()
    response.set_cookie(COOKIE_NAME, value, max_age=int(SESSION_LIFETIME.total_seconds()),
                        httponly=True, samesite="lax", secure=not settings.is_local, path="/")


def clear_session_cookie(response: Response) -> None:
    response.delete_cookie(COOKIE_NAME, path="/")


def current_user(request: Request) -> CurrentUser | None:
    """The signed-in user or None (sync — FastAPI runs it in the threadpool)."""
    with session_scope() as db:
        return load_session(db, request.cookies.get(COOKIE_NAME))


def check_csrf(request: Request, user: CurrentUser) -> None:
    if request.method in SAFE_METHODS:
        return
    sent = request.headers.get(CSRF_HEADER, "")
    if not sent or not hmac.compare_digest(sent, user.csrf_token):
        raise AppError("csrf", "Missing or invalid CSRF token. Reload the page and try again.")


def require_role(role: Role | str):
    """Dependency factory: ``Depends(require_role("editor"))`` → ``CurrentUser``."""
    needed = Role(role)

    def dependency(request: Request) -> CurrentUser:
        user = current_user(request)
        if user is None:
            raise AppError("unauthenticated", "Please sign in.")
        if not user.has_role(needed):
            raise AppError("forbidden", f"This needs the {needed.value} role in code0.")
        check_csrf(request, user)
        return user

    dependency.__name__ = f"require_{needed.value}"
    return dependency
