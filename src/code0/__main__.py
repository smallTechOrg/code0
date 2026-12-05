"""``uv run python -m code0`` → http://127.0.0.1:8001/ (``CODE0_HOST`` / ``CODE0_PORT``).

Phase 5 (B1/B2): locally (``CODE0_DEMOS_URL`` unset) the same process also serves the demos app
(``code0.demos.app``) on ``CODE0_HOST:CODE0_DEMOS_PORT`` (8002) — a different origin — with both
uvicorn servers in one event loop; ``CODE0_DEMOS_PORT=0`` = no demos server. ``python -m code0 demos``
is the cloud demos service's entrypoint (process role ``demos``; refuses ``CODE0_ENV=local``, where the
demos app needs the in-memory local token of the service process). 5D: in production it also refuses to
start without ``CODE0_INTERNAL_URL`` and ``CODE0_DEMOS_URL``, and asks code0 with an ID token from the
metadata server (``demos.source.MetadataIdTokenProvider``, via ``demos.app.default_source``).

``python -m code0 worker run <build_id>`` runs the build worker instead (same as
``python -m code0.worker run <build_id>``) — the one image's container entrypoint is
``python -m code0``: the Cloud Run service passes no args (server), the Cloud Run Job execution gets
``args=["worker", "run", <build_id>]`` from ``CloudRunJobRunner``.

Invalid configuration → one line ``refusing to start: <errors>`` on stderr and exit code 2 (no
traceback; values are never echoed — only variable names and rules). A server that cannot start
(e.g. its port is taken) → the others stop gracefully, one ``server_failed_to_start`` error line, exit 1.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import sys

import uvicorn
from pydantic import ValidationError

from code0.config import ConfigError, Settings, get_settings, set_process_role


def describe_config_error(error: Exception) -> str:
    if isinstance(error, ValidationError):
        parts = []
        for err in error.errors(include_url=False, include_input=False, include_context=False):
            loc = [str(p) for p in err.get("loc", ())]
            msg = str(err.get("msg", "invalid")).removeprefix("Value error, ")
            if loc:
                name = loc[0] if loc[0].isupper() else f"CODE0_{loc[0].upper()}"
                parts.append(f"{name}: {msg}")
            else:
                parts.append(msg)
        return "; ".join(parts) or "invalid configuration"
    return str(error) or "invalid configuration"


class _Server(uvicorn.Server):
    """A uvicorn server that leaves signal handling to ``serve_all`` (several servers, one loop)."""

    @contextlib.contextmanager
    def capture_signals(self):
        yield


def local_demos_port(settings: Settings) -> int | None:
    """The in-process demos server's port, or None (``CODE0_DEMOS_URL`` set, or port 0)."""
    if settings.demos_url or settings.demos_port == 0:
        return None
    return settings.demos_port


async def serve_all(configs: list[uvicorn.Config]) -> int:
    """Run every server in this loop; SIGINT/SIGTERM (or any server stopping) stops them all.

    The first signal (or a server stopping on its own) is a graceful stop — every app runs its
    lifespan shutdown and open connections are waited for. Only a second signal escalates to
    ``force_exit`` (uvicorn's own Ctrl-C-twice behaviour); a server finishing never force-exits
    the others (that would skip their lifespan shutdown and cancel it mid-way).

    Returns the process exit code: 0, or 1 when any server failed to start (e.g. its port is taken)
    — the caller exits with it *after* ``asyncio.run`` has finished, so nothing is cancelled.
    """
    servers = [_Server(c) for c in configs]
    signals_seen = 0

    def stop_all() -> None:
        for srv in servers:
            srv.should_exit = True

    def on_signal() -> None:
        nonlocal signals_seen
        signals_seen += 1
        if signals_seen > 1:
            for srv in servers:
                srv.force_exit = True
        stop_all()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError, RuntimeError, ValueError):
            loop.add_signal_handler(sig, on_signal)

    failed: list[_Server] = []

    async def run(srv: _Server) -> None:
        try:
            await srv.serve()
        except SystemExit:
            # uvicorn ``sys.exit(1)``s inside ``serve()`` when it cannot bind (or its app fails to
            # start). Left alone, that SystemExit escapes the event loop (it is not an Exception, so
            # ``gather(return_exceptions=True)`` never sees it) and ``asyncio.run`` cancels the other
            # server mid-startup → a CancelledError traceback and exit 3. Record it instead.
            failed.append(srv)
        finally:
            stop_all()   # one server down (or failed to bind) → gracefully stop the others

    results = await asyncio.gather(*(run(s) for s in servers), return_exceptions=True)
    for result in results:
        if isinstance(result, BaseException):
            raise result
    if not signals_seen:
        # A server that never started failed to start — unless a signal stopped it on purpose first.
        failed += [s for s in servers if not s.started and s not in failed]
    if failed:
        log = logging.getLogger("code0")
        for srv in failed:
            log.error("server_failed_to_start", extra={"host": srv.config.host, "port": srv.config.port})
        return 1
    return 0


