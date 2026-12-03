"""``uv run python -m code0`` → http://127.0.0.1:8001/ (``CODE0_HOST`` / ``CODE0_PORT``)."""

from __future__ import annotations

import uvicorn

from code0.config import get_settings


def main() -> None:
    settings = get_settings()
    uvicorn.run("code0.main:app", host=settings.host, port=settings.port, log_config=None,
                access_log=False, proxy_headers=True)


if __name__ == "__main__":
    main()
