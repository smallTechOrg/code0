"""Canonical host for pages (Round 2 R1, slice R1-D; spec/architecture.md → "Custom domain and canonical
host", spec/api.md → "Canonical host").

Pure ASGI, between the request log and the origin guard, **production only**. A ``GET``/``HEAD`` whose
``Host`` (lower-cased, port ignored) differs from ``CODE0_PUBLIC_URL``'s host, and whose path is not one a
machine calls, gets **302** to ``CODE0_PUBLIC_URL`` + the raw path + the query (``Cache-Control: no-store``;
302 so nothing is cached permanently and the domain can be rolled back). Everything else passes untouched,
so the worker, the ask bridge, Cloud Scheduler, the demos service and Zer0 keep working on the run.app host;
``/auth/zer0/callback`` is exempt so a sign-in begun there before the switch finishes there.
"""

from __future__ import annotations

from urllib.parse import urlsplit

from code0.config import get_settings
from code0.logging import get_logger

log = get_logger("code0.canonical_host")

REDIRECT_METHODS = ("GET", "HEAD")
EXEMPT_PREFIXES = ("/api/", "/internal/", "/static/", "/apps/")
EXEMPT_EXACT = ("/mcp", "/health", "/healthz", "/favicon.ico", "/auth/zer0/callback")


def exempt(path: str) -> bool:
    if path.startswith(EXEMPT_PREFIXES) or path in EXEMPT_EXACT:
        return True
    return path.startswith("/mcp/")


def _host_only(host: str) -> str:
    """Lower-cased hostname of a ``Host`` header value, port ignored (IPv6 literals kept)."""
    host = host.strip().lower()
    if host.startswith("["):
        end = host.find("]")
        return host[: end + 1] if end != -1 else host
    return host.split(":", 1)[0]


class CanonicalHostMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("method", "GET").upper() not in REDIRECT_METHODS:
            await self.app(scope, receive, send)
            return
        settings = get_settings()
        path = scope.get("path", "")
        if settings.is_local or exempt(path):
            await self.app(scope, receive, send)
            return
        canonical = urlsplit(settings.public_url.strip())
        wanted = (canonical.hostname or "").lower()
        host = ""
        for name, value in scope.get("headers") or ():
            if name.lower() == b"host":
                host = _host_only(value.decode("latin-1"))
                break
        if not wanted or not host or host == wanted:
            await self.app(scope, receive, send)
            return
        raw_path = scope.get("raw_path")
        target_path = raw_path.decode("latin-1") if raw_path else path
        query = scope.get("query_string", b"").decode("latin-1")
        location = settings.public_url.strip().rstrip("/") + target_path + (f"?{query}" if query else "")
        log.info("canonical_redirect", extra={"host": host, "path": path})
        await send({"type": "http.response.start", "status": 302,
                    "headers": [(b"location", location.encode("latin-1")),
                                (b"cache-control", b"no-store"), (b"content-length", b"0")]})
        await send({"type": "http.response.body", "body": b""})
