"""Storage selection: ``get_storage()`` (``CODE0_STORAGE``), ``reset_storage()`` / ``set_storage()`` seams.

``CODE0_STORAGE=service`` (Phase 4, slice 4B) is the build worker's storage: a ``ServiceBucket`` bound
to one build and its bridge token, so it can't be built from settings alone — the worker builds it
from its claim and installs it with ``set_storage()``; ``get_storage()`` before that raises.
"""

from __future__ import annotations

from code0.config import get_settings
from code0.storage.base import (Grant, Storage, StorageError, base_bundle_key, bundle_key,
                                key_in_build, session_key, state_key, stream_key)
from code0.storage.local import LocalBucket

__all__ = ["Storage", "StorageError", "Grant", "LocalBucket", "get_storage", "reset_storage",
           "set_storage", "bundle_key", "base_bundle_key", "session_key", "state_key", "stream_key",
           "key_in_build"]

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
            _storage = GcsBucket(settings.gcs_bucket,
                                 service_account_email=settings.service_account_email)
        elif settings.storage == "service":
            raise StorageError("CODE0_STORAGE=service is the build worker's storage: it is created "
                               "from the worker's claim (code0.worker), not from settings")
        else:  # pragma: no cover - Literal-validated by Settings
            raise StorageError(f"unknown CODE0_STORAGE {settings.storage!r}")
    return _storage


def set_storage(storage: Storage | None) -> None:
    """Install a ready-made storage (the worker's ``ServiceBucket``; tests' fakes)."""
    global _storage
    _storage = storage


def reset_storage() -> None:
    global _storage
    if _storage is not None and hasattr(_storage, "close"):
        try:
            _storage.close()
        except OSError:
            pass
    _storage = None
