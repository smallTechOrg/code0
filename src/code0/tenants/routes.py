"""Tenant settings routes (slice 4C): ``GET/PUT/DELETE /api/tenant/claude``,
``POST /api/tenant/claude/check`` (admin).

Slice 4A stub: registered in ``main.SLICE_MODULES`` with no routes yet.
"""

from __future__ import annotations

from fastapi import APIRouter, FastAPI

router = APIRouter()


def start(app: FastAPI) -> None:
    """No lifespan work."""


def stop(app: FastAPI) -> None:
    """No lifespan work."""
