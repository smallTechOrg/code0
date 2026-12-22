"""Storage grants for the build worker (slice 4B, spec/api.md → "Phase 4 — the worker's whole
interface"; spec/architecture.md → "Worker isolation (B3)").

* ``issue(storage, build_id, ops, ttl_s=, base_url=)`` — the service side of
  ``POST /internal/builds/{id}/storage/grants``: every key must be a plain key strictly under
  ``builds/<id>/`` (``base.key_in_build``: no ``..``, no percent-encoded traversal, no empty/dot parts)
  — otherwise **nothing** is granted (``GrantRefused`` → 403). At most ``MAX_OPS`` ops per call.
* **Local blob URLs** (``CODE0_STORAGE=local`` on the service): ``/internal/blob/<key>?m=&exp=&c=&sig=``
  where ``sig = HMAC-SHA256(<per-process random key>, "m|key|exp|c")``. ``GET``/``PUT /internal/blob/…``
  verify method, key, expiry and signature in constant time (else 403), stream the body to/from
  ``LocalBucket`` (create-only PUT on an existing key → 412) and are not served (404) when the service
  storage is not a ``LocalBucket``. The routes are exempt from the app-wide 1 MiB body cap
  (``main.py``): checkpoint bundles are many MB — but one object is capped at ``MAX_BLOB_BYTES``
  (2 GiB), enforced while streaming (→ 413 ``payload_too_large``, nothing stored); the file writes run
  in a worker thread, never on the event loop. GCS PUT grants carry the same cap as the signed header
  ``x-goog-content-length-range: 0,<cap>`` (``GcsBucket.grant``).
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import time
from dataclasses import dataclass
from urllib.parse import quote

from fastapi import APIRouter, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from code0.errors import AppError, envelope
from code0.logging import get_logger
from code0.storage.base import ChunkExists, Grant, StorageError, ask_tree_key, key_in_build, validate_key

log = get_logger("code0.storage.grants")

MAX_OPS = 10
MAX_BLOB_BYTES = 2 * 1024 ** 3          # one stored object (local blob PUT; GCS content-length-range)
WRITE_BUFFER_BYTES = 1024 * 1024        # body bytes gathered before one threaded write
BLOB_PREFIX = "/internal/blob/"
_HMAC_KEY = secrets.token_bytes(32)     # per process: a restart invalidates outstanding local URLs


class GrantRefused(Exception):
    """A requested key is outside the build's prefix (or malformed): nothing is granted."""


@dataclass(frozen=True)
class GrantOp:
    method: str
    key: str
    create_only: bool = False


def parse_ops(payload: object) -> list[GrantOp]:
    """``{ops: [{method, key, create_only?}]}`` → ops; ``AppError(validation)`` on a malformed body."""
    ops = payload.get("ops") if isinstance(payload, dict) else None
    if not isinstance(ops, list) or not 1 <= len(ops) <= MAX_OPS:
        raise AppError("validation", f"Send 1–{MAX_OPS} storage ops.")
    out = []
    for op in ops:
        if not isinstance(op, dict) or op.get("method") not in ("GET", "PUT") \
                or not isinstance(op.get("key"), str) \
                or not isinstance(op.get("create_only", False), bool):
            raise AppError("validation", "Each op needs method GET|PUT, a key and an optional "
                                         "create_only flag.")
        out.append(GrantOp(op["method"], op["key"], bool(op.get("create_only", False))))
    return out


def check_keys(build_id: str, ops: list[GrantOp]) -> None:
    bad = [op.key for op in ops if not key_in_build(op.key, build_id)]
    if bad:
        log.warning("grant_refused", extra={"build_id": build_id, "n": len(bad)})
        raise GrantRefused("key outside the build's prefix")


def issue(storage, build_id: str, ops: list[GrantOp], *, ttl_s: int,
          base_url: str | None = None) -> list[Grant]:
    """Grants for ``ops`` (all checked first: one bad key → ``GrantRefused``, nothing granted)."""
    check_keys(build_id, ops)
    from code0.storage.local import LocalBucket

    out = []
    for op in ops:
        if isinstance(storage, LocalBucket):
            out.append(storage.grant(op.key, op.method, ttl_s=ttl_s, create_only=op.create_only,
                                     base_url=base_url))
        else:
            out.append(storage.grant(op.key, op.method, ttl_s=ttl_s, create_only=op.create_only))
    return out


