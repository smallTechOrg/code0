"""App factory: logging, error envelope, request log, /healthz, every slice's router + lifespan hooks."""

from __future__ import annotations

import importlib
import inspect
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from code0 import __version__
from code0.builds.tick import NudgeMiddleware
from code0.canonical_host import CanonicalHostMiddleware
from code0.claude.cli import claude_available
from code0.config import get_settings
from code0.db.engine import ping
from code0.errors import envelope, install_error_handlers
from code0.logging import RequestLoggingMiddleware, get_logger, setup_logging
from code0.origin_guard import OriginGuardMiddleware

log = get_logger("code0.main")

# Order matters for routing: the web pages (catch-all-free) last.
SLICE_MODULES = (
    "code0.auth.routes",
    "code0.intake.routes",
    "code0.builds.routes",
    "code0.builds.retry",      # Phase 3 (3D): POST /api/builds/{id}/retry
    "code0.notify.routes",     # Phase 3 (3B): prefs + notify toggle; start/stop run notify.loop
    "code0.builds.iterate",    # Phase 4 (4A stub → 4D): POST /api/builds/{id}/iterate
    "code0.export.routes",     # Phase 4 (4A stub → 4E): GitHub export + download.zip
    "code0.github.routes",     # Round 2 R3 (R3-B stub → R3-C): /api/github/*
    "code0.repo.routes",       # Round 2 R3 (R3-B stub → R3-E/G): /api/changes, plan approve/revise, publish
    "code0.repo.internal_routes",   # Round 2 R3 (R3-B stub → R3-E/F): /internal/builds/{id}/repo-plan, repo-result
    "code0.asks.internal_routes",   # Round 2 R4 (R4-D): /internal/asks/{id}/claim, answer
    "code0.repo.shots",        # Round 2 R3 (R3-B stub → R3-G): public /shots/… (outside the /api origin guard)
    "code0.tenants.routes",    # Phase 4 (4A stub → 4C): /api/tenant/claude (admin)
    "code0.demos.routes",
    "code0.demos.internal_routes",  # Phase 5 (5A stub → 5B): GET /internal/demos/{id}
    "code0.builds.tick",            # Phase 5 (5A stub → 5E): POST /internal/tick
    "code0.web.routes",
)

# ASGI sub-apps mounted (not routers): each module has ``mount(app)`` and optional ``start``/``stop``
# lifespan hooks, run after the slice modules' (stopped before them).
MOUNT_MODULES = (
    "code0.zer0.server",       # Phase 4 (4A no-op stub → 4F): /mcp for Zer0; unset token → 404
)

# ---- request body cap ---------------------------------------------------------------------------

MAX_BODY_BYTES = 1024 * 1024    # 1 MiB: every JSON body code0 accepts is a few KB at most
# Capped: the JSON API, auth and the worker bridge. Not capped: ``/apps/`` (the demo proxy forwards a
# demo app's own requests, which may legitimately upload more) and the HTML pages (GET only).
BODY_CAP_PREFIXES = ("/api/", "/auth/", "/internal/")
# Phase 4 (4B): the worker's storage blob route carries multi-MB log chunks and checkpoint bundles
# (HMAC-signed, short-lived URLs; streamed to disk by storage/grants.py) — not capped.
BODY_CAP_EXEMPT_PREFIXES = ("/internal/blob/",)
BODY_TOO_LARGE_MESSAGE = "That request is too large."


