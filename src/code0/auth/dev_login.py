"""DEV SIGN-IN — local only (spec/capabilities/sign-in.md).

A bypass of Zer0 for running code0 on a laptop: ``GET /auth/dev`` shows a form, ``POST /auth/dev``
(``email``, ``name``, ``role``) signs in as user ``dev:<email>`` in the optional ``tenant`` (a valid Zer0 tenant slug; empty = the owner tenant, ``CODE0_ZER0_TENANT``).

It exists only when ``CODE0_DEV_LOGIN=1`` AND ``CODE0_ENV=local``; otherwise both routes answer 404
(config refuses to start with dev login in any other environment). An unknown role falls back to
``viewer`` (least privilege).
"""

from __future__ import annotations

import html

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool

from code0.auth.oidc import safe_next
from code0.auth.sessions import (
    COOKIE_NAME, create_session, delete_session, set_session_cookie, upsert_user,
)
from code0.config import get_settings
from code0.db.engine import session_scope
from code0.db.models import Role
from code0.errors import not_found, validation
from code0.tenancy import SLUG_HINT, valid_slug
from code0.logging import get_logger

log = get_logger("code0.auth")
router = APIRouter()

LABEL = "DEV SIGN-IN — local only"


def parse_role(raw: str | None) -> Role:
    value = (raw or "").strip().lower()
    return Role(value) if value in Role.__members__ else Role.viewer


def normalize_email(raw: str | None) -> str:
    email = (raw or "").strip().lower()
    local, _, domain = email.partition("@")
    if not local or not domain or len(email) > 254 or any(c.isspace() for c in email):
        raise validation("Enter a valid email address.", {"field": "email"})
    return email


def _require_enabled() -> None:
    if not get_settings().dev_login_enabled:
        raise not_found()


def page(next_path: str = "/") -> str:
    options = "".join(
        f'<option value="{r.value}"{" selected" if r is Role.editor else ""}>{r.value}</option>'
        for r in Role
    )
    return (
        "<!doctype html><html><head><meta charset=utf-8><meta name=color-scheme content=dark>"
        '<meta name=viewport content="width=device-width, initial-scale=1">'
        '<title>code0 — dev sign-in</title><link rel=stylesheet href="/static/app.css"></head>'
        f'<body><main class="wrap"><form method="post" action="/auth/dev" data-testid="dev-login-form" '
        f'class="dev-box" style="max-width:24rem;margin:var(--s5) auto">'
        f"<h1>{LABEL}</h1>"
        '<label>Email <input name="email" type="email" required></label>'
        '<label>Name <input name="name"></label>'
        f'<label>Role <select name="role">{options}</select></label>'
        '<label>Team <input name="tenant" placeholder="default team"></label>'
        f'<input type="hidden" name="next" value="{html.escape(safe_next(next_path))}">'
        '<button type="submit">Sign in</button></form></main></body></html>'
    )


@router.get("/auth/dev", response_class=HTMLResponse)
async def dev_form(next: str = "/"):  # noqa: A002 — the query parameter is called next
    _require_enabled()
    return HTMLResponse(page(next), headers={"Cache-Control": "no-store"})


@router.post("/auth/dev")
async def dev_submit(request: Request, email: str = Form(""), name: str = Form(""),
                     role: str = Form("viewer"), tenant: str = Form(""),
                     next: str = Form("/")):  # noqa: A002
    _require_enabled()
    settings = get_settings()
    email = normalize_email(email)
    chosen = parse_role(role)
    team = tenant.strip() or settings.owner_tenant
    if not valid_slug(team):
        raise validation(SLUG_HINT, {"field": "tenant"})
    display = name.strip()[:200] or email.split("@", 1)[0]

    def _create() -> str:
        with session_scope() as db:
            delete_session(db, request.cookies.get(COOKIE_NAME))  # this browser's previous session
            user = upsert_user(db, tenant=team, sub=f"dev:{email}", email=email,
                               name=display)
            cookie, _ = create_session(db, user.id, chosen)
            return cookie

    cookie = await run_in_threadpool(_create)
    log.info("auth", extra={"sub": f"dev:{email}", "tenant": team,
                            "decision": f"dev_login:{chosen.value}"})
    response = RedirectResponse(safe_next(next), status_code=302)
    set_session_cookie(response, cookie, settings)
    return response
