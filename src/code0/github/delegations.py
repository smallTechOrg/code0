"""Per-person Zer0 delegations, encrypted at rest (spec/data.md → zer0_delegations; spec/architecture.md →
"People and delegations").

A delegation (``z0d_…``) is what Zer0 lends code0 *for one person* after an ID token is exchanged at sign-in.
It lives in ``zer0_delegations`` as Fernet ciphertext; the key is an HKDF of ``CODE0_SESSION_SECRET`` (no new
secret). It is never sent to a client and never logged; a row is only usable for the user (tenant) it was
stored for.
"""

from __future__ import annotations

import base64
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from sqlalchemy import delete

from code0.db.models import Zer0Delegation, utcnow
from code0.github.exchange import (
    Delegation, GitHubAccessError, access_error, is_configured, shared_exchange,
)
from code0.logging import get_logger

if TYPE_CHECKING:  # pragma: no cover
    from sqlalchemy.orm import Session

    from code0.config import Settings
    from code0.db.models import User

log = get_logger("code0.github.delegations")

HKDF_INFO = b"code0 zer0 delegation v1"
PRUNE_AFTER = timedelta(hours=24)
MIN_LEFT = timedelta(minutes=10)    # a stored delegation with less left is not trusted for a new call (R4-B)


def _fernet(settings: Settings | None = None) -> Fernet:
    if settings is None:
        from code0.config import get_settings

        settings = get_settings()
    secret = settings.session_secret.get_secret_value() if settings.session_secret else ""
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=HKDF_INFO).derive(secret.encode())
    return Fernet(base64.urlsafe_b64encode(key))


def save(session: Session, user: User, d: Delegation) -> None:
    """Upsert the user's delegation (a new sign-in replaces the row)."""
    cipher = _fernet().encrypt(d.token.encode())
    now = utcnow()
    row = session.get(Zer0Delegation, user.id)
    if row is None:
        session.add(Zer0Delegation(user_id=user.id, tenant=user.tenant, ciphertext=cipher,
                                   expires_at=d.expires_at, created_at=now))
    else:
        row.tenant, row.ciphertext, row.expires_at, row.created_at = (
            user.tenant, cipher, d.expires_at, now)
    session.flush()


def load(session: Session, user: User) -> Delegation | None:
    """None: missing / expired / undecryptable / tenant mismatch."""
    row = session.get(Zer0Delegation, user.id)
    if row is None or row.tenant != user.tenant or row.expires_at <= utcnow():
        return None
    try:
        token = _fernet().decrypt(bytes(row.ciphertext)).decode()
    except (InvalidToken, ValueError):
        log.warning("zer0_delegation_undecryptable", extra={"tenant": user.tenant})
        return None
    return Delegation(token=token, expires_at=row.expires_at)


def dev_subject(user: User, settings: Settings) -> str | None:
    """A local dev-login user's stand-in subject (``dev:<tenant>:<sub>``); only with ``CODE0_ENV=local``."""
    if settings.is_local and user.sub.startswith("dev:"):
        return f"dev:{user.tenant}:{user.sub}"
    return None


def subject_for(session: Session, user: User, settings: Settings) -> str:
    """The delegation, or a local ``dev:<tenant>:<sub>``; else ``GitHubAccessError(no_delegation)``."""
    d = load(session, user)
    if d is not None:
        return d.token
    dev = dev_subject(user, settings)
    if dev is not None:
        return dev
    raise access_error("no_delegation")


def exchange_at_sign_in(id_token: str, user: User, settings: Settings) -> None:
    """Exchange the ID token just verified for a delegation and store it. Never raises: a failure is
    logged (by the exchange) and the person simply has no delegation."""
    try:
        if not is_configured(settings):
            return
        d = shared_exchange(settings).delegate(id_token, tenant=user.tenant, sub=user.sub)
        from code0.db.engine import session_scope

        with session_scope() as db:
            save(db, user, d)
    except GitHubAccessError:
        return   # already logged as event=zer0_exchange decision=error
    except Exception as exc:  # noqa: BLE001 — sign-in must never fail because of this
        log.warning("zer0_exchange", extra={"kind": "delegation", "tenant": user.tenant, "sub": user.sub,
                                            "decision": "error", "error": type(exc).__name__})


def ensure_for_identity(session: Session, user: User, raw_identity: str,
                        settings: Settings | None = None) -> Delegation:
    """A delegation for ``user`` on an MCP call (spec/architecture.md → "GitHub for a person on MCP").

    The stored one when it has more than 10 minutes left (a web sign-in's 12 h); else this call's
    ``X-Zer0-Identity`` exchanged for a 30-minute delegation (``source="identity"``), stored only when there is
    no row or it outlives the stored one — a short identity delegation never replaces a longer-lived row. Returns
    the delegation that is stored afterwards (the one ``access.borrow`` will use): the fresh one, or the longer-
    lived stored one when the fresh one was not saved. Zer0 refusing the identity (an unlinked person, a reused ``jti``) is ``GitHubAccessError(no_delegation)``
    and the stored row is kept. The raw identity is never logged or stored."""
    if settings is None:
        from code0.config import get_settings

        settings = get_settings()
    now = utcnow()
    current = load(session, user)
    if current is not None and current.expires_at - now > MIN_LEFT:
        return current
    if not is_configured(settings):
        raise access_error("not_configured")
    fresh = shared_exchange(settings).delegate(raw_identity, tenant=user.tenant, sub=user.sub,
                                               source="identity")
    row = session.get(Zer0Delegation, user.id)
    if row is None or row.tenant != user.tenant or fresh.expires_at > row.expires_at:
        save(session, user, fresh)
        return fresh
    return load(session, user) or fresh


def prune(session: Session, now: datetime | None = None) -> int:
    """Delete rows expired more than 24 h ago."""
    cutoff = (now or utcnow()) - PRUNE_AFTER
    return session.execute(delete(Zer0Delegation).where(Zer0Delegation.expires_at < cutoff)).rowcount or 0


def prune_all() -> int:
    """Tick helper (own session)."""
    from code0.db.engine import session_scope

    with session_scope() as db:
        return prune(db)