class BodySizeLimitMiddleware:
    """Pure-ASGI cap on request bodies under ``BODY_CAP_PREFIXES``.

    ``Content-Length`` above the cap → 413 ``payload_too_large`` (the standard error envelope) without
    reading the body. A body without a usable ``Content-Length`` (chunked) is read here, at most
    ``max_bytes + 1`` bytes, then replayed to the app; past the cap → the same 413."""

    def __init__(self, app, max_bytes: int = MAX_BODY_BYTES,
                 prefixes: tuple[str, ...] = BODY_CAP_PREFIXES,
                 exempt: tuple[str, ...] = BODY_CAP_EXEMPT_PREFIXES):
        self.app = app
        self.max_bytes = max_bytes
        self.prefixes = prefixes
        self.exempt = exempt

    async def _reject(self, send, declared: int | None) -> None:
        detail = {"max_bytes": self.max_bytes}
        if declared is not None:
            detail["content_length"] = declared
        body = JSONResponse(envelope("payload_too_large", BODY_TOO_LARGE_MESSAGE, detail),
                            status_code=413, headers={"connection": "close"})
        await send({"type": "http.response.start", "status": 413, "headers": body.raw_headers})
        await send({"type": "http.response.body", "body": body.body})

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "") if scope["type"] == "http" else ""
        if not path.startswith(self.prefixes) or path.startswith(self.exempt):
            await self.app(scope, receive, send)
            return
        declared: int | None = None
        for name, value in scope.get("headers") or ():
            if name == b"content-length":
                try:
                    declared = int(value)
                except ValueError:
                    declared = None
                break
        if declared is not None and declared >= 0:
            if declared > self.max_bytes:
                await self._reject(send, declared)
                return
            await self.app(scope, receive, send)   # the server enforces a declared length
            return
        # No usable Content-Length (chunked or absent): buffer up to the cap, then replay.
        chunks: list[bytes] = []
        size = 0
        while True:
            message = await receive()
            if message["type"] != "http.request":
                chunks = []
                replay = [message]
                break
            chunk = message.get("body", b"")
            size += len(chunk)
            if size > self.max_bytes:
                await self._reject(send, None)
                return
            chunks.append(chunk)
            if not message.get("more_body", False):
                replay = [{"type": "http.request", "body": b"".join(chunks), "more_body": False}]
                break

        async def replay_receive():
            if replay:
                return replay.pop(0)
            return await receive()

        await self.app(scope, replay_receive, send)


async def _call_hook(hook, app: FastAPI) -> None:
    if hook is None:
        return
    result = hook(app)
    if inspect.isawaitable(result):
        await result


def create_app() -> FastAPI:
    settings = get_settings()  # raises ConfigError (refuses to start) on invalid config
    setup_logging(settings.log_level)
    modules = [importlib.import_module(name) for name in SLICE_MODULES]
    mounts = [importlib.import_module(name) for name in MOUNT_MODULES]

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        started = []
        try:
            for module in (*modules, *mounts):
                await _call_hook(getattr(module, "start", None), app)
                started.append(module)
            log.info("startup", extra={"env": settings.env, "port": settings.port,
                                       "version": __version__,
                                       "background_loops": "in_process" if settings.in_process_loops
                                       else "requests_only"})
            yield
        finally:
            for module in reversed(started):
                try:
                    await _call_hook(getattr(module, "stop", None), app)
                except Exception:  # noqa: BLE001 — keep stopping the others
                    log.error("slice_stop_failed", extra={"module": module.__name__}, exc_info=True)

    app = FastAPI(title="code0", version=__version__, lifespan=lifespan, docs_url=None,
                  redoc_url=None, openapi_url=None)
    # Outermost last. Request log → canonical host → origin guard → nudge → body cap → app: the request log records
    # the guard's 403s and the cap's 413s; a refused cross-site request never nudges the tick.
    app.add_middleware(BodySizeLimitMiddleware)    # inner: the request log records its 413s
    app.add_middleware(NudgeMiddleware)            # Phase 5 (5A stub → 5E)
    app.add_middleware(OriginGuardMiddleware)      # Phase 5 (5A stub → 5B)
    app.add_middleware(CanonicalHostMiddleware)    # R1-D: production page GET/HEAD on another host → 302
    app.add_middleware(RequestLoggingMiddleware)
    install_error_handlers(app)
    if settings.session_secret_ephemeral:
        log.warning("session_secret_ephemeral",
                    extra={"hint": "set CODE0_SESSION_SECRET (>= 32 chars) to keep logins across restarts"})

    # Cloud Run's front end reserves /healthz (it answers 404 itself and never forwards it), so the
    # deployed service is probed on /health; /healthz stays for local runs and existing scripts.
    @app.get("/health")
    @app.get("/healthz")
    async def healthz():
        db_ok = await run_in_threadpool(ping)
        body = {"ok": db_ok, "db": "ok" if db_ok else "error", "claude_bin": claude_available(),
                "status": "ok" if db_ok else "error", "version": get_settings().version}
        return JSONResponse(body, status_code=200 if db_ok else 503)

    for module in modules:
        setup = getattr(module, "setup", None)
        if setup is not None:
            setup(app)
        app.include_router(module.router)
    for module in mounts:
        module.mount(app)
    return app


app = create_app()
