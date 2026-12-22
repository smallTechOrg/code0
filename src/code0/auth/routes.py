"""Routes for slice 1A — /auth/zer0/start, /auth/zer0/callback, /auth/dev, /auth/logout, /api/me.

Role dependencies for other slices: ``code0.auth.sessions.require_role(role)`` (architecture-fixed name),
plus the ready-made instances ``require_viewer`` / ``require_editor`` / ``require_admin`` below
(reads → viewer; starting builds, answering, cancelling → editor; tenant settings → admin).
"""

from __future__ import annotations

import html
import hmac
from urllib.parse import quote

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from code0.auth import dev_login
from code0.auth.oidc import (
    LOGIN_COOKIE, LOGIN_MAX_AGE, LoginState, OidcClient, OidcError, check_state, dump_login_state,
    is_configured, load_login_state, safe_next,
)
from code0.auth.sessions import (
    COOKIE_NAME, CSRF_HEADER, CurrentUser, clear_session_cookie, create_session, current_user,
    delete_session, require_role, set_session_cookie, upsert_user,
)
from code0.claude.policy import describe
from code0.config import Settings, get_settings
from code0.db.engine import session_scope
from code0.db.models import User
from code0.errors import AppError, error_page, unauthenticated
from code0.github.delegations import exchange_at_sign_in
from code0.logging import get_logger

log = get_logger("code0.auth")

require_viewer = require_role("viewer")
require_editor = require_role("editor")
require_admin = require_role("admin")

router = APIRouter()
router.include_router(dev_login.router)

NOT_CONFIGURED = "Sign-in is not configured."


def setup(app: FastAPI) -> None:
    app.state.oidc_clients = {}


def start(app: FastAPI) -> None:
    """Nothing to start: discovery/JWKS are fetched lazily and cached per app."""


def stop(app: FastAPI) -> None:
    getattr(app.state, "oidc_clients", {}).clear()


def oidc_client(request: Request, settings: Settings) -> OidcClient:
    clients = getattr(request.app.state, "oidc_clients", None)
    if clients is None:
        clients = request.app.state.oidc_clients = {}
    key = (settings.zer0_issuer, settings.zer0_client_id)
    client = clients.get(key)
    if client is None:
        client = clients[key] = OidcClient(settings)
    else:
        client.settings = settings
    return client


def _retry_url(next_path: str) -> str:
    return "/auth/zer0/start?next=" + quote(next_path, safe="/")


def _refused(reason: str, status: int = 403, retry: str | None = None) -> HTMLResponse:
    resp = error_page(status, reason)
    if retry:
        body = resp.body.decode().replace(
            "</body>", f'<p><a href="{html.escape(retry)}">Try again</a></p></body>')
        resp = HTMLResponse(body, status_code=status)
    resp.delete_cookie(LOGIN_COOKIE, path="/auth/zer0")
    resp.headers["Cache-Control"] = "no-store"
    return resp


@router.get("/auth/zer0/start")
async def zer0_start(request: Request, next: str = "/"):  # noqa: A002
    settings = get_settings()
    if not is_configured(settings):
        return _refused(NOT_CONFIGURED, status=404)
    ls = LoginState.new(next)
    try:
        url = await oidc_client(request, settings).authorize_url(ls)
    except OidcError as exc:
        log.warning("auth", extra={"sub": None, "tenant": None, "decision": exc.decision})
        return _refused(exc.reason, status=503, retry=_retry_url(ls.next))
    resp = RedirectResponse(url, status_code=302)
    resp.set_cookie(LOGIN_COOKIE, dump_login_state(settings, ls), max_age=LOGIN_MAX_AGE,
                    httponly=True, samesite="lax", secure=not settings.is_local, path="/auth/zer0")
    resp.headers["Cache-Control"] = "no-store"
    return resp


