"""Storage selection: ``get_storage()`` (``CODE0_STORAGE``), ``reset_storage()`` test seam."""

from __future__ import annotations

from code0.config import get_settings
from code0.storage.base import (Storage, StorageError, bundle_key, session_key, state_key,
                                stream_key)
from code0.storage.local import LocalBucket

__all__ = ["Storage", "StorageError", "LocalBucket", "get_storage", "reset_storage",
           "bundle_key", "session_key", "state_key", "stream_key"]

_storage: Storage | None = None


def get_storage() -> Storage:
    global _storage
    if _storage is None:
        settings = get_settings()
        if settings.storage == "local":
            _storage = LocalBucket(settings.data_path / "bucket")
        elif settings.storage == "gcs":
            from code0.storage.gcs import GcsBucket  # lazy: google-cloud-storage only when selected

            if not settings.gcs_bucket:
                raise StorageError("CODE0_GCS_BUCKET is required when CODE0_STORAGE=gcs")
            _storage = GcsBucket(settings.gcs_bucket)
        else:  # pragma: no cover - Literal-validated by Settings
            raise StorageError(f"unknown CODE0_STORAGE {settings.storage!r}")
    return _storage


def reset_storage() -> None:
    global _storage
    if _storage is not None and hasattr(_storage, "close"):
        try:
            _storage.close()
        except OSError:
            pass
    _storage = None
