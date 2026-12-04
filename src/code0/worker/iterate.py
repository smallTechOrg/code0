"""Worker side of iterate (spec/agent.md §4.8): the revision workspace from ``base.bundle`` and the
iterate prompt.

Slice 4A stub with the final signatures; slice 4D implements both. ``worker/session.py`` (4B) calls
them when ``build.parent_build_id`` is set and the build has no checkpoint of its own.

Runs in the worker process: this module must never import ``code0.db.engine`` (4B's
``test_no_db_imports``). ``WorkerBuild`` comes from ``code0.worker.api`` (slice 4B).
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from code0.config import Settings
    from code0.storage.base import Storage
    from code0.worker.api import WorkerBuild


def prepare_workspace(build: WorkerBuild, token: str, settings: Settings, storage: Storage) -> Path:
    """Fresh workspace cloned from ``builds/<id>/base.bundle`` (slice 4D)."""
    raise NotImplementedError("iterate workspaces are built in slice 4D")


def render_prompt(build: WorkerBuild, settings: Settings) -> str:
    """Harness line + ``prompts/iterate.md`` (slice 4D)."""
    raise NotImplementedError("the iterate prompt is built in slice 4D")
