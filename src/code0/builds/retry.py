"""Hint & retry API (slice 3D: ``POST /api/builds/{id}/retry``; spec/api.md → "Phase 3",
spec/agent.md §4.7). 3A stub: an empty router, registered by ``code0.main``."""

from __future__ import annotations

from fastapi import APIRouter, FastAPI

router = APIRouter()


def start(app: FastAPI) -> None:
    """No lifespan work (the retry endpoint is request-only)."""


def stop(app: FastAPI) -> None:
    """No lifespan work."""
