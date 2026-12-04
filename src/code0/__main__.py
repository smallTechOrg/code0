"""``uv run python -m code0`` → http://127.0.0.1:8001/ (``CODE0_HOST`` / ``CODE0_PORT``).

``python -m code0 worker run <build_id>`` runs the build worker instead (same as
``python -m code0.worker run <build_id>``) — the one image's container entrypoint is
``python -m code0``: the Cloud Run service passes no args (server), the Cloud Run Job execution gets
``args=["worker", "run", <build_id>]`` from ``CloudRunJobRunner``.

Invalid configuration → one line ``refusing to start: <errors>`` on stderr and exit code 2 (no
traceback; values are never echoed — only variable names and rules).
"""

from __future__ import annotations

import sys

import uvicorn
from pydantic import ValidationError

from code0.config import ConfigError, get_settings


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


def main(argv: list[str] | None = None) -> None:
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] == "worker":
        from code0.worker.__main__ import main as worker_main

        raise SystemExit(worker_main(argv[1:]))
    if argv:
        print("usage: python -m code0 [worker run <build_id>]", file=sys.stderr)
        raise SystemExit(2)
    try:
        settings = get_settings()
    except (ValidationError, ConfigError) as e:
        print(f"refusing to start: {describe_config_error(e)}", file=sys.stderr)
        raise SystemExit(2) from None
    uvicorn.run("code0.main:app", host=settings.host, port=settings.port, log_config=None,
                access_log=False, proxy_headers=True)


if __name__ == "__main__":
    main()
