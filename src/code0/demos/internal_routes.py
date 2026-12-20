"""``GET /internal/demos/{id}?bundle=0|1`` — what the demos origin serves for a build (Phase 5, B1/B2;
spec/api.md → "Phase 5 — internal callers", spec/architecture.md → "Demos on their own origin").

The service decides what is demoable (``demos.partial.demo_ref``, unchanged): ``succeeded`` +
``demo_status=ready`` → ``main``; ``failed`` (or retrying, not terminal) with a gated commit → that sha;
anything else → 404. With ``bundle=1`` the answer carries a GET grant for the build's code (TTL 300 s:
a GCS V4 signed URL, or locally an HMAC ``/internal/blob/…`` URL on this request's base URL) — bytes
never pass through the service. Never returns tenant, title or any other build data.

Callers: role ``demos`` (``auth.google_idtoken.verify_internal_caller``); at most 120 calls/min per
process (429 ``rate_limited``).
"""

from __future__ import annotations

import collections
import threading
import time
from typing import Literal

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from code0.auth.google_idtoken import verify_internal_caller
from code0.config import get_settings
from code0.demos import launcher
from code0.errors import AppError, envelope
from code0.logging import get_logger
from code0.storage.base import StorageError, bundle_key

log = get_logger("code0.demos")

router = APIRouter(tags=["internal"])

BUNDLE_TTL_S = 300
RATE_LIMIT_PER_MIN = 120
RATE_WINDOW_S = 60.0

Ref = str | None | Literal[False]   # None = main, sha = partial commit, False = no demo


class SlidingWindowLimiter:
    """At most ``limit`` calls per ``window_s`` (thread-safe; one per app = one per process)."""

    def __init__(self, limit: int = RATE_LIMIT_PER_MIN, window_s: float = RATE_WINDOW_S):
        self.limit = limit
        self.window_s = window_s
        self._calls: collections.deque[float] = collections.deque()
        self._lock = threading.Lock()

    def allow(self) -> tuple[bool, int]:
        """(allowed, Retry-After seconds)."""
        now = time.monotonic()
        with self._lock:
            while self._calls and now - self._calls[0] >= self.window_s:
                self._calls.popleft()
            if len(self._calls) >= self.limit:
                return False, max(1, int(self.window_s - (now - self._calls[0])) + 1)
            self._calls.append(now)
            return True, 0


def limiter(app: FastAPI) -> SlidingWindowLimiter:
    current = getattr(app.state, "internal_demos_limiter", None)
    if current is None:
        current = app.state.internal_demos_limiter = SlidingWindowLimiter()
    return current


def start(app: FastAPI) -> None:
    limiter(app)


def stop(app: FastAPI) -> None:
    return None


def db_demo_ref(build_id: str) -> Ref:
    """What ``/apps/<build_id>/`` should serve right now (``demos.partial.demo_ref``)."""
    from code0.db.engine import session_scope
    from code0.db.models import Build
    from code0.demos import partial

    with session_scope() as s:
        build = s.get(Build, build_id)
        return False if build is None else partial.demo_ref(s, build)


def code_key(build_id: str, storage=None) -> str:
    """The storage key of the build's code (5H: ``builds.code.code_key`` — no storage call once
    ``bundle_kind`` is known). A demoable build has a commit, so this is its ``repo.bundle``; an
    unknown answer falls back to that key (the grant then just finds nothing)."""
    from code0.builds import code
    from code0.storage import get_storage

    return code.code_key_by_id(build_id, storage or get_storage()) or bundle_key(build_id)


def _grant(build_id: str, base_url: str) -> dict:
    from datetime import UTC

    from code0.storage import get_storage
    from code0.storage.local import LocalBucket

    storage = get_storage()
    key = code_key(build_id, storage)
    if isinstance(storage, LocalBucket):
        g = storage.grant(key, "GET", ttl_s=BUNDLE_TTL_S, base_url=base_url)
    else:
        g = storage.grant(key, "GET", ttl_s=BUNDLE_TTL_S)
    return {"url": g.url, "headers": dict(g.headers),
            "expires_at": g.expires_at.astimezone(UTC).isoformat()}


def _not_found() -> AppError:
    return AppError("not_found", "No demo for this build.")


@router.get("/internal/demos/{build_id}", include_in_schema=False)
async def internal_demo(build_id: str, request: Request, bundle: str = "0"):
    # sync, may fetch Google's certs (5 s timeout): never on the event loop (5E)
    caller = await run_in_threadpool(verify_internal_caller, request.headers.get("authorization"),
                                     "demos", get_settings())
    allowed, retry_after = limiter(request.app).allow()
    if not allowed:
        log.warning("internal_demos_rate_limited", extra={"email": caller.email})
        return JSONResponse(envelope("rate_limited", "Too many demo lookups; try again shortly."),
                            status_code=429, headers={"Retry-After": str(retry_after)})
    if not launcher.valid_build_id(build_id):
        raise _not_found()
    want = await run_in_threadpool(db_demo_ref, build_id)
    if want is False:
        raise _not_found()
    body = {"build_id": build_id, "ref": want, "kind": "main" if want is None else "partial",
            "bundle": None}
    if bundle == "1":
        try:
            body["bundle"] = await run_in_threadpool(_grant, build_id, str(request.base_url))
        except StorageError:
            log.error("internal_demos_grant_failed", extra={"build_id": build_id}, exc_info=True)
            raise AppError("unavailable", "Storage can't sign a download right now.") from None
    return body