def grant_ask_tree(storage, ask_id: str, *, base_url: str | None = None, ttl_s: int = 900) -> Grant:
    """Round 2 R4: ONE GET grant for ``asks/<id>/tree.tar.gz`` — the only object a code question's worker may
    read (``ASK_TREE_KEY_RE``; a malformed id is refused with ``GrantRefused``). Nothing else is grantable
    through this path, and no PUT."""
    try:
        key = ask_tree_key(ask_id)
    except StorageError:
        log.warning("grant_refused", extra={"ask_id": str(ask_id)[:20], "n": 1})
        raise GrantRefused("not an ask tree key") from None
    from code0.storage.local import LocalBucket

    if isinstance(storage, LocalBucket):
        return storage.grant(key, "GET", ttl_s=ttl_s, base_url=base_url)
    return storage.grant(key, "GET", ttl_s=ttl_s)


def grant_dict(g: Grant) -> dict:
    from datetime import UTC

    return {"key": g.key, "method": g.method, "url": g.url, "headers": dict(g.headers),
            "expires_at": g.expires_at.astimezone(UTC).isoformat(), "exists": g.exists}


# ---- local blob URLs -----------------------------------------------------------------------------------


def _sig(method: str, key: str, exp: int, create_only: bool) -> str:
    msg = f"{method}|{key}|{exp}|{1 if create_only else 0}".encode()
    return hmac.new(_HMAC_KEY, msg, hashlib.sha256).hexdigest()


def blob_url(base_url: str, key: str, method: str, exp: int, create_only: bool) -> str:
    validate_key(key)
    sig = _sig(method, key, exp, create_only)
    return (f"{base_url.rstrip('/')}{BLOB_PREFIX}{quote(key, safe='/')}"
            f"?m={method}&exp={exp}&c={1 if create_only else 0}&sig={sig}")


def verify_blob(method: str, key: str, query) -> bool:
    """Constant-time check of a blob URL's method, key, expiry and signature."""
    try:
        validate_key(key)
        exp = int(query.get("exp", ""))
        create_only = query.get("c", "0") == "1"
    except (StorageError, ValueError):
        return False
    if query.get("m") != method or exp < int(time.time()):
        return False
    expected = _sig(method, key, exp, create_only)
    return hmac.compare_digest(expected, str(query.get("sig", "")))


router = APIRouter()   # included under /internal by builds/internal_routes.py


def _forbidden() -> JSONResponse:
    return JSONResponse(envelope("forbidden", "This storage link is invalid or has expired."),
                        status_code=403)


def _local_storage():
    from code0.storage import get_storage
    from code0.storage.local import LocalBucket

    try:
        storage = get_storage()
    except StorageError:
        return None
    return storage if isinstance(storage, LocalBucket) else None


@router.get("/blob/{key:path}")
async def get_blob(key: str, request: Request):
    storage = _local_storage()
    if storage is None:
        raise AppError("not_found", "Not found.")
    if not verify_blob("GET", key, request.query_params):
        return _forbidden()
    path = storage.file_path(key)
    if path is None:
        raise AppError("not_found", "No such object.")
    return FileResponse(path, media_type="application/octet-stream")


@router.put("/blob/{key:path}")
async def put_blob(key: str, request: Request):
    storage = _local_storage()
    if storage is None:
        raise AppError("not_found", "Not found.")
    if not verify_blob("PUT", key, request.query_params):
        return _forbidden()
    create_only = request.query_params.get("c") == "1"
    cap = MAX_BLOB_BYTES
    declared = request.headers.get("content-length")
    if declared is not None and declared.isdigit() and int(declared) > cap:
        return _too_large(cap)
    if create_only and await run_in_threadpool(storage.exists, key):
        return _precondition_failed()
    tmp = await run_in_threadpool(storage.tmp_path_for, key)
    try:
        fd = await run_in_threadpool(os.open, tmp, os.O_WRONLY | os.O_TRUNC)
        f = os.fdopen(fd, "wb")
        try:
            total = 0
            buf = bytearray()
            async for chunk in request.stream():
                if not chunk:
                    continue
                total += len(chunk)
                if total > cap:                   # a lying/absent Content-Length: stop reading here
                    log.warning("blob_put_too_large", extra={"key": key, "cap": cap})
                    return _too_large(cap)
                buf += chunk
                if len(buf) >= WRITE_BUFFER_BYTES:
                    await run_in_threadpool(f.write, bytes(buf))
                    buf.clear()
            if buf:
                await run_in_threadpool(f.write, bytes(buf))
        finally:
            await run_in_threadpool(f.close)
        await run_in_threadpool(storage.commit, tmp, key, create_only=create_only)
    except ChunkExists:
        return _precondition_failed()
    finally:
        await run_in_threadpool(tmp.unlink, missing_ok=True)
    return Response(status_code=200)


def _too_large(cap: int) -> JSONResponse:
    return JSONResponse(envelope("payload_too_large", "That object is too large.", {"max_bytes": cap}),
                        status_code=413)


def _precondition_failed() -> JSONResponse:
    return JSONResponse(envelope("precondition_failed", "That object already exists."),
                        status_code=412)
