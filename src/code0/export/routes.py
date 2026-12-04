"""Export routes (slice 4E): ``POST /api/builds/{id}/export/github``,
``GET /api/builds/{id}/exports/{export_id}``, ``GET /api/builds/{id}/download.zip``.

Slice 4A stub: registered in ``main.SLICE_MODULES`` with no routes yet.
"""

from __future__ import annotations

from fastapi import APIRouter, FastAPI

router = APIRouter()


def start(app: FastAPI) -> None:
    """No lifespan work."""


def stop(app: FastAPI) -> None:
    """No lifespan work."""
