"""Notification sweep loop (slice 3B: ``outbox.sweep()`` every 5 s while the service is up).

3A stub: ``start``/``stop`` do nothing and ``sweep()`` sends nothing. Registered by ``code0.main`` as a
lifespan module through ``notify.routes`` (its ``start``/``stop`` call ``loop.start``/``loop.stop``).
"""

from __future__ import annotations

from fastapi import FastAPI


def sweep(limit: int = 50, budget_s: float = 10.0) -> int:
    """Enqueue new outbox rows and send due ones; returns the sent count. Stub: sends nothing."""
    return 0


async def start(app: FastAPI) -> None:
    """Start the 5 s sweep loop (3B). Stub: no-op."""


async def stop(app: FastAPI) -> None:
    """Stop the sweep loop (3B). Stub: no-op."""
