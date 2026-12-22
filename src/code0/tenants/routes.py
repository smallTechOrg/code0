"""Tenant settings routes (slice 4C; spec/api.md → Tenant settings), all admin-only:

- ``GET    /api/tenant/claude``        → the session tenant's login status (never the token);
- ``PUT    /api/tenant/claude``        body ``{token}`` → stored, status;
- ``DELETE /api/tenant/claude``        → removed, status;
- ``POST   /api/tenant/claude/check``  → one ``credential_check`` CLI call → ``{ok, message}``.

Any tenant's admin (Round 2 R2) sees and changes only their own team's login: every route reads the
session's tenant. With the ``secretmanager`` store the first save creates the team's secret.

``start(app)`` loads (locally: creates) the ``db`` store's Fernet key so a malformed key or a key file
with loose permissions stops the service at boot with a clear message, not at the first build.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, FastAPI
from pydantic import BaseModel, ConfigDict

from code0.auth.routes import require_admin
from code0.auth.sessions import CurrentUser
from code0.config import get_settings
from code0.logging import get_logger

from . import service
from .store import CredentialKeyError, DbEncryptedStore, get_store

log = get_logger("code0.tenants")
router = APIRouter()


class TokenBody(BaseModel):
    model_config = ConfigDict(extra="ignore", hide_input_in_errors=True)
    token: Any = None


@router.get("/api/tenant/claude")
def get_claude(user: CurrentUser = Depends(require_admin)):
    return service.status(user.tenant)


@router.put("/api/tenant/claude")
def put_claude(body: TokenBody, user: CurrentUser = Depends(require_admin)):
    return service.save_token(user.tenant, body.token, user.user_id)


@router.delete("/api/tenant/claude")
def delete_claude(user: CurrentUser = Depends(require_admin)):
    return service.delete_token(user.tenant, user.user_id)


@router.post("/api/tenant/claude/check")
def check_claude(user: CurrentUser = Depends(require_admin)):
    return service.check_login(user.tenant)


def start(app: FastAPI) -> None:
    store = get_store(get_settings())
    if isinstance(store, DbEncryptedStore):
        try:
            store.check_key()
        except CredentialKeyError as e:
            log.error("credentials_key_invalid", extra={"reason": e.message})
            raise


def stop(app: FastAPI) -> None:
    """No lifespan work."""