def _config(app, settings: Settings, port: int, *, proxy_headers: bool = True) -> uvicorn.Config:
    return uvicorn.Config(app, host=settings.host, port=port, log_config=None, access_log=False,
                          proxy_headers=proxy_headers)


def demos_config(app, settings: Settings, port: int) -> uvicorn.Config:
    """The demos server's uvicorn config: ``proxy_headers=False`` (B1). uvicorn's ProxyHeadersMiddleware
    trusts 127.0.0.1 by default and would replace the peer with a client-supplied ``X-Forwarded-For`` —
    locally that forges the address the per-IP demo limits count. The demos app reads the peer itself
    (local) or the LAST ``X-Forwarded-For`` entry (Cloud Run): ``code0.demos.app.client_ip``."""
    return _config(app, settings, port, proxy_headers=False)


def demos_entry_missing(settings: Settings) -> list[str]:
    """(5D) What the production demos service (``python -m code0 demos``) lacks: it asks code0 at
    ``CODE0_INTERNAL_URL`` with a metadata-server ID token whose audience is that URL (the local
    ``http://127.0.0.1:<port>`` default would point at itself), and links demos under its own
    ``CODE0_DEMOS_URL``."""
    missing: list[str] = []
    if settings.env == "local":      # refused by the config already (process role ``demos``)
        return missing
    if not settings.internal_url:
        missing.append("CODE0_INTERNAL_URL")
    if not settings.demos_url:
        missing.append("CODE0_DEMOS_URL")
    return missing


def _settings_or_exit() -> Settings:
    try:
        return get_settings()
    except (ValidationError, ConfigError) as e:
        print(f"refusing to start: {describe_config_error(e)}", file=sys.stderr)
        raise SystemExit(2) from None


def main(argv: list[str] | None = None) -> None:
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] == "worker":
        from code0.worker.__main__ import main as worker_main

        raise SystemExit(worker_main(argv[1:]))
    if argv and argv[0] == "demos" and len(argv) == 1:
        set_process_role("demos")
        settings = _settings_or_exit()   # refuses CODE0_ENV=local
        missing = demos_entry_missing(settings)
        if missing:
            print(f"refusing to start: the demos service needs {' and '.join(missing)} (code0's URL, "
                  "the ID-token audience; and its own public URL)", file=sys.stderr)
            raise SystemExit(2)
        from code0.demos.app import create_demos_app

        code = asyncio.run(serve_all([demos_config(create_demos_app(), settings, settings.port)]))
        if code:
            raise SystemExit(code)
        return
    if argv:
        print("usage: python -m code0 [worker run <build_id> | demos]", file=sys.stderr)
        raise SystemExit(2)
    settings = _settings_or_exit()
    configs = [_config("code0.main:app", settings, settings.port)]
    demos_port = local_demos_port(settings)
    if demos_port is not None:
        from code0.demos.app import create_demos_app

        configs.append(demos_config(create_demos_app(), settings, demos_port))
    code = asyncio.run(serve_all(configs))
    if code:
        raise SystemExit(code)


if __name__ == "__main__":
    main()
