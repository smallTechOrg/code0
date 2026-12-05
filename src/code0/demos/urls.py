"""Demo URLs (Phase 5, B1; spec/architecture.md → "Demos on their own origin" → "Demo URLs").

``demo_url(build_id)`` = ``<effective CODE0_DEMOS_URL>/apps/<id>/`` is the only place a demo URL is made
(BuildSummary/BuildDetail, notifications, MCP tools). Demo URLs are **absolute** on the demos origin;
the ``demo_ready`` event's stored ``detail.url`` stays the path ``/apps/<id>/`` (history).

DB-free: imported by the demos app.
"""

from __future__ import annotations

from urllib.parse import quote

from code0.config import Settings, get_settings, url_origin


def base_path(build_id: str) -> str:
    return f"/apps/{build_id}"


def demos_base(settings: Settings | None = None) -> str:
    """The demos origin's base URL, no trailing slash."""
    return (settings or get_settings()).effective_demos_url


def demos_origin(settings: Settings | None = None) -> str | None:
    """``scheme://host[:port]`` of the demos origin (normalised as ``config.url_origin``)."""
    return url_origin(demos_base(settings))


def demo_url(build_id: str, settings: Settings | None = None) -> str:
    """``<demos origin>/apps/<build_id>/`` — absolute."""
    return f"{demos_base(settings)}{base_path(build_id)}/"


def upstream_rel(raw_path: bytes | None, build_id: str, path: str) -> str:
    """The MVP-relative path (still percent-encoded as the browser sent it) after ``/apps/<id>``.

    The raw path is used only when it really starts with the literal prefix; an encoded prefix
    (``/apps/b%5Fx/…``) would make a decoded-length cut land mid-path, so then the matched (decoded)
    ``path`` param is re-encoded instead."""
    prefix = base_path(build_id) + "/"
    raw = raw_path.decode("latin-1") if raw_path else ""
    if raw.startswith(prefix):
        return raw[len(prefix) - 1:]
    return "/" + quote(path, safe="/:@!$&'()*+,;=-._~")


def redirect_url(build_id: str, rel: str, query: str = "", settings: Settings | None = None) -> str:
    """Where ``/apps/<id><rel>?<query>`` on code0's origin redirects: the same path and query on the
    demos origin (``rel`` starts with ``/``)."""
    url = f"{demos_base(settings)}{base_path(build_id)}{rel}"
    return f"{url}?{query}" if query else url
