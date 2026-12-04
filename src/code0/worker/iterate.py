"""Worker side of iterate (spec/agent.md §4.8): the revision workspace from ``base.bundle`` and the
iterate prompt.

``worker/session.py`` (4B) calls these when ``build.parent_build_id`` is set and the build has no
checkpoint of its own yet — its own checkpoint (``repo.bundle`` + ``state.json``) always wins on resume.

- ``prepare_workspace`` — a fresh workspace at the stable per-build path, cloned from
  ``builds/<id>/base.bundle`` (the service's copy of the parent revision's ``repo.bundle``): ``git init
  -b main``, fetch every branch, check out ``main`` (a bundle without ``main`` gets its first branch
  renamed). Nothing assumes code0 wrote the repo: any git history with a branch works, with or without
  ``spec/``. Then ``workspace.prepare`` (``.code0/``, ``.gitignore``) and the revision's
  ``.code0/brief.md`` = the parent brief + "Change request (revision N): …".
- ``render_prompt`` — the harness first line + ``prompts/iterate.md``. The change request and every
  history entry go through ``usertext.strip_user_tags`` (spec/agent.md §4.7), so the person's text can
  never open or close its own ``<user_text>`` wrapper; title/brief/status get the same strip.

Runs in the worker process: never imports ``code0.db.engine`` (4B's ``test_no_db_imports``).
``clean_change_request`` is shared with the service (``builds/iterate.py``), so the request is cleaned
by one rule on both sides.
"""

from __future__ import annotations

import shutil
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any

from code0 import prompts
from code0.claude import cli
from code0.config import get_settings
from code0.storage.base import StorageError, base_bundle_key
from code0.usertext import strip_user_tags
from code0.worker import workspace
from code0.worker.workspace import git

if TYPE_CHECKING:
    from code0.config import Settings
    from code0.storage.base import Storage
    from code0.worker.api import WorkerBuild

REQUEST_MIN, REQUEST_MAX = 3, 4000
REQUEST_RAW_MAX = 4 * REQUEST_MAX          # rejected before any cleaning (spec/api.md, like the hint)
NO_HISTORY = "(none)"


def clean_change_request(text: Any) -> str:
    """A change request as stored and prompted: ``<user_text>`` tags removed, NULs dropped, line
    endings normalised, outer whitespace trimmed; newlines inside are kept."""
    text = str(text or "").replace("\x00", "").replace("\r\n", "\n").replace("\r", "\n")
    return strip_user_tags(text).strip()


def _flat(text: Any) -> str:
    return " ".join(strip_user_tags(str(text or "")).split())


# ---- workspace -----------------------------------------------------------------------------------------


def clone_bundle(ws: Path, bundle: Path) -> None:
    """Replace ``ws`` by a fresh repo holding every branch of ``bundle``, ``main`` checked out."""
    ws = Path(ws)
    if ws.exists():
        shutil.rmtree(ws)
    ws.mkdir(parents=True)
    git(ws, "init", "-q", "-b", "main")
    git(ws, "fetch", "-q", "--update-head-ok", str(bundle), "+refs/heads/*:refs/heads/*", timeout=300)
    if git(ws, "rev-parse", "--verify", "-q", "refs/heads/main", check=False).returncode != 0:
        branches = git(ws, "for-each-ref", "--format=%(refname:short)", "refs/heads",
                       check=False).stdout.split()
        if not branches:
            raise StorageError("the starting code (base.bundle) has no branch")
        git(ws, "branch", "-m", branches[0], "main")
    git(ws, "checkout", "-q", "-f", "main")
    git(ws, "reset", "-q", "--hard", "main")


def brief_markdown(build: WorkerBuild) -> str:
    """``.code0/brief.md`` of a revision: the parent's brief, then the change request."""
    request = clean_change_request(build.change_request) or "(none)"
    return (f"{workspace.brief_markdown(build).rstrip()}\n\n"
            f"## Change request (revision {build.revision})\n\n{request}\n")


def prepare_workspace(build: WorkerBuild, token: str, settings: Settings, storage: Storage) -> Path:
    """Fresh workspace cloned from ``builds/<id>/base.bundle``; ``StorageError`` when it is missing."""
    settings = settings or get_settings()
    ws = workspace.workspace_dir(build.id, settings)
    tmp_dir = settings.data_path / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    bundle = tmp_dir / f"base-{build.id}-{uuid.uuid4().hex[:8]}.bundle"
    try:
        if not storage.get_file(base_bundle_key(build.id), bundle):
            raise StorageError(f"the starting code for revision {build.id} (base.bundle) is missing")
        clone_bundle(ws, bundle)
    finally:
        bundle.unlink(missing_ok=True)
    ws = workspace.prepare(build, token, settings)
    (ws / ".code0" / "brief.md").write_text(brief_markdown(build), encoding="utf-8")
    return ws


# ---- prompt --------------------------------------------------------------------------------------------


def history_text(build: WorkerBuild) -> str:
    """Earlier change requests of the lineage, oldest first: ``Revision k: <user_text>…</user_text>
    (<status>)`` per line, or ``(none)``."""
    lines = []
    entries = [e for e in build.lineage_requests or [] if isinstance(e, dict)]
    for e in sorted(entries, key=lambda e: int(e.get("revision") or 0)):
        try:
            rev = int(e.get("revision") or 0)
        except (TypeError, ValueError):
            continue
        request = clean_change_request(e.get("change_request"))
        if rev >= (build.revision or 0) or not request:
            continue
        status = _flat(e.get("status")) or "unknown"
        lines.append(f"Revision {rev}: <user_text>{request}</user_text> ({status})")
    return "\n".join(lines) or NO_HISTORY


def render_prompt(build: WorkerBuild, settings: Settings) -> str:
    """Harness line + ``prompts/iterate.md`` (spec/agent.md §4.3, §4.8)."""
    settings = settings or get_settings()
    request = clean_change_request(build.change_request)[:REQUEST_MAX] or "(no change request)"
    brief = strip_user_tags(str(build.brief or "")).strip() or "(none)"
    body = prompts.render(
        "iterate", build_id=build.id, revision=build.revision,
        parent_id=_flat(build.parent_build_id) or "(none)",
        title=_flat(build.title) or "Untitled app", change_request=request,
        history=history_text(build), brief=brief)
    return f"{cli.harness_first_line(settings)}\n{body}"


__all__ = ["REQUEST_MIN", "REQUEST_MAX", "REQUEST_RAW_MAX", "clean_change_request", "clone_bundle",
           "brief_markdown", "prepare_workspace", "history_text", "render_prompt"]
