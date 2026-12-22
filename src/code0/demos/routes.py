"""``/apps/*`` on code0's own origin (Phase 5, B1/B2; spec/api.md → "Demos").

The service never serves demo content and starts no ``DemoManager``, reaper or demo process in any
environment: ANY ``/apps/{id}`` and ``/apps/{id}/{path}`` answers **307** to the same path and query on
the demos origin (``CODE0_DEMOS_URL``; locally the in-process demos server on ``CODE0_DEMOS_PORT``), so
links already pasted into Slack keep working. An invalid id gets the plain 404 page. The demos
themselves are served by ``code0.demos.app``.
"""

from __future__ import annotations

from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse, Response

from code0.demos import launcher, urls
from code0.demos.app import NO_DEMO, error_page
from code0.demos.urls import upstream_rel  # noqa: F401 — re-exported (older imports)

router = APIRouter(tags=["demos"])
_METHODS = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]


def _redirect(request: Request, build_id: str, rel: str) -> Response:
    if not launcher.valid_build_id(build_id):
        return error_page(404, NO_DEMO)
    return RedirectResponse(urls.redirect_url(build_id, rel, request.url.query), status_code=307)


@router.api_route("/apps/{build_id}", methods=_METHODS, include_in_schema=False)
async def demo_redirect(request: Request, build_id: str) -> Response:
    return _redirect(request, build_id, "/")


@router.api_route("/apps/{build_id}/{path:path}", methods=_METHODS, include_in_schema=False)
async def demo_moved(request: Request, build_id: str, path: str) -> Response:
    return _redirect(request, build_id, urls.upstream_rel(request.scope.get("raw_path"), build_id, path))


def start(app) -> None:
    """Nothing to start: the service runs no demo manager, reaper or demo process (Phase 5)."""
    return None


def stop(app) -> None:
    return None
