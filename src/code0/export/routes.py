"""Export routes (slice 4E; spec/api.md → "Phase 4 — iterate, export, tenant settings"):

- ``POST /api/builds/{id}/export/github`` (editor) → 202 ``{export: {id, status: "pending", …}}``; the
  job runs on a background thread (``service.submit``) after the row is committed. 409 ``conflict``
  for the rules in ``service.start_export``; Round 2 R3: before any row, a ``github:code.write`` token is
  borrowed from Zer0 for the session user — no usable connection is a GitHub access error
  (``access.to_app_error``: 409 ``github_*`` with the plain sentence, 503 when Zer0 is down).
- ``GET /api/builds/{id}/exports/{export_id}`` (viewer) → ``{id, status, repo_full_name, repo_url,
  pushed_sha, error, created_at, finished_at}``; the export must belong to the build's lineage.
- ``GET /api/builds/{id}/download.zip`` (viewer) → a streamed zip of HEAD (``download.py``).

All three are tenant-isolated: a build of another tenant is 404 ``not_found`` (``auth.scope.load_build``
via ``builds.routes._load``). Every team exports into its own org (the R2 owner-only rule is gone); the
download works for every tenant. Responses never carry a token (the service holds it in memory only).
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, FastAPI
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict
from starlette.background import BackgroundTask

from code0.builds.lifecycle import refuse_repo_change
from code0.auth.routes import require_editor, require_viewer
from code0.auth.sessions import CurrentUser
from code0.db.engine import session_scope
from code0.db.models import Export
from code0.errors import AppError
from code0.github import access
from code0.github.exchange import GitHubAccessError
from code0.logging import get_logger
from code0.storage import get_storage

from . import download, service

log = get_logger("code0.export.routes")

router = APIRouter()


class ExportBody(BaseModel):
    model_config = ConfigDict(extra="forbid")


def export_out(row: Export) -> dict:
    from code0.builds.routes import export_dict
    from code0.timefmt import iso

    return {**export_dict(row), "finished_at": iso(row.finished_at)}


@router.post("/api/builds/{build_id}/export/github")
def export_github(build_id: str, body: ExportBody | None = None,
                  user: CurrentUser = Depends(require_editor)):
    from code0.builds.routes import _load

    with session_scope() as s:
        build = _load(s, user, build_id, for_update=True)
        refuse_repo_change(build, "export")
        try:
            row = service.start_export(s, build, user.user_id)
        except GitHubAccessError as e:
            raise access.to_app_error(e) from None
        s.flush()
        out = export_out(row)
        export_id = row.id
    service.submit(export_id)   # after commit: the thread must see the row
    return JSONResponse({"export": out}, status_code=202)


@router.get("/api/builds/{build_id}/exports/{export_id}")
def get_export(build_id: str, export_id: str, user: CurrentUser = Depends(require_viewer)):
    from code0.builds.routes import _load

    try:
        eid = uuid.UUID(export_id)
    except ValueError:
        raise AppError("not_found", "Export not found.") from None
    with session_scope() as s:
        build = _load(s, user, build_id)
        # A crashed export must not read "pending" forever: expire this lineage's stale rows first.
        service.expire_stale(s, build.root_build_id or build.id)
        s.flush()
        row = s.get(Export, eid)
        if row is not None:
            s.refresh(row)
        if row is None or row.root_build_id != (build.root_build_id or build.id):
            raise AppError("not_found", "Export not found.")
        return export_out(row)


@router.get("/api/builds/{build_id}/download.zip")
def download_zip(build_id: str, user: CurrentUser = Depends(require_viewer)):
    from code0.builds.routes import _load

    with session_scope() as s:
        build = _load(s, user, build_id)
        refuse_repo_change(build, "download")
        s.expunge(build)
    prep = download.prepare(build, get_storage())
    log.info("download_started", extra={"build_id": build.id, "user_id": str(user.user_id)})
    return StreamingResponse(
        download.stream_zip(prep), media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{prep.filename}"',
                 "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
        background=BackgroundTask(prep.cleanup))


def start(app: FastAPI) -> None:
    """Remove temp clones a crash left behind, and fail the exports a crashed process left
    pending/running (older than ``service.STALE_AFTER``) so they don't read "pending" forever."""
    try:
        download.cleanup_stale()
    except OSError:
        log.warning("export_tmp_cleanup_failed", exc_info=True)
    try:
        with session_scope() as s:
            expired = service.expire_stale(s)
        if expired:
            log.info("export_stale_expired", extra={"count": expired})
    except Exception:  # noqa: BLE001 — a DB hiccup at boot must not stop the service starting
        log.warning("export_stale_expire_failed", exc_info=True)


def stop(app: FastAPI) -> None:
    """Running export threads are daemons; their rows are expired as stale if the process dies."""


__all__ = ["router", "start", "stop", "export_github", "get_export", "download_zip"]
