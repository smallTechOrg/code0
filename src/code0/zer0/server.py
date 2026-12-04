"""``/mcp`` for Zer0 (slice 4F): the ``mcp`` SDK's streamable-HTTP app (stateless, JSON responses)
behind the ``CODE0_MCP_TOKEN`` bearer check.

Slice 4A stub: ``main.create_app`` calls ``mount(app)`` (and runs the optional ``start``/``stop``
lifespan hooks), but nothing is mounted, so ``/mcp`` answers 404 — as it must whenever
``CODE0_MCP_TOKEN`` is unset.
"""

from __future__ import annotations

from fastapi import FastAPI


def mount(app: FastAPI) -> None:
    """Mount the MCP app at ``/mcp`` (slice 4F). No-op until then."""


def start(app: FastAPI) -> None:
    """Lifespan hook (4F: run the MCP session manager). No-op until then."""


def stop(app: FastAPI) -> None:
    """Lifespan hook. No-op until then."""
