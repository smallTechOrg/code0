"""Streaming reverse proxy for /apps/<id>/… (core reused from ontheroad/preview/proxy.py).

Request side: hop-by-hop headers dropped, code0 credentials dropped (``Authorization``,
``X-CSRF-Token``, every ``code0_*`` cookie), client-sent ``X-Forwarded-*``/``Forwarded`` replaced by
ours (``X-Forwarded-For/Proto/Host/Prefix``). The original ``Host`` is kept so the MVP's
``url_for`` builds public URLs. Path: see ``launcher.upstream_path`` (ASGI strips ``/apps/<id>``).

Response side (demos share code0's origin): hop-by-hop dropped; ``Set-Cookie`` scoped to
``/apps/<id>/`` (``Domain`` removed, ``code0_*`` names dropped); ``Location`` pointing at the upstream
or outside the base path rewritten under it; ``Clear-Site-Data`` and ``Service-Worker-Allowed``
dropped so a demo can neither wipe code0's cookies nor register a service worker above its prefix.
Bodies stream both ways (no buffering — SSE and large downloads work).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from urllib.parse import urlsplit, urlunsplit

import httpx
from fastapi import Request
from starlette.background import BackgroundTask
from starlette.responses import Response, StreamingResponse

from code0.demos import launcher

_HOP_BY_HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
               "proxy-connection", "te", "trailer", "trailers", "transfer-encoding", "upgrade"}
_REQUEST_STRIP = _HOP_BY_HOP | {"authorization", "x-csrf-token", "forwarded", "x-forwarded-for",
                                "x-forwarded-proto", "x-forwarded-host", "x-forwarded-prefix",
                                "x-forwarded-port", "x-real-ip"}
# date/server: uvicorn adds its own, so passing the MVP's would send each header twice.
_RESPONSE_STRIP = _HOP_BY_HOP | {"clear-site-data", "service-worker-allowed", "date", "server"}
CODE0_COOKIE_PREFIX = "code0_"


def strip_code0_cookies(cookie_header: str) -> str:
    """Drop every ``code0_*`` cookie from a Cookie header; keep the MVP's own."""
    parts = [p.strip() for p in cookie_header.split(";") if p.strip()]
    return "; ".join(p for p in parts if not p.split("=", 1)[0].strip().lower().startswith(CODE0_COOKIE_PREFIX))


def forward_headers(request_headers: list[tuple[str, str]], *, build_id: str, client_ip: str | None,
                    scheme: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    host = ""
    for name, value in request_headers:
        lname = name.lower()
        if lname == "host":
            host = value
        if lname in _REQUEST_STRIP:
            continue
        if lname == "cookie":
            value = strip_code0_cookies(value)
            if not value:
                continue
        out.append((lname, value))
    if client_ip:
        out.append(("x-forwarded-for", client_ip))
    out.append(("x-forwarded-proto", scheme))
    if host:
        out.append(("x-forwarded-host", host))
    out.append(("x-forwarded-prefix", launcher.base_path(build_id)))
    return out


def _under_base(path: str, build_id: str) -> str:
    base = launcher.base_path(build_id)
    if path == base or path.startswith(base + "/"):
        return path
    return base + (path if path.startswith("/") else "/" + path)


def rewrite_location(value: str, *, build_id: str, port: int) -> str:
    """Upstream-absolute → path-only; path-absolute outside the base → under it; else unchanged."""
    parts = urlsplit(value)
    if parts.scheme or parts.netloc:
        host = (parts.hostname or "").lower()
        if host in ("127.0.0.1", "localhost") and parts.port == port:
            return urlunsplit(("", "", _under_base(parts.path or "/", build_id), parts.query,
                               parts.fragment))
        return value  # external (or the public host, already correct)
    if value.startswith("/") and not value.startswith("//"):
        return urlunsplit(("", "", _under_base(parts.path, build_id), parts.query, parts.fragment))
    return value


def rewrite_set_cookie(value: str, *, build_id: str) -> str | None:
    """Scope a demo cookie to its base path; ``None`` drops it (code0's cookie names)."""
    segments = [s.strip() for s in value.split(";")]
    name = segments[0].split("=", 1)[0].strip()
    if not name or name.lower().startswith(CODE0_COOKIE_PREFIX):
        return None
    base = launcher.base_path(build_id)
    path = None
    attrs: list[str] = []
    for seg in segments[1:]:
        if not seg:
            continue
        key = seg.split("=", 1)[0].strip().lower()
        if key == "domain":
            continue
        if key == "path":
            path = seg.split("=", 1)[1].strip() if "=" in seg else ""
            continue
        attrs.append(seg)
    if not path or not path.startswith("/"):
        scoped = base + "/"
    elif path == base or path.startswith(base + "/"):
        scoped = path
    else:
        scoped = base + path  # the MVP's "/" is our "/apps/<id>/"
    return "; ".join([segments[0], *attrs, f"Path={scoped}"])


def response_headers(headers: httpx.Headers, *, build_id: str, port: int) -> list[tuple[bytes, bytes]]:
    out: list[tuple[bytes, bytes]] = []
    for name, value in headers.multi_items():
        lname = name.lower()
        if lname in _RESPONSE_STRIP:
            continue
        if lname == "set-cookie":
            value = rewrite_set_cookie(value, build_id=build_id)
            if value is None:
                continue
        elif lname in ("location", "content-location"):
            value = rewrite_location(value, build_id=build_id, port=port)
        out.append((lname.encode("latin-1"), value.encode("latin-1")))
    return out


def _client_ip(request: Request) -> str | None:
    return request.client.host if request.client else None


async def forward(request: Request, client: httpx.AsyncClient, *, build_id: str, port: int,
                  kind: str, rel_path: str) -> Response:
    """Proxy ``request`` to the MVP. Raises ``httpx.TransportError`` when it is unreachable."""
    raw_query = request.scope.get("query_string", b"").decode("latin-1")
    target = f"http://127.0.0.1:{port}{launcher.upstream_path(kind, build_id, rel_path)}"
    if raw_query:
        target += "?" + raw_query
    headers = forward_headers(request.headers.items(), build_id=build_id,
                              client_ip=_client_ip(request), scheme=request.url.scheme)
    has_body = "content-length" in request.headers or "transfer-encoding" in request.headers
    content = request.stream() if has_body else b""
    upstream_req = client.build_request(request.method, httpx.URL(target), headers=headers,
                                        content=content)
    upstream = await client.send(upstream_req, stream=True)

    async def body() -> AsyncIterator[bytes]:
        try:
            async for chunk in upstream.aiter_raw():
                yield chunk
        finally:
            await upstream.aclose()

    response = StreamingResponse(body(), status_code=upstream.status_code,
                                 background=BackgroundTask(upstream.aclose))
    response.raw_headers = response_headers(upstream.headers, build_id=build_id, port=port)
    return response
