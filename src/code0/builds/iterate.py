"""Iterate — change a finished build (spec/agent.md §4.8, spec/api.md → "Phase 4").

Slice 4A stub: the router is registered (``main.SLICE_MODULES``) but has no routes yet, and
``create_revision`` has its final signature. Slice 4D replaces this module: ``POST
/api/builds/{id}/iterate`` and the revision rules (terminal parent with a ``repo.bundle``, only the
lineage's latest revision, one non-terminal revision per lineage, the tenant's Claude login), plus the
service-side copy ``builds/<parent>/repo.bundle`` → ``builds/<child>/base.bundle``.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from fastapi import APIRouter, FastAPI

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from code0.db.models import Build, User
    from code0.storage.base import Storage

router = APIRouter()


def create_revision(session: Session, parent: Build, user: User, request: str,
                    storage: Storage) -> Build:
    """Create the next revision of ``parent``'s lineage (slice 4D)."""
    raise NotImplementedError("iterate is built in slice 4D")


def start(app: FastAPI) -> None:
    """No lifespan work."""


def stop(app: FastAPI) -> None:
    """No lifespan work."""
