"""``GET /internal/demos/{id}?bundle=0|1`` — what the demos origin serves for a build (Phase 5;
spec/api.md → "Phase 5 — internal callers").

**5A stub → 5B**: an empty router (registered by ``main.py``) so later slices only fill it in.
"""

from __future__ import annotations

from fastapi import APIRouter, FastAPI

router = APIRouter(tags=["internal"])


def start(app: FastAPI) -> None:
    return None


def stop(app: FastAPI) -> None:
    return None
