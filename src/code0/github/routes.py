"""``/api/github/*`` (R3-C). R3-B: the router exists and is empty."""

from __future__ import annotations

from fastapi import APIRouter, FastAPI

router = APIRouter()


def start(app: FastAPI) -> None:
    """No lifespan work in R3-B."""


def stop(app: FastAPI) -> None:
    """No lifespan work in R3-B."""
