"""Storage selection: ``get_storage()`` (``CODE0_STORAGE``), ``reset_storage()`` test seam."""

from __future__ import annotations

from code0.config import get_settings
from code0.storage.base import Storage, StorageError, bundle_key, state_key, stream_key
from code0.storage.local import LocalBucket

__all__ = ["Storage", "StorageError", "LocalBucket", "get_storage", "reset_storage",
           "bundle_key", "state_key", "stream_key"]

_storage: Storage | None = None


def get_storage() -> Storage:
    global _storage
    if _storage is None:
        settings = get_settings()
        if settings.storage == "local":
            _storage = LocalBucket(settings.data_path / "bucket")
        else:
            raise NotImplementedError("GCS storage arrives in Phase 2 (slice 2A)")
    return _storage


def reset_storage() -> None:
    global _storage
    _storage = None
