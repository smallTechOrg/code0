"""Tenant scoping for build ids (spec/architecture.md → "Multi-tenant (Round 2 R2)" → "Isolation rules").

``load_build`` is the only way an ``/api`` route turns a client-supplied build id into a row: another
tenant's build answers exactly like an unknown id (404 ``not_found`` "Build not found."), so a caller
learns nothing about ids that belong to other teams. Routes call it before any role-independent work
(no Claude-login check, no storage call, no CLI call). ``tenant_build_or_none`` is the same rule for
the Zer0 MCP tools, which answer in their own words.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from code0.db.models import Build
from code0.errors import AppError

if TYPE_CHECKING:  # pragma: no cover
    from sqlalchemy.orm import Session

NOT_FOUND = "Build not found."


def tenant_build_or_none(s: Session, tenant: str, build_id: str, *,
                         for_update: bool = False) -> Build | None:
    """The build with this id if it belongs to ``tenant``, else None (unknown id and another tenant's
    id are indistinguishable). ``for_update`` takes the row lock (``lifecycle.lock_build``) — only after a
    plain read has shown the row is the tenant's, so another tenant's id is never locked."""
    build = s.get(Build, build_id)
    if build is None or build.tenant != tenant:
        return None
    if for_update:
        from code0.builds.lifecycle import lock_build

        return lock_build(s, build_id)   # populate_existing: the locked row is the current one
    return build


def load_build(s: Session, tenant: str, build_id: str, *, for_update: bool = False) -> Build:
    """``tenant_build_or_none`` or ``AppError("not_found", NOT_FOUND)``."""
    build = tenant_build_or_none(s, tenant, build_id, for_update=for_update)
    if build is None:
        raise AppError("not_found", NOT_FOUND)
    return build


__all__ = ["NOT_FOUND", "load_build", "tenant_build_or_none"]
