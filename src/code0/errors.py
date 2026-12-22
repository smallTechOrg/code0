"""AppError + exception handlers → the error envelope (spec/architecture.md → Conventions).

``{"error": {"code": "<snake_case>", "message": "<plain English>", "detail": {}}}``. HTML routes
(browser navigation outside ``/api``/``/internal``) get a plain error page instead. Never a stack
trace in a response.
"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import HTMLResponse, JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from code0.logging import get_logger

log = get_logger("code0.errors")

STATUS_CODES: dict[str, int] = {
    "unauthenticated": 401,
    "forbidden": 403,
    "csrf": 403,
    "not_found": 404,
    "method_not_allowed": 405,
    "conflict": 409,
    "validation": 422,
    "payload_too_large": 413,
    "demo_starting": 503,
    "unavailable": 503,
    "internal": 500,
}

_HTTP_TO_CODE = {401: "unauthenticated", 403: "forbidden", 404: "not_found",
                 405: "method_not_allowed", 409: "conflict", 413: "payload_too_large", 422: "validation",
                 503: "unavailable"}


class AppError(Exception):
    def __init__(self, code: str, message: str, status: int | None = None,
                 detail: dict[str, Any] | None = None, headers: dict[str, str] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status or STATUS_CODES.get(code, 400)
        self.detail = detail or {}
        self.headers = headers


def unauthenticated(message: str = "Please sign in.") -> AppError:
    return AppError("unauthenticated", message)


def forbidden(message: str = "You don't have permission to do that.") -> AppError:
    return AppError("forbidden", message)


def not_found(message: str = "Not found.") -> AppError:
    return AppError("not_found", message)


def conflict(message: str, detail: dict[str, Any] | None = None) -> AppError:
    return AppError("conflict", message, detail=detail)


def validation(message: str, detail: dict[str, Any] | None = None) -> AppError:
    return AppError("validation", message, detail=detail)


def envelope(code: str, message: str, detail: dict[str, Any] | None = None) -> dict[str, Any]:
    return {"error": {"code": code, "message": message, "detail": detail or {}}}


def _wants_html(request: Request) -> bool:
    path = request.url.path
    if path.startswith(("/api/", "/internal/", "/healthz", "/health", "/apps/")):
        return False
    return "text/html" in request.headers.get("accept", "")


def error_page(status: int, message: str) -> HTMLResponse:
    """The styled HTML error page (spec/ui.md → States & errors); the message is escaped."""
    from code0.web.pages import error_page as styled  # lazy: the web package is a leaf

    return styled(status, message)


def not_found_page() -> HTMLResponse:
    from code0.web.pages import not_found_page as page

    return page()


def _respond(request: Request, status: int, code: str, message: str,
             detail: dict[str, Any] | None = None, headers: dict[str, str] | None = None):
    if _wants_html(request):
        return not_found_page() if status == 404 else error_page(status, message)
    return JSONResponse(envelope(code, message, detail), status_code=status, headers=headers)


def install_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(AppError)
    async def _app_error(request: Request, exc: AppError):
        return _respond(request, exc.status, exc.code, exc.message, exc.detail, exc.headers)

    @app.exception_handler(RequestValidationError)
    async def _validation(request: Request, exc: RequestValidationError):
        errors = [
            {"loc": [str(p) for p in e.get("loc", ())], "msg": e.get("msg", "")} for e in exc.errors()
        ]
        return _respond(request, 422, "validation", "Some fields are missing or invalid.",
                        {"errors": errors})

    @app.exception_handler(StarletteHTTPException)
    async def _http(request: Request, exc: StarletteHTTPException):
        code = _HTTP_TO_CODE.get(exc.status_code, "internal" if exc.status_code >= 500 else "validation")
        message = exc.detail if isinstance(exc.detail, str) else "Request failed."
        if exc.status_code == 404:
            message = "Not found."
        return _respond(request, exc.status_code, code, message, headers=getattr(exc, "headers", None))

    @app.exception_handler(Exception)
    async def _unhandled(request: Request, exc: Exception):
        log.error("unhandled_error", extra={"path": request.url.path}, exc_info=exc)
        return _respond(request, 500, "internal", "code0 hit an internal error.")
