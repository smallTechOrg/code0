"""``/mcp`` for Zer0 (slice 4F; spec/architecture.md → "Zer0 MCP surface", spec/api.md → "Zer0 MCP surface").

- ``mount(app)`` adds ``/mcp`` only when ``CODE0_MCP_TOKEN`` is set; unset → nothing is mounted and
  ``/mcp`` answers the usual 404 ``not_found``.
- ``McpGate`` (pure ASGI, in front of the SDK): ``Authorization: Bearer <CODE0_MCP_TOKEN>`` compared in
  constant time — wrong or missing → HTTP 401 ``unauthenticated`` before any MCP processing (logged as
  ``event=auth`` ``decision=bad_bearer``, never the value). A body over ``MAX_MCP_BODY_BYTES``
  (declared ``Content-Length``) → 413 ``payload_too_large`` without reading it; a chunked body is
  capped at the same size by the SDK's own limit. (``/mcp`` is outside ``main.BODY_CAP_PREFIXES``,
  so the cap lives here.)
- Behind it, the ``mcp`` SDK's ``StreamableHTTPSessionManager`` in stateless, JSON-response mode (what
  Zer0's ``McpClient`` speaks), serving the ``MCPServer`` from ``tools.build_mcp_server``. The tools
  read the raw ``X-Zer0-Identity`` header from the request context (``ctx.headers``). DNS-rebinding
  protection is off: the endpoint is reached by Zer0 on code0's public host and is bearer-protected.
- The session manager runs on its own background task (``McpRuntime``), started by the lifespan hook
  ``start(app)`` — or lazily by the first request when the app runs without a lifespan — and stopped
  by ``stop(app)``.
"""

from __future__ import annotations

import asyncio
import hmac

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from starlette.routing import Route

from code0.config import get_settings
from code0.errors import envelope
from code0.logging import get_logger

from .tools import ToolEnv, build_mcp_server

log = get_logger("code0.zer0")

MCP_PATH = "/mcp"
MAX_MCP_BODY_BYTES = 256 * 1024   # a tools/call with a 4000-char idea is a few KB
UNAUTHORIZED = "code0's MCP endpoint needs Zer0's bearer token."
TOO_LARGE = "That request is too large."


class McpRuntime:
    """The ``MCPServer`` and its session manager, run on a background task of the serving loop."""

    def __init__(self, app: FastAPI | None) -> None:
        self.env = ToolEnv(app)
        self.server = build_mcp_server(self.env)
        self.manager = None
        self._task: asyncio.Task | None = None
        self._ready: asyncio.Event | None = None
        self._stop: asyncio.Event | None = None
        self._lock = asyncio.Lock()

    def _new_manager(self):
        from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
        from mcp.server.transport_security import TransportSecuritySettings

        return StreamableHTTPSessionManager(
            app=self.server._lowlevel_server,  # noqa: SLF001 — what MCPServer.streamable_http_app uses
            json_response=True, stateless=True,
            security_settings=TransportSecuritySettings(enable_dns_rebinding_protection=False),
            max_request_body_size=MAX_MCP_BODY_BYTES)

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done() and self._ready is not None \
            and self._ready.is_set()

    async def ensure_started(self) -> None:
        if self.running:
            return
        async with self._lock:
            if self.running:
                return
            self.manager = self._new_manager()       # a manager runs once; a restart needs a new one
            self._ready, self._stop = asyncio.Event(), asyncio.Event()
            manager, ready, stop = self.manager, self._ready, self._stop

            async def run() -> None:
                async with manager.run():
                    ready.set()
                    await stop.wait()

            self._task = asyncio.create_task(run(), name="code0-mcp-session-manager")
            waiter = asyncio.ensure_future(ready.wait())
            done, _ = await asyncio.wait({waiter, self._task}, return_when=asyncio.FIRST_COMPLETED)
            if waiter not in done:
                waiter.cancel()
                self._task.result()        # re-raise why the manager could not start
            log.info("mcp_started", extra={"path": MCP_PATH})

    async def stop(self) -> None:
        task, stop = self._task, self._stop
        self._task = None
        if task is None:
            return
        if stop is not None:
            stop.set()
        try:
            await asyncio.wait_for(task, timeout=10)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            task.cancel()
        except Exception:  # noqa: BLE001
            log.warning("mcp_stop_failed", exc_info=True)


async def _send_json(send, status: int, body: dict, headers: dict[str, str] | None = None) -> None:
    resp = JSONResponse(body, status_code=status, headers=headers)
    await send({"type": "http.response.start", "status": status, "headers": resp.raw_headers})
    await send({"type": "http.response.body", "body": resp.body})


def bearer_ok(header_value: str | None, expected: str) -> bool:
    """``Bearer <token>`` equal to ``expected`` — constant time, whatever the input."""
    scheme, _, value = (header_value or "").partition(" ")
    presented = value.strip() if scheme.lower() == "bearer" else ""
    # compare_digest on bytes of possibly different lengths is still constant-time w.r.t. contents
    return hmac.compare_digest(presented.encode("utf-8"), expected.encode("utf-8")) and bool(presented)


class McpGate:
    """Pure-ASGI front of ``/mcp``: service bearer, body cap, then the SDK."""

    def __init__(self, runtime: McpRuntime) -> None:
        self.runtime = runtime

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            return
        token = get_settings().mcp_token
        if token is None:   # switched off after mount (tests): same as never mounted
            await _send_json(send, 404, envelope("not_found", "Not found."))
            return
        headers = {k.lower(): v for k, v in (scope.get("headers") or ())}
        auth = headers.get(b"authorization")
        if not bearer_ok(auth.decode("latin-1") if auth is not None else None,
                         token.get_secret_value()):
            log.info("auth", extra={"sub": None, "tenant": None, "tool": None,
                                    "decision": "bad_bearer" if auth else "no_bearer"})
            await _send_json(send, 401, envelope("unauthenticated", UNAUTHORIZED),
                             headers={"WWW-Authenticate": "Bearer"})
            return
        declared = headers.get(b"content-length")
        if declared is not None:
            try:
                size = int(declared)
            except ValueError:
                size = -1
            if size > MAX_MCP_BODY_BYTES:
                await _send_json(send, 413, envelope("payload_too_large", TOO_LARGE,
                                                     {"max_bytes": MAX_MCP_BODY_BYTES}),
                                 headers={"connection": "close"})
                return
        await self.runtime.ensure_started()
        await self.runtime.manager.handle_request(scope, receive, send)


def mount(app: FastAPI) -> None:
    """Mount ``/mcp`` when ``CODE0_MCP_TOKEN`` is set; otherwise ``/mcp`` stays 404."""
    if not get_settings().mcp_enabled:
        return
    runtime = McpRuntime(app)
    app.state.zer0_mcp = runtime
    app.router.routes.append(Route(MCP_PATH, McpGate(runtime), include_in_schema=False))


async def start(app: FastAPI) -> None:
    """Lifespan hook: run the MCP session manager (when mounted)."""
    runtime = getattr(app.state, "zer0_mcp", None)
    if runtime is not None:
        await runtime.ensure_started()


async def stop(app: FastAPI) -> None:
    runtime = getattr(app.state, "zer0_mcp", None)
    if runtime is not None:
        await runtime.stop()


__all__ = ["mount", "start", "stop", "McpGate", "McpRuntime", "bearer_ok", "MCP_PATH",
           "MAX_MCP_BODY_BYTES"]
