"""Public, unguessable ``/shots/<id>/<key>/<name>`` screenshot URLs (R3-G; spec/architecture.md →
"Screenshots and the mock"). Not under ``/api/``: no session, no origin guard — GitHub's image proxy fetches
these URLs from the pull request body without cookies, so the link itself is the secret (the 32-byte
``repo_changes.shots_key``), exactly like demos.

``GET /shots/{build_id}/{key}/{name}``: the build must be a ``repo_change``; ``key`` must equal its
``shots_key`` (constant-time, **before** any storage read); ``name`` must be ``before-<1..5>.png``,
``after-<1..5>.png`` or ``mock-<1..4>.png``; the object must exist, be at most 5 MB and start with the PNG
signature. Every miss — whatever the reason — is the same plain 404. The raw mock HTML is never served.
"""

from __future__ import annotations

import hmac
import re

from fastapi import APIRouter, FastAPI
from fastapi.responses import Response
from starlette.concurrency import run_in_threadpool

from code0.db.engine import session_scope
from code0.db.models import RepoChange
from code0.errors import AppError
from code0.logging import get_logger
from code0.storage import get_storage

log = get_logger("code0.repo.shots")

router = APIRouter()

NAME_RE = re.compile(r"^(?:(?:before|after)-[1-5]\.png|mock-[1-4]\.png)$")
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
MAX_BYTES = 5 * 1024 * 1024
_DUMMY_KEY = "-" * 43
HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "default-src 'none'; sandbox",
    "Cache-Control": "public, max-age=300",
    "Referrer-Policy": "no-referrer",
}


def _miss() -> AppError:
    return AppError("not_found", "Not found.")


def lookup(build_id: str, key: str, name: str) -> bytes | None:
    """The PNG bytes for a valid, matching link, else ``None``. The key is checked before storage is read."""
    if not NAME_RE.match(name or ""):
        return None
    with session_scope() as s:
        rc = s.get(RepoChange, build_id)
        expected = rc.shots_key if rc is not None else None
    # compare against a dummy when the build is unknown: the same work for every miss
    if not hmac.compare_digest((key or "").encode(), (expected or _DUMMY_KEY).encode()) or expected is None:
        return None
    storage = get_storage()
    try:
        data = storage.get_bytes(f"builds/{build_id}/shots/{name}")
    except Exception:  # noqa: BLE001 — a storage hiccup is a miss, never a stack trace
        log.warning("shots_read_failed", extra={"build_id": build_id}, exc_info=True)
        return None
    if data is None or len(data) > MAX_BYTES or not data.startswith(PNG_SIGNATURE):
        return None
    return data


@router.get("/shots/{build_id}/{key}/{name}", include_in_schema=False)
async def get_shot(build_id: str, key: str, name: str):
    data = await run_in_threadpool(lookup, build_id, key, name)
    if data is None:
        raise _miss()
    return Response(content=data, media_type="image/png", headers=HEADERS)


def start(app: FastAPI) -> None:
    """No lifespan work."""


def stop(app: FastAPI) -> None:
    """No lifespan work."""
