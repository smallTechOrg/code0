"""Partial demos (Phase 3, slice 3C; spec/architecture.md → "Partial demos", spec/data.md → "Partial
demo").

3A stub with the fixed signatures: ``describe()`` returns ``None`` (no partial demo is offered yet),
``demo_ref()`` keeps the Phase-2 rule (a ``succeeded`` build with ``demo_status=ready`` serves ``main``,
anything else has no demo) and ``last_gated_commit()`` is not implemented. 3C replaces all three.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from sqlalchemy.orm import Session

from code0.db.models import Build, BuildStatus, DemoStatus, Event


@dataclass(frozen=True)
class GatedCommit:
    sha: str
    subject: str
    seq: int


def last_gated_commit(events: Sequence[Event]) -> GatedCommit | None:
    """The last commit made while the checks were passing (pure walk over events, 3C)."""
    raise NotImplementedError("demos.partial.last_gated_commit is implemented by slice 3C")


def describe(session: Session, build: Build) -> dict | None:
    """``{url, sha, subject}`` when a partial demo is served for ``build``, else None. Stub: None."""
    return None


def demo_ref(session: Session, build: Build) -> str | None | Literal[False]:
    """None = serve ``main``; a sha = serve that partial commit; False = no demo.
    Stub: the Phase-2 rule only (no partial demos)."""
    if build.status == BuildStatus.succeeded and build.demo_status == DemoStatus.ready:
        return None
    return False
