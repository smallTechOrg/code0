"""Origin guard on the code0 service (Phase 5, B1; spec/api.md → "Origin guard", spec/architecture.md
→ "Demos on their own origin").

Pure ASGI, before routing. For paths under ``/api/`` and ``/internal/``, and for non-GET/HEAD ``/auth/``
requests, refuse with 403 ``forbidden`` "This request came from another site." (logged
``origin_refused``) when **any** of:

- ``Sec-Fetch-Site`` is ``cross-site`` or ``same-site`` (a demo on ``127.0.0.1:8002`` is *same-site*
  with code0 on ``127.0.0.1:8001`` — sites ignore ports — and is refused too);
- ``Origin`` is present and is not code0's own origin (``CODE0_PUBLIC_URL``, ``CODE0_INTERNAL_URL`` — the run.app
  origin — or the request's own scheme + host) — ``Origin: null`` included;
- the ``Referer``'s origin is the demos origin.

Allowed: no ``Sec-Fetch-*``/``Origin`` at all (the worker, the ask bridge, the demos service, Cloud
Scheduler, Zer0, curl), and ``Sec-Fetch-Site: same-origin`` / ``none`` (typed URL, bookmark, Slack link).
Pages (``/``, ``/b/<id>``, ``/login``, ``/settings``, ``GET /auth/zer0/callback``), ``/static/*``,
``/health`` and ``/mcp`` (own bearer) are not guarded.
"""

from __future__ import annotations

from fastapi.responses import JSONResponse

from code0.config import get_settings, url_origin
from code0.errors import envelope
from code0.logging import get_logger

log = get_logger("code0.origin_guard")

GUARDED_PREFIXES = ("/api/", "/internal/")
AUTH_PREFIX = "/auth/"
SAFE_AUTH_METHODS = ("GET", "HEAD")
REFUSED_FETCH_SITES = ("cross-site", "same-site")
MESSAGE = "This request came from another site."


def guarded(path: str, method: str) -> bool:
    if path.startswith(GUARDED_PREFIXES):
        return True
    return path.startswith(AUTH_PREFIX) and method.upper() not in SAFE_AUTH_METHODS


def _own_origin(scope, headers: dict[bytes, bytes]) -> str | None:
    host = headers.get(b"host", b"").decode("latin-1").strip()
    if not host:
        return None
    return url_origin(f"{scope.get('scheme', 'http')}://{host}")


def refusal_reason(scope) -> str | None:
    """Why this request must be refused (None = allowed). Only called for guarded paths."""
    headers: dict[bytes, bytes] = {}
    for name, value in scope.get("headers") or ():
        headers.setdefault(name.lower(), value)
    site = headers.get(b"sec-fetch-site", b"").decode("latin-1").strip().lower()
    if site in REFUSED_FETCH_SITES:
        return f"sec_fetch_site:{site}"
    settings = get_settings()
    origin_raw = headers.get(b"origin")
    if origin_raw is not None:
        origin = origin_raw.decode("latin-1").strip()
        normalised = url_origin(origin) if origin and origin.lower() != "null" else None
        allowed = {o for o in (url_origin(settings.public_url), url_origin(settings.effective_internal_url),
                               _own_origin(scope, headers)) if o}
        if normalised is None or normalised not in allowed:
            return "origin"
    referer = headers.get(b"referer")
    if referer:
        demos = url_origin(settings.effective_demos_url)
        if demos is not None and url_origin(referer.decode("latin-1")) == demos:
            return "referer"
    return None


class OriginGuardMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not guarded(scope.get("path", ""), scope.get("method", "GET")):
            await self.app(scope, receive, send)
            return
        reason = refusal_reason(scope)
        if reason is None:
            await self.app(scope, receive, send)
            return
        log.warning("origin_refused", extra={"path": scope.get("path"), "method": scope.get("method"),
                                             "reason": reason})
        response = JSONResponse(envelope("forbidden", MESSAGE), status_code=403)
        await response(scope, receive, send)
