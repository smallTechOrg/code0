"""Routes for slice 1E — public /apps/{id}/… on-demand demo proxy (spec/api.md → Demos).

``start(app)`` creates the ``DemoManager`` (``app.state.demos``) and its idle reaper; ``stop(app)``
stops every demo subprocess. While a demo starts, HTML requests get the "Starting demo…" page
(200, ``Refresh: 2``) and other requests 503 ``demo_starting`` with ``Retry-After: 2``. Failures get
a plain HTML page ("This demo isn't available: …" + log tail).

Phase 3 (3C): what ``/apps/<id>/`` serves is decided by ``demos.partial.demo_ref`` (through the
manager's ``want_ref``): a ``succeeded`` build with ``demo_status = ready`` serves ``main``; a ``failed``
build — or one being retried and not yet terminal — serves its last gated commit (partial demo); any
other build, or one without a gated commit, gets the 404 "No demo for this build" page. When the
wanted ref changes (e.g. the retried build succeeded) the running partial demo is replaced.
"""

from __future__ import annotations

import html
from urllib.parse import quote

import httpx
from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from code0.config import get_settings
from code0.demos import launcher, proxy
from code0.demos.manager import DemoManager, Lookup, db_demo_ref
from code0.errors import envelope
from code0.logging import get_logger
from code0.storage import get_storage

log = get_logger("code0.demos")

router = APIRouter(tags=["demos"])
_METHODS = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]
_NO_STORE = {"Cache-Control": "no-store"}


def _new_manager() -> DemoManager:
    s = get_settings()
    return DemoManager(demos_dir=s.data_path / "demos", storage=get_storage(),
                       max_running=s.demo_max_running, idle_s=s.demo_idle_min * 60,
                       want_ref=db_demo_ref)


def get_manager(app: FastAPI) -> DemoManager:
    manager = getattr(app.state, "demos", None)
    if manager is None:  # e.g. an ASGI client without lifespan: serve, just no reaper
        manager = app.state.demos = _new_manager()
    return manager


def start(app: FastAPI) -> None:
    manager = get_manager(app)
    manager.sweep_stale()   # leftovers of a previous run (spec: demos dir is a cache)
    manager.start_reaper()


async def stop(app: FastAPI) -> None:
    manager = getattr(app.state, "demos", None)
    if manager is not None:
        await manager.close()
        app.state.demos = None


# ---- pages ---------------------------------------------------------------------------------------


def _page(title: str, body: str, status: int, headers: dict[str, str] | None = None) -> HTMLResponse:
    doc = ("<!doctype html><html><head><meta charset=utf-8>"
           "<meta name=viewport content='width=device-width,initial-scale=1'>"
           f"<title>{html.escape(title)}</title>"
           "<style>body{font:16px/1.5 system-ui,sans-serif;max-width:46rem;margin:3rem auto;"
           "padding:0 1rem;color:#222}pre{background:#f4f4f4;padding:1rem;overflow:auto;"
           "font-size:13px;white-space:pre-wrap}</style>"
           f"</head><body>{body}</body></html>")
    return HTMLResponse(doc, status_code=status, headers={**_NO_STORE, **(headers or {})})


def starting_page() -> HTMLResponse:
    body = ("<meta http-equiv=refresh content=2><h1>Starting demo…</h1><p>This demo was asleep. "
            "It usually takes a few seconds to wake up; this page refreshes by itself.</p>")
    return _page("Starting demo…", body, 200, {"Refresh": "2"})


def error_page(status: int, reason: str, tail: str = "") -> HTMLResponse:
    body = f"<h1>This demo isn't available</h1><p>This demo isn't available: {html.escape(reason)}.</p>"
    if tail:
        body += f"<p>Last log lines:</p><pre>{html.escape(tail)}</pre>"
    return _page("Demo unavailable", body, status)


def _wants_html(request: Request) -> bool:
    return "text/html" in request.headers.get("accept", "")


def _starting(request: Request) -> Response:
    if _wants_html(request):
        return starting_page()
    return JSONResponse(envelope("demo_starting", "The demo is starting; retry in a moment."),
                        status_code=503, headers={"Retry-After": "2", **_NO_STORE})


def _error(look: Lookup) -> Response:
    return error_page(look.status, look.reason, look.log_tail)


def upstream_rel(raw_path: bytes | None, build_id: str, path: str) -> str:
    """The MVP-relative path (still percent-encoded as the browser sent it) after ``/apps/<id>``.

    The raw path is used only when it really starts with the literal prefix; an encoded prefix
    (``/apps/b%5Fx/…``) would make a decoded-length cut land mid-path, so then the matched (decoded)
    ``path`` param is re-encoded instead."""
    prefix = launcher.base_path(build_id) + "/"
    raw = raw_path.decode("latin-1") if raw_path else ""
    if raw.startswith(prefix):
        return raw[len(prefix) - 1:]
    return "/" + quote(path, safe="/:@!$&'()*+,;=-._~")


# ---- routes --------------------------------------------------------------------------------------


@router.api_route("/apps/{build_id}", methods=_METHODS, include_in_schema=False)
async def demo_redirect(request: Request, build_id: str) -> Response:
    if not launcher.valid_build_id(build_id):
        return error_page(404, "No demo for this build")
    url = f"/apps/{build_id}/"
    if request.url.query:
        url += "?" + request.url.query
    return RedirectResponse(url, status_code=307)


@router.api_route("/apps/{build_id}/{path:path}", methods=_METHODS, include_in_schema=False)
async def demo_proxy(request: Request, build_id: str, path: str) -> Response:
    if not launcher.valid_build_id(build_id):
        return error_page(404, "No demo for this build")
    manager = get_manager(request.app)
    look = await manager.lookup(build_id)
    if look.kind == "starting":
        return _starting(request)
    if look.kind == "error" or look.state is None or look.state.proc is None:
        return _error(look)
    st = look.state
    rel = upstream_rel(request.scope.get("raw_path"), build_id, path)
    try:
        return await proxy.forward(request, manager.client, build_id=build_id, port=st.proc.port,
                                   kind=st.proc.kind, rel_path=rel)
    except httpx.TransportError:
        return _error(await manager.report_unreachable(st))
