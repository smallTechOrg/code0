"""Routes for slice 1D — builds API, SSE, answers, cancel, Claude status, /internal bridge endpoints.

S0 stub: an empty router plus no-op lifespan hooks. code0.main.create_app includes router,
calls the optional setup(app) once at app creation (for mounts such as StaticFiles), and
start(app) / stop(app) (sync or async) from the lifespan. The owning slice replaces this.
"""

from __future__ import annotations

from fastapi import APIRouter, FastAPI

router = APIRouter()


def start(app: FastAPI) -> None:
    """Start this slice's background work (no-op in the scaffold)."""


def stop(app: FastAPI) -> None:
    """Stop this slice's background work (no-op in the scaffold)."""
