"""Page rendering shared by the HTML routes and the error handlers (UI polish round 1, spec/ui.md).

- ``asset_version()`` — a short hash of the static files' contents. Recomputed only when a file's
  mtime/size changes, so a deploy or a local edit always yields a new version (a git sha would not see
  an uncommitted edit, and the package version does not change per deploy).
- ``render(name)`` — a static HTML shell with every ``/static/<file>`` link versioned
  (``/static/app.css?v=<version>``), so ``/static`` can be cached for a year when versioned.
- ``not_found_page()`` / ``error_page(status, message)`` — the styled HTML error pages; the message
  is escaped (never trusted HTML).
"""

from __future__ import annotations

import hashlib
import html
import re
import threading
from pathlib import Path

from fastapi.responses import HTMLResponse

STATIC_DIR = Path(__file__).resolve().parent / "static"
NO_STORE = {"Cache-Control": "no-store"}
STATIC_LINK_RE = re.compile(r'((?:src|href)=")/static/([^"?#]+)"')

_lock = threading.Lock()
_cache: dict[str, object] = {"key": None, "version": ""}


def _fingerprint() -> tuple:
    return tuple(sorted((p.name, p.stat().st_mtime_ns, p.stat().st_size)
                        for p in STATIC_DIR.iterdir() if p.is_file()))


def asset_version() -> str:
    """10 hex chars of sha256 over every static file (name + bytes), cached per fingerprint."""
    key = _fingerprint()
    with _lock:
        if _cache["key"] != key:
            digest = hashlib.sha256()
            for p in sorted(STATIC_DIR.iterdir()):
                if p.is_file():
                    digest.update(p.name.encode() + b"\0" + p.read_bytes() + b"\0")
            _cache["key"] = key
            _cache["version"] = digest.hexdigest()[:10]
        return str(_cache["version"])


def version_links(page: str, version: str | None = None) -> str:
    v = version or asset_version()
    return STATIC_LINK_RE.sub(lambda m: f'{m.group(1)}/static/{m.group(2)}?v={v}"', page)


def render(name: str) -> str:
    return version_links((STATIC_DIR / name).read_text(encoding="utf-8"))


def not_found_page() -> HTMLResponse:
    return HTMLResponse(render("notfound.html"), status_code=404, headers=NO_STORE)


ERROR_SHELL = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light">
<meta name="theme-color" content="#3b5bdb">
<title>code0</title>
<link rel="icon" href="/static/favicon.svg" type="image/svg+xml">
<link rel="stylesheet" href="/static/app.css">
</head>
<body>
<main class="message-page card" data-testid="error-page">
  <a href="/" class="logo">code0</a>
  <h1 data-testid="error-message">{message}</h1>
  <p><a href="/" class="btn btn-primary">Back to all builds</a></p>
</main>
</body>
</html>
"""


def error_page(status: int, message: str) -> HTMLResponse:
    body = version_links(ERROR_SHELL.replace("{message}", html.escape(message)))
    return HTMLResponse(body, status_code=status, headers=NO_STORE)


__all__ = ["STATIC_DIR", "NO_STORE", "asset_version", "version_links", "render", "not_found_page",
           "error_page"]
