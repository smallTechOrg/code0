"""The demos app — public demos on **their own origin** (Phase 5, B1/B2; spec/api.md → "Demos",
spec/architecture.md → "Demos on their own origin").

``create_demos_app(source)`` serves:

- ANY ``/apps/{id}`` → 307 ``/apps/{id}/``;
- ANY ``/apps/{id}/{path}`` → on-demand start + streaming reverse proxy (``DemoManager`` +
  ``demos.proxy``). While starting, HTML requests get the "Starting demo…" page (200, ``Refresh: 2``),
  others 503 ``demo_starting`` with ``Retry-After: 2``; failures a plain HTML page ("This demo isn't
  available: …" + log tail); the service unreachable or refusing → 503 "Demos are unavailable right now";
  (5C, H1) a new start beyond the per-IP first-hit limit → 429 page / ``rate_limited``; the start queue
  full → 503 "Demos are busy right now" page / ``unavailable``, ``Retry-After: 30``. A queued start gets
  the same "Starting demo…" page as a starting one;
- ``GET /health`` → ``{"ok": true, "running": n, "starting": n}`` (no DB);
- anything else → the plain 404 page.

Every response carries ``DEMOS_CSP`` (added after the MVP's own headers; an MVP CSP is kept and browsers
enforce both). What is demoable, and the bundle credential, come from the ``DemoSource`` — locally
``HttpDemoSource`` over ``CODE0_INTERNAL_URL`` with the per-process local token, in the cloud with the
metadata server's ID token (5D). This module never imports the DB engine or a driver
(``tests/unit/demos/test_demos_no_db.py``).
"""

from __future__ import annotations

import html
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from code0.config import get_settings
from code0.demos import launcher, proxy, urls
from code0.demos.manager import BUSY, RATE_LIMITED, DemoManager, Lookup
from code0.demos.source import DemoSource, HttpDemoSource, IdTokenProvider
from code0.errors import envelope
from code0.logging import RequestLoggingMiddleware, get_logger

log = get_logger("code0.demos")

DEMOS_CSP = ("sandbox allow-scripts allow-forms allow-popups allow-popups-to-escape-sandbox "
             "allow-modals allow-downloads allow-same-origin; frame-ancestors 'none'")
_METHODS = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]
_NO_STORE = {"Cache-Control": "no-store"}
NO_DEMO = "No demo for this build"


# ---- CSP on every response --------------------------------------------------------------------------


class DemosCspMiddleware:
    """Pure ASGI: append ``Content-Security-Policy: <DEMOS_CSP>`` to every HTTP response start
    (after the MVP's own headers — an MVP CSP is kept, browsers enforce both)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        started = False

        async def send_with_csp(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                headers = list(message.get("headers") or [])
                headers.append((b"content-security-policy", DEMOS_CSP.encode("latin-1")))
                message = {**message, "headers": headers}
            await send(message)

        try:
            await self.app(scope, receive, send_with_csp)
        except Exception:
            # An unexpected error still answers with the CSP (the server's own 500 would not).
            log.error("demos_unhandled_error", extra={"path": scope.get("path")}, exc_info=True)
            if started:
                raise
            await error_page(500, "something went wrong")(scope, receive, send_with_csp)


# ---- pages ------------------------------------------------------------------------------------------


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


def not_found_page() -> HTMLResponse:
    return _page("Not found", "<h1>Not found</h1><p>There is nothing here.</p>", 404)


def _wants_html(request: Request) -> bool:
    return "text/html" in request.headers.get("accept", "")


def _starting(request: Request) -> Response:
    if _wants_html(request):
        return starting_page()
    return JSONResponse(envelope("demo_starting", "The demo is starting; retry in a moment."),
                        status_code=503, headers={"Retry-After": "2", **_NO_STORE})


def _error(look: Lookup) -> Response:
    return error_page(look.status, look.reason, look.log_tail)


def _limited(request: Request) -> Response:
    """(H1/F2) 429: this client IP started too many demos, or asked about too many that are not running,
    in the last minute."""
    headers = {"Retry-After": "60"}
    if _wants_html(request):
        return _page("Too many demos", f"<h1>Too many demos</h1><p>{html.escape(RATE_LIMITED)}</p>",
                     429, headers)
    return JSONResponse(envelope("rate_limited", RATE_LIMITED), status_code=429,
                        headers={**headers, **_NO_STORE})


def _busy(request: Request) -> Response:
    """(H1) 503: too many demos are already waiting for a start slot."""
    headers = {"Retry-After": "30"}
    if _wants_html(request):
        return _page("Demos are busy", f"<h1>Demos are busy</h1><p>{html.escape(BUSY)}</p>", 503,
                     headers)
    return JSONResponse(envelope("unavailable", BUSY), status_code=503, headers={**headers, **_NO_STORE})


def client_ip(request: Request) -> str:
    """The client address the per-IP limits count. Locally the socket peer (uvicorn runs the demos app
    with ``proxy_headers=False``, so a forged ``X-Forwarded-For`` never replaces it); on Cloud Run the
    LAST ``X-Forwarded-For`` entry (the one Google's front end appended — earlier ones are
    client-supplied). > Assumed (spec): Cloud Run appends it for direct ``*.run.app`` traffic."""
    peer = request.client.host if request.client else "unknown"
    if get_settings().env == "local":
        return peer
    xff = request.headers.get("x-forwarded-for") or ""
    last = xff.rsplit(",", 1)[-1].strip()
    return last or peer


# ---- the manager --------------------------------------------------------------------------------------


def default_source() -> DemoSource:
    """``HttpDemoSource`` over ``CODE0_INTERNAL_URL``: the local token in ``CODE0_ENV=local`` (in-process
    demos server), else the metadata server's ID token (5D)."""
    from code0.demos.source import LocalProcessTokenProvider, MetadataIdTokenProvider

    s = get_settings()
    tokens: IdTokenProvider
    if s.env == "local":
        tokens = LocalProcessTokenProvider()
    else:
        tokens = MetadataIdTokenProvider(audience=s.effective_internal_url)
    return HttpDemoSource(s.effective_internal_url, tokens)


