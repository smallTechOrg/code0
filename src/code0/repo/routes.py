"""``POST /api/changes``, plan approve / revise, publish "Try again" (R3-E / R3-G). R3-B: empty router."""

from __future__ import annotations

from fastapi import APIRouter, FastAPI

router = APIRouter()


def start(app: FastAPI) -> None:
    """No lifespan work in R3-B."""


def stop(app: FastAPI) -> None:
    """No lifespan work in R3-B."""
