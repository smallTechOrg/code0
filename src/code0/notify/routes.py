"""Notification preferences + per-build toggle API (slice 3B: ``PUT /api/me/prefs``,
``POST /api/builds/{id}/notify``) and the lifespan hooks that run the outbox sweep loop
(``notify.loop``). 3A stub: an empty router; ``start``/``stop`` delegate to the (no-op) loop."""

from __future__ import annotations

from fastapi import APIRouter, FastAPI

from . import loop

router = APIRouter()


async def start(app: FastAPI) -> None:
    await loop.start(app)


async def stop(app: FastAPI) -> None:
    await loop.stop(app)
