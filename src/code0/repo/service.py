"""Repo-change service: start, plan approval, results (R3-E; ``record_result`` R3-F). R3-B: stubs, except
``describe`` which returns ``None`` until R3-E."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover
    from sqlalchemy.orm import Session

    from code0.db.models import Build, User


def start_change(session: Session, user: User, repo: str, request: str, *, notify: bool | None = None,
                 origin: str = "web") -> Build:
    raise NotImplementedError("R3-E")


def approve_plan(session: Session, build: Build, user: User, plan_version: int) -> Build:
    raise NotImplementedError("R3-E")


def revise_plan(session: Session, build: Build, user: User, feedback: str) -> Build:
    raise NotImplementedError("R3-E")


def describe(session: Session, build: Build, user: User | None = None) -> dict[str, Any] | None:
    """``BuildDetail.repo_change`` (R3-E). ``None`` until then."""
    return None


def record_plan(session: Session, build: Build, payload: dict[str, Any]) -> int:
    """→ the new ``plan_version`` (R3-E)."""
    raise NotImplementedError("R3-E")


def record_result(session: Session, build: Build, payload: dict[str, Any]) -> None:
    raise NotImplementedError("R3-F")