@router.get("/auth/zer0/callback")
async def zer0_callback(request: Request, code: str = "", state: str = "", error: str = ""):
    settings = get_settings()
    if not is_configured(settings):
        return _refused(NOT_CONFIGURED, status=404)
    retry = "/auth/zer0/start"
    try:
        ls = load_login_state(settings, request.cookies.get(LOGIN_COOKIE))
        retry = _retry_url(ls.next)
        check_state(ls, state)
        if error or not code:
            raise OidcError("Zer0 did not complete the sign-in. Try again.",
                            f"authorize_error:{error[:40] or 'no_code'}")
        client = oidc_client(request, settings)
        token = await client.exchange_code(code, ls.verifier)
        ident = await client.verify_id_token(token, ls.nonce)
    except OidcError as exc:
        log.warning("auth", extra={"sub": None, "tenant": exc.tenant, "decision": exc.decision})
        return _refused(exc.reason, retry=retry)

    def _create():
        with session_scope() as db:
            delete_session(db, request.cookies.get(COOKIE_NAME))  # this browser's previous session
            user = upsert_user(db, tenant=ident.tenant, sub=ident.sub, email=ident.email,
                               name=ident.name, picture=ident.picture)
            cookie, _ = create_session(db, user.id, ident.role)
            db.expunge(user)   # the delegation exchange below reads id/tenant/sub after this commit
            return cookie, user

    cookie, user = await run_in_threadpool(_create)
    # R3: exchange the ID token for a Zer0 delegation (GitHub access); never raises, never blocks sign-in.
    await run_in_threadpool(exchange_at_sign_in, token, user, settings)
    log.info("auth", extra={"sub": ident.sub, "tenant": ident.tenant,
                            "decision": f"allow:{ident.role.value}"})
    resp = RedirectResponse(ls.next, status_code=302)
    resp.delete_cookie(LOGIN_COOKIE, path="/auth/zer0")
    set_session_cookie(resp, cookie, settings)
    resp.headers["Cache-Control"] = "no-store"
    return resp


@router.post("/auth/logout")
async def logout(request: Request):
    """Ends the code0 session only. CSRF via ``X-CSRF-Token`` (or form field ``csrf_token``)."""
    user: CurrentUser | None = await run_in_threadpool(current_user, request)
    if user is None:
        raise unauthenticated()
    sent = request.headers.get(CSRF_HEADER, "")
    if not sent and "form" in request.headers.get("content-type", ""):
        sent = str((await request.form()).get("csrf_token", ""))
    if not sent or not hmac.compare_digest(sent, user.csrf_token):
        raise AppError("csrf", "Missing or invalid CSRF token. Reload the page and try again.")

    def _delete() -> None:
        with session_scope() as db:
            delete_session(db, request.cookies.get(COOKIE_NAME))

    await run_in_threadpool(_delete)
    log.info("auth", extra={"sub": user.sub, "tenant": user.tenant, "decision": "logout"})
    resp = RedirectResponse("/login", status_code=302)
    clear_session_cookie(resp)
    return resp


@router.get("/api/me")
def me(user: CurrentUser = Depends(require_viewer)):
    # Phase 3 (3B): the person's remembered "Notify me in Slack" choice + whether notifications
    # are configured at all (CODE0_NOTIFIER != none).
    with session_scope() as db:
        notify_default = db.execute(
            select(User.notify_default).where(User.id == user.user_id)).scalar_one_or_none()
    login = describe(user.tenant)
    return {
        "user": {"id": str(user.user_id), "email": user.email, "name": user.name,
                 "picture": user.picture},
        "tenant": user.tenant,
        "owner_tenant": user.tenant == get_settings().owner_tenant,
        "claude_login": {"source": login.source, "shared": login.shared},
        "role": user.role.value,
        "csrf_token": user.csrf_token,
        "dev": user.sub.startswith("dev:"),
        "prefs": {"notify_default": bool(notify_default)},
        "notify_available": get_settings().notifier != "none",
    }


__all__ = ["router", "setup", "start", "stop", "require_viewer", "require_editor", "require_admin",
           "safe_next"]
