"""A build's code (Phase 5, H2/M7; spec/architecture.md → "A revision's code", spec/data.md →
``builds.bundle_kind``).

A build's code is its own ``builds/<id>/repo.bundle`` once it has one, else — for a revision — its
``base.bundle`` (the parent's code it started from). ``code_key`` decides from ``builds.bundle_kind``
(``repo`` | ``base`` | ``none``) without touching storage. A NULL (a pre-0005 row, or a build whose
worker has not registered a checkpoint yet) is resolved by ``exists(repo.bundle)`` then (revisions
only) ``exists(base.bundle)``; the answer is persisted on the row once the build is terminal, and a
non-terminal answer is cached in-process for ``CACHE_TTL_S``. A storage error propagates
(``StorageError`` / ``OSError``) and nothing is cached or persisted.

Set eagerly elsewhere: ``create_revision`` → ``base``; the checkpoint registration and ``_succeed`` →
``repo``.
"""

from __future__ import annotations

import threading
import time
from typing import TYPE_CHECKING

from code0.db.models import TERMINAL_STATUSES, Build, BuildStatus, BundleKind
from code0.storage.base import base_bundle_key, bundle_key

if TYPE_CHECKING:
    from sqlalchemy.orm import Session

    from code0.storage.base import Storage

CACHE_TTL_S = 30.0
CACHE_MAX = 4096

_cache: dict[str, tuple[str, float]] = {}
_cache_lock = threading.Lock()


def key_for(build_id: str, kind: str | None) -> str | None:
    """The storage key of ``kind``'s bundle for ``build_id`` (None for ``none`` / unknown)."""
    if kind == BundleKind.repo:
        return bundle_key(build_id)
    if kind == BundleKind.base:
        return base_bundle_key(build_id)
    return None


def _cached(build_id: str) -> str | None:
    with _cache_lock:
        hit = _cache.get(build_id)
        if hit is None:
            return None
        if time.monotonic() - hit[1] >= CACHE_TTL_S:
            _cache.pop(build_id, None)
            return None
        return hit[0]


def _remember(build_id: str, kind: str) -> None:
    with _cache_lock:
        if len(_cache) >= CACHE_MAX:
            now = time.monotonic()
            for bid in [b for b, (_, at) in _cache.items() if now - at >= CACHE_TTL_S]:
                _cache.pop(bid, None)
            while len(_cache) >= CACHE_MAX:
                _cache.pop(next(iter(_cache)))
        _cache[build_id] = (kind, time.monotonic())


def clear_cache() -> None:
    with _cache_lock:
        _cache.clear()


def resolve_kind(storage: Storage, build: Build) -> str:
    """The storage lookup for an unknown ``bundle_kind`` (``repo`` → ``base`` → ``none``)."""
    if storage.exists(bundle_key(build.id)):
        return BundleKind.repo.value
    if build.parent_build_id and storage.exists(base_bundle_key(build.id)):
        return BundleKind.base.value
    return BundleKind.none.value


def code_kind(session: Session | None, build: Build, storage: Storage) -> str | None:
    """``build``'s ``bundle_kind``, resolving (and, once terminal, persisting) a NULL. None while the
    build is still in intake (no worker has run). ``session`` may be None for a detached row (the
    resolved kind is then not persisted)."""
    if build.bundle_kind:
        return build.bundle_kind
    if build.status == BuildStatus.intake:
        return None
    terminal = build.status in TERMINAL_STATUSES
    if not terminal:
        hit = _cached(build.id)
        if hit is not None:
            return hit
    kind = resolve_kind(storage, build)
    if terminal:
        if session is not None:
            build.bundle_kind = kind
            session.flush()
    else:
        _remember(build.id, kind)
    return kind


def code_key(session: Session | None, build: Build, storage: Storage) -> str | None:
    """The storage key of ``build``'s code, or None when it has none (see module doc)."""
    return key_for(build.id, code_kind(session, build, storage))


def code_key_by_id(build_id: str, storage: Storage) -> str | None:
    """``code_key`` in its own transaction (callers without a session: export job, demos grant)."""
    from code0.db.engine import session_scope

    with session_scope() as s:
        build = s.get(Build, build_id)
        return None if build is None else code_key(s, build, storage)


__all__ = ["CACHE_TTL_S", "key_for", "resolve_kind", "code_kind", "code_key", "code_key_by_id",
           "clear_cache"]
