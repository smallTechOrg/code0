"""Background work while scaled to zero (Phase 5, H4/M2; spec/architecture.md → "Background work while
scaled to zero", spec/api.md → ``POST /internal/tick``).

**5A stub → 5E**: the fixed signatures with no behaviour — an empty router, ``run_tick`` returning
zeros, a no-op ``nudge`` and a pass-through ``NudgeMiddleware`` (installed by ``main.py`` between the
request log and the body cap, after the origin guard).
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from fastapi import APIRouter, FastAPI

# The per-request nudge runs at most once per this many seconds per process (5E).
NUDGE_MIN_INTERVAL_S = 5.0

router = APIRouter(tags=["internal"])


@dataclass(frozen=True)
class TickResult:
    dispatched: int
    expired_cards: int
    intake_started: int
    sent: int
    cancelled_idle: int
    pruned: int
    ms: int


def run_tick(*, budget_s: float, wait_intake: bool) -> TickResult:
    """One pass of the background work (sync; callers run it off the event loop). 5A stub: zeros."""
    started = time.monotonic()
    return TickResult(dispatched=0, expired_cards=0, intake_started=0, sent=0, cancelled_idle=0,
                      pruned=0, ms=int((time.monotonic() - started) * 1000))


def nudge() -> None:
    """≤ 1 per ``NUDGE_MIN_INTERVAL_S`` per process, single-flight, never blocks. 5A stub: no-op."""
    return None


class NudgeMiddleware:
    """Pure ASGI; on ``/api/*`` requests calls ``nudge()`` (5E). 5A stub: pass-through."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        await self.app(scope, receive, send)


def start(app: FastAPI) -> None:
    return None


def stop(app: FastAPI) -> None:
    return None
