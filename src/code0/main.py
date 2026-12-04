"""App factory: logging, error envelope, request log, /healthz, every slice's router + lifespan hooks."""

from __future__ import annotations

import importlib
import inspect
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from code0 import __version__
from code0.claude.cli import claude_available
from code0.config import get_settings
from code0.db.engine import ping
from code0.errors import install_error_handlers
from code0.logging import RequestLoggingMiddleware, get_logger, setup_logging

log = get_logger("code0.main")

# Order matters for routing: the web pages (catch-all-free) last.
SLICE_MODULES = (
    "code0.auth.routes",
    "code0.intake.routes",
    "code0.builds.routes",
    "code0.builds.retry",      # Phase 3 (3D): POST /api/builds/{id}/retry
    "code0.notify.routes",     # Phase 3 (3B): prefs + notify toggle; start/stop run notify.loop
    "code0.demos.routes",
    "code0.web.routes",
)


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

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        started = []
        try:
            for module in modules:
                await _call_hook(getattr(module, "start", None), app)
                started.append(module)
            log.info("startup", extra={"env": settings.env, "port": settings.port,
                                       "version": __version__})
            yield
        finally:
            for module in reversed(started):
                try:
                    await _call_hook(getattr(module, "stop", None), app)
                except Exception:  # noqa: BLE001 — keep stopping the others
                    log.error("slice_stop_failed", extra={"module": module.__name__}, exc_info=True)

    app = FastAPI(title="code0", version=__version__, lifespan=lifespan, docs_url=None,
                  redoc_url=None, openapi_url=None)
    app.add_middleware(RequestLoggingMiddleware)
    install_error_handlers(app)
    if settings.session_secret_ephemeral:
        log.warning("session_secret_ephemeral",
                    extra={"hint": "set CODE0_SESSION_SECRET (>= 32 chars) to keep logins across restarts"})

    @app.get("/healthz")
    async def healthz():
        db_ok = await run_in_threadpool(ping)
        body = {"ok": db_ok, "db": "ok" if db_ok else "error", "claude_bin": claude_available()}
        return JSONResponse(body, status_code=200 if db_ok else 503)

    for module in modules:
        setup = getattr(module, "setup", None)
        if setup is not None:
            setup(app)
        app.include_router(module.router)
    return app


app = create_app()
