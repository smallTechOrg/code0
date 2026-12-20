"""Structured JSON logging to stdout + request logging middleware.

Ported from the old ``ontheroad/logging.py`` (minus the request_errors audit). Every line is one
JSON object with ``ts``, ``level``, ``event`` plus fields. Never log tokens, cookies, prompts or
raw stream lines.
"""

from __future__ import annotations

import contextvars
import json
import logging
import re
import secrets
import sys
import time

REQUEST_ID_HEADER = "X-Request-Id"
TRACE_HEADER = "X-Cloud-Trace-Context"
_REQUEST_ID_RE = re.compile(r"[A-Za-z0-9._:-]{1,64}")
_TRACE_ID_RE = re.compile(r"[0-9a-fA-F]{1,64}")

# L6: set per request by ``RequestLoggingMiddleware``; ``JsonFormatter`` adds it to every line. Work
# started from a request on another thread copies the context (``contextvars.copy_context().run``).
request_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar("code0_request_id",
                                                                           default=None)
trace_var: contextvars.ContextVar[str | None] = contextvars.ContextVar("code0_trace", default=None)


def clean_request_id(value: str | None) -> str:
    """A valid incoming ``X-Request-Id`` (1–64 of ``[A-Za-z0-9._:-]``) is kept; anything else is
    replaced by 16 random hex chars."""
    if value and _REQUEST_ID_RE.fullmatch(value):
        return value
    return secrets.token_hex(8)


def trace_field(header: str | None, project: str | None) -> str | None:
    """``X-Cloud-Trace-Context: TRACE/SPAN;o=1`` → ``projects/<project>/traces/<trace>``."""
    if not header or not project:
        return None
    trace = header.split("/", 1)[0].strip()
    if not _TRACE_ID_RE.fullmatch(trace):
        return None
    return f"projects/{project}/traces/{trace}"

_RESERVED = set(logging.LogRecord("", 0, "", 0, "", (), None).__dict__.keys()) | {
    "message",
    "asctime",
    "taskName",
    "color_message",
}


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        line: dict = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(record.created))
            + f".{int(record.msecs):03d}Z",
            "level": record.levelname.lower(),
            "event": record.getMessage(),
            "logger": record.name,
        }
        rid = request_id_var.get()
        if rid:
            line["request_id"] = rid
        trace = trace_var.get()
        if trace:
            line["logging.googleapis.com/trace"] = trace
        for key, value in record.__dict__.items():
            if key not in _RESERVED:
                line[key] = value
        if record.exc_info:
            line["error"] = self.formatException(record.exc_info)
        return json.dumps(line, default=str)


def setup_logging(level: int | str = logging.INFO, stream=None) -> None:
    handler = logging.StreamHandler(stream or sys.stdout)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level if isinstance(level, int) else level.upper())
    for noisy in ("uvicorn.access",):
        logging.getLogger(noisy).disabled = True


def get_logger(name: str) -> logging.Logger:
    return logging.getLogger(name)


class RequestLoggingMiddleware:
    """Pure-ASGI middleware emitting one JSON ``request`` line per HTTP request."""

    def __init__(self, app, logger: logging.Logger | None = None):
        self.app = app
        self.log = logger or get_logger("code0.request")

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        start = time.perf_counter()
        status_holder = {"status": 0}
        raw = {k.lower(): v for k, v in scope.get("headers", [])}
        request_id = clean_request_id(raw.get(b"x-request-id", b"").decode("latin-1") or None)
        project = None
        if raw.get(b"x-cloud-trace-context"):
            try:
                from code0.config import get_settings
                project = get_settings().gcp_project
            except Exception:  # noqa: BLE001 — logging never breaks a request
                project = None
        trace = trace_field(raw.get(b"x-cloud-trace-context", b"").decode("latin-1") or None, project)
        rid_token = request_id_var.set(request_id)
        trace_token = trace_var.set(trace)

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                status_holder["status"] = message["status"]
                message = {**message, "headers": [
                    *(h for h in message.get("headers", []) if h[0].lower() != b"x-request-id"),
                    (b"x-request-id", request_id.encode("latin-1"))]}
            await send(message)

        exc: BaseException | None = None
        try:
            await self.app(scope, receive, send_wrapper)
        except BaseException as e:  # noqa: BLE001 — logged then re-raised
            exc = e
            raise
        finally:
            status = status_holder["status"]
            if exc is not None and status < 500:
                status = 500
            self.log.info(
                "request",
                extra={
                    "method": scope.get("method", ""),
                    "path": scope.get("path", ""),
                    "status": status,
                    "latency_ms": round((time.perf_counter() - start) * 1000, 2),
                },
            )
            request_id_var.reset(rid_token)
            trace_var.reset(trace_token)
