"""Public, unguessable ``/shots/<id>/<key>/<name>`` screenshot URLs (R3-G). Not under ``/api/``: no session and
no origin guard. R3-B: empty router."""

from __future__ import annotations

from fastapi import APIRouter, FastAPI

router = APIRouter()


def start(app: FastAPI) -> None:
    """No lifespan work in R3-B."""


def stop(app: FastAPI) -> None:
    """No lifespan work in R3-B."""
