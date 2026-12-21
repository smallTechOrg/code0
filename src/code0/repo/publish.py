"""Publishing a finished change: push ``refs/heads/code0/<id>`` and open the pull request (R3-G). Stubs."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True)
class PublishOutcome:
    status: Literal["opened", "error", "refused", "busy", "cancelled"]
    message: str | None = None


def run_once(build_id: str, *, user_id: uuid.UUID | None = None, budget_s: float = 240) -> PublishOutcome:
    raise NotImplementedError("R3-G")


def sweep(budget_s: float) -> int:
    raise NotImplementedError("R3-G")
