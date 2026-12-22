"""Slice 1F — pages ``/login``, ``/``, ``/b/{id}`` and the zero-build static app under ``/static``.

The pages are static HTML shells; all data comes from the JSON API (spec/api.md) via
``static/app.js`` (CSRF header, 401 → /login redirect) and is rendered with ``textContent`` only —
no server text ever reaches ``innerHTML``. The only server-side templating is two ``data-``
attributes on ``<body>``: ``/login`` gets two booleans (Zer0 configured, dev login enabled) and ``/``
gets the server's default answer timeout in minutes (Phase 3: the idea form's "If I'm away, decide for
me after" select labels that choice "(default)").

Signed-out ``/`` answers the landing page (200, Round 2 R1-L, same page as ``/login``); signed-out ``/b/{id}`` and ``/settings`` get a 302 to ``/login?next=<path>``.

Phase 4 (slice 4G): ``/settings`` (tenant settings: the team's Claude login) is admin-only — a signed-in
viewer/editor gets a plain 403 HTML page "Only code0 admins can change settings".

UI polish round 1: every page links its assets as ``/static/<file>?v=<asset version>`` (``pages.render``);
``/static`` answers ``Cache-Control: public, max-age=31536000, immutable`` for a request whose ``?v=`` is
this instance's current asset version and ``no-cache`` otherwise (round 2: rolling deploys); ``/favicon.ico`` serves ``static/favicon.svg``.
"""

from __future__ import annotations

from pathlib import Path
from urllib.parse import parse_qs, quote

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool
from starlette.types import Scope

from code0.auth.oidc import is_configured
from code0.auth.sessions import current_user
from code0.db.models import Role
from code0.config import get_settings
from code0.web import pages
from code0.web.pages import NO_STORE, STATIC_DIR

IMMUTABLE = "public, max-age=31536000, immutable"
REVALIDATE = "no-cache"

router = APIRouter()


def is_current_version(query_string: bytes | str) -> bool:
    """True only when the query has exactly one ``v`` and it equals this instance's ``asset_version()``.

    UI polish round 2: during a rolling deploy a new page's ``?v=<new>`` can reach an old instance; caching
    the old file for a year under the new version would pin a stale asset, so any other ``v`` revalidates."""
    if isinstance(query_string, bytes):
        query_string = query_string.decode("latin-1")
    values = parse_qs(query_string or "", keep_blank_values=True).get("v", [])
    return len(values) == 1 and values[0] == pages.asset_version()


class VersionedStatic(StaticFiles):
    """``/static``: a year-long immutable cache when ``?v=`` is the current asset version (the pages always
    link those), revalidate-every-time otherwise (ETag/Last-Modified still make that cheap)."""

    async def get_response(self, path: str, scope: Scope):
        response = await super().get_response(path, scope)
        if response.status_code in (200, 304):
            current = is_current_version(scope.get("query_string", b"") or b"")
            response.headers["Cache-Control"] = IMMUTABLE if current else REVALIDATE
        return response


def setup(app: FastAPI) -> None:
    app.mount("/static", VersionedStatic(directory=STATIC_DIR), name="static")


def start(app: FastAPI) -> None:
    """No background work for the pages."""


def stop(app: FastAPI) -> None:
    """No background work for the pages."""


def _page(name: str) -> str:
    return pages.render(name)


async def _signed_in(request: Request) -> bool:
    return await run_in_threadpool(current_user, request) is not None


def _to_login(path: str) -> RedirectResponse:
    return RedirectResponse(f"/login?next={quote(path, safe='/')}", status_code=302,
                            headers=NO_STORE)


def render_login() -> str:
    settings = get_settings()
    flags = (f'data-zer0="{1 if is_configured(settings) else 0}" '
             f'data-dev="{1 if settings.dev_login_enabled else 0}"')
    return _page("landing.html").replace('data-zer0="0" data-dev="0"', flags, 1)


def answer_timeout_default_label(minutes: float) -> str:
    """``CODE0_ANSWER_TIMEOUT_MIN`` as a plain number for a ``data-`` attribute (``30``, ``7.5``)."""
    value = float(minutes)
    return str(int(value)) if value.is_integer() else f"{value:g}"


def render_home() -> str:
    default = answer_timeout_default_label(get_settings().answer_timeout_min)
    return _page("index.html").replace('data-answer-timeout-default="30"',
                                       f'data-answer-timeout-default="{default}"', 1)


@router.get("/favicon.ico", include_in_schema=False)
async def favicon():
    return FileResponse(STATIC_DIR / "favicon.svg", media_type="image/svg+xml",
                        headers={"Cache-Control": "public, max-age=86400"})


@router.get("/login", response_class=HTMLResponse)
async def login_page():
    return HTMLResponse(render_login(), headers=NO_STORE)


@router.get("/", response_class=HTMLResponse)
async def home_page(request: Request):
    if not await _signed_in(request):
        return HTMLResponse(render_login(), headers=NO_STORE)    # Round 2 R1: the public landing, no redirect
    return HTMLResponse(render_home(), headers=NO_STORE)


FORBIDDEN_SETTINGS = "Only code0 admins can change settings"


def render_settings_forbidden() -> str:
    return _page("forbidden.html")


@router.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request):
    user = await run_in_threadpool(current_user, request)
    if user is None:
        return _to_login("/settings")
    if not user.has_role(Role.admin):
        return HTMLResponse(render_settings_forbidden(), status_code=403, headers=NO_STORE)
    return HTMLResponse(_page("settings.html"), headers=NO_STORE)


@router.get("/b/{build_id}", response_class=HTMLResponse)
async def build_page(build_id: str, request: Request):
    if not await _signed_in(request):
        return _to_login(f"/b/{build_id}")
    return HTMLResponse(_page("build.html"), headers=NO_STORE)


__all__ = ["router", "setup", "start", "stop", "render_login", "render_home", "render_settings_forbidden",
           "FORBIDDEN_SETTINGS", "VersionedStatic", "is_current_version",
           "answer_timeout_default_label"]
