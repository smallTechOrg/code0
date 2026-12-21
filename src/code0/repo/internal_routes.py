"""``/internal/builds/{id}/repo-plan`` and ``…/repo-result`` for the worker (R3-E / R3-F). R3-B: empty router."""

from __future__ import annotations

from fastapi import APIRouter, FastAPI

router = APIRouter()


def start(app: FastAPI) -> None:
    """No lifespan work in R3-B."""


def stop(app: FastAPI) -> None:
    """No lifespan work in R3-B."""