def _new_manager(source: DemoSource) -> DemoManager:
    s = get_settings()
    return DemoManager(demos_dir=s.data_path / "demos", source=source,
                       max_running=s.demo_max_running, idle_s=s.demo_idle_min * 60,
                       first_hits_per_min=s.demo_first_hits_per_min, max_queued=s.demo_max_queued,
                       lookups_per_min=s.demo_lookups_per_min)


def get_manager(app: FastAPI) -> DemoManager:
    manager = getattr(app.state, "demos", None)
    if manager is None:  # e.g. an ASGI client without lifespan: serve, just no reaper
        manager = app.state.demos = _new_manager(app.state.demo_source)
    return manager


# ---- the app ------------------------------------------------------------------------------------------


def create_demos_app(source: DemoSource | None = None) -> FastAPI:
    """The demos ASGI app (routes ``/apps/…``, ``/health``; everything else 404). No DB import."""
    source = source if source is not None else default_source()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        manager = get_manager(app)
        manager.sweep_stale()   # leftovers of a previous run (spec: demos dir is a cache)
        manager.start_reaper()
        log.info("demos_startup", extra={"demos_url": urls.demos_base()})
        try:
            yield
        finally:
            current = getattr(app.state, "demos", None)
            if current is not None:
                await current.close()
                app.state.demos = None
            log.info("demos_shutdown")

    app = FastAPI(title="code0 demos", lifespan=lifespan, docs_url=None, redoc_url=None,
                  openapi_url=None)
    app.state.demo_source = source
    app.add_middleware(DemosCspMiddleware)
    app.add_middleware(RequestLoggingMiddleware)

    @app.get("/health", include_in_schema=False)
    async def health():
        manager = getattr(app.state, "demos", None)
        states = list(manager.states.values()) if manager is not None else []
        return JSONResponse({"ok": True,
                             "running": sum(1 for s in states if s.status == "running"),
                             "starting": sum(1 for s in states if s.status == "starting")},
                            headers=_NO_STORE)

    @app.api_route("/apps/{build_id}", methods=_METHODS, include_in_schema=False)
    async def demo_redirect(request: Request, build_id: str) -> Response:
        if not launcher.valid_build_id(build_id):
            return error_page(404, NO_DEMO)
        url = f"/apps/{build_id}/"
        if request.url.query:
            url += "?" + request.url.query
        return RedirectResponse(url, status_code=307)

    @app.api_route("/apps/{build_id}/{path:path}", methods=_METHODS, include_in_schema=False)
    async def demo_proxy(request: Request, build_id: str, path: str) -> Response:
        if not launcher.valid_build_id(build_id):
            return error_page(404, NO_DEMO)
        manager = get_manager(request.app)
        look = await manager.lookup(build_id, client_ip=client_ip(request))
        if look.kind == "starting":
            return _starting(request)
        if look.kind == "limited":
            return _limited(request)
        if look.kind == "busy":
            return _busy(request)
        if look.kind == "error" or look.state is None or look.state.proc is None:
            return _error(look)
        st = look.state
        rel = urls.upstream_rel(request.scope.get("raw_path"), build_id, path)
        try:
            return await proxy.forward(request, manager.client, build_id=build_id,
                                       port=st.proc.port, kind=st.proc.kind, rel_path=rel)
        except httpx.TransportError:
            return _error(await manager.report_unreachable(st))

    @app.api_route("/{path:path}", methods=_METHODS, include_in_schema=False)
    async def anything_else(path: str) -> Response:
        return not_found_page()

    return app
