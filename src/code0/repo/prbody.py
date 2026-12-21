"""The pull request body (R3-G). R3-B: stub."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover
    from code0.db.models import Build, RepoChange


def render(change: RepoChange, build: Build, *, requester: str, approver: str | None, team: str,
           public_url: str) -> str:
    raise NotImplementedError("R3-G")
