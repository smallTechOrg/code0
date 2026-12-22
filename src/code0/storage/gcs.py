"""GcsBucket — Phase-2 storage on Google Cloud Storage (spec/architecture.md → Storage on GCS).

Same ``Storage`` protocol and key layout as ``LocalBucket`` (spec/data.md → Storage layout).

* **Credentials:** Application Default Credentials (``google.cloud.storage.Client()``) — the Cloud Run
  service account in production, ``gcloud auth application-default login`` locally. No key files.
* **Keys:** validated exactly like ``LocalBucket`` (``validate_key``) — no ``..``/absolute/empty parts.
* **Writes:** a GCS object upload is atomic (readers see the old or the new object, never a partial one),
  so ``put_file``/``put_bytes`` upload straight to the key. ``state.json`` and ``repo.bundle`` have a single
  writer (the build's worker) and are overwritten unconditionally; stream chunks are written with
  ``if_generation_match=0`` (create-only) so two processes can never clobber each other's chunk.
* **Raw stream log (append on immutable objects):** lines are buffered in memory per build and flushed
  as numbered chunk objects ``builds/<id>/stream/<n>.jsonl`` (n = 0, 1, 2, …). A flush happens when the
  buffer reaches ``chunk_bytes``, when the oldest buffered line is ``flush_s`` old (checked on every
  append and by a background flusher thread, so a quiet stream still lands), and on ``flush_log()``
  (the worker calls it when the session ends). A new process (e.g. a resumed job) lists the prefix
  once and continues after the highest existing chunk. Uploads never run under the buffer lock (an
  appender never waits on the network; an append that finds an upload in progress just buffers). After
  a failed flush the buffer backs off (``next_try`` 1 s, 2 s, … ≤ 60 s) — appends keep buffering and
  don't retry the upload on every line; an explicit ``flush_log`` still tries at once. The buffer is
  bounded (``max_buffer_bytes``, 8 MiB): beyond it the oldest lines are dropped, counted and logged.
  ``read_log`` concatenates chunks in numeric
  order. We chose chunks over ``compose`` because compose needs a re-write per append and caps at 32
  sources; chunks are one create-only upload per flush and never rewrite data.
* **Grants (Phase 4, slice 4B):** ``grant(key, method, ttl_s=, create_only=)`` returns a V4 signed
  URL (``Grant``) so the build worker — which holds no bucket credentials — can GET/PUT exactly one
  object of its own build (``storage/grants.py`` checks the prefix first). Create-only grants sign
  ``x-goog-if-generation-match: 0``. Signing: local private key in tests, IAM ``signBlob`` in Cloud Run.
  The chunked-log engine lives in ``storage/chunklog.py`` (shared with the worker's ``ServiceBucket``).
* **Retries/timeouts:** every call carries ``retry`` (google-api-core exponential backoff on 429/5xx/
  connection errors, also for the unconditional overwrites — re-uploading identical content is
  idempotent) and a per-request ``timeout``. Anything that still fails surfaces as ``StorageError``
  (an ``OSError``) — the worker's existing handling (3 checkpoint tries → ``storage_error``; log append
  failure logged, build continues) applies unchanged.
"""

from __future__ import annotations

import logging
import os
import re
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Callable, TypeVar

from google.api_core import exceptions as gexc
from google.api_core.retry import Retry
from google.cloud import storage as gcs
from google.cloud.storage.retry import DEFAULT_RETRY

from code0.storage.base import (ChunkExists, Grant, StorageError, stream_key, stream_prefix,
                                validate_key)
from code0.storage.chunklog import (BACKOFF_BASE_S, BACKOFF_MAX_S, CHUNK_BYTES, FLUSH_S,
                                    MAX_BUFFER_BYTES, ChunkedLog)

log = logging.getLogger(__name__)

T = TypeVar("T")

TIMEOUT_S = 60.0
BUNDLE_TIMEOUT_S = 600.0
_CHUNK_RE = re.compile(r"^(\d+)\.jsonl$")


class GcsBucket(ChunkedLog):
    def __init__(self, bucket: str, *, client: gcs.Client | None = None, retry: Retry = DEFAULT_RETRY,
                 timeout: float = TIMEOUT_S, chunk_bytes: int = CHUNK_BYTES, flush_s: float = FLUSH_S,
                 background_flush: bool = True, max_buffer_bytes: int = MAX_BUFFER_BYTES,
                 backoff_base_s: float = BACKOFF_BASE_S, backoff_max_s: float = BACKOFF_MAX_S,
                 signing_credentials=None, service_account_email: str | None = None,
                 signed_url_endpoint: str | None = None):
        if not bucket:
            raise StorageError("CODE0_GCS_BUCKET is required when CODE0_STORAGE=gcs")
        self.bucket_name = bucket
        self._client = client
        self._bucket: gcs.Bucket | None = None
        self.retry = retry
        self.timeout = timeout
        self._signing_credentials = signing_credentials
        self._service_account_email = service_account_email
        self._signed_url_endpoint = signed_url_endpoint
        self._init_chunked_log(chunk_bytes=chunk_bytes, flush_s=flush_s,
                               background_flush=background_flush, max_buffer_bytes=max_buffer_bytes,
                               backoff_base_s=backoff_base_s, backoff_max_s=backoff_max_s)

    # ---- plumbing -----------------------------------------------------------------------------------
    @property
    def bucket(self) -> gcs.Bucket:
        if self._bucket is None:
            if self._client is None:
                self._client = gcs.Client()  # ADC
            self._bucket = self._client.bucket(self.bucket_name)
        return self._bucket

    def _blob(self, key: str) -> gcs.Blob:
        validate_key(key)
        return self.bucket.blob(key)

    def _call(self, what: str, key: str, fn: Callable[[], T]) -> T:
        try:
            return fn()
        except StorageError:
            raise
        except (gexc.GoogleAPIError, OSError, ValueError) as e:
            raise StorageError(f"gcs {what} {key!r} failed: {e}") from e
        except Exception as e:  # requests/google-auth transport errors after retries are exhausted
            raise StorageError(f"gcs {what} {key!r} failed: {type(e).__name__}: {e}") from e

    # ---- objects --------------------------------------------------------------------------------------
    def put_file(self, key: str, src: Path) -> None:
        blob = self._blob(key)
        timeout = max(self.timeout, BUNDLE_TIMEOUT_S)
        self._call("upload", key, lambda: blob.upload_from_filename(
            str(src), retry=self.retry, timeout=timeout))

    def put_bytes(self, key: str, data: bytes, *, if_generation_match: int | None = None) -> None:
        blob = self._blob(key)
        self._call("upload", key, lambda: blob.upload_from_string(
            data, retry=self.retry, timeout=self.timeout, if_generation_match=if_generation_match))

    def get_file(self, key: str, dest: Path) -> bool:
        blob = self._blob(key)
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=dest.parent, prefix=".tmp-")
        os.close(fd)
        try:
            with open(tmp, "wb") as f:
                self._call("download", key, lambda: blob.download_to_file(
                    f, retry=self.retry, timeout=max(self.timeout, BUNDLE_TIMEOUT_S)))
            os.replace(tmp, dest)
            return True
        except StorageError as e:
            if isinstance(e.__cause__, gexc.NotFound):
                return False
            raise
        finally:
            Path(tmp).unlink(missing_ok=True)

    def get_bytes(self, key: str) -> bytes | None:
        blob = self._blob(key)
        try:
            return self._call("download", key, lambda: blob.download_as_bytes(
                retry=self.retry, timeout=self.timeout))
        except StorageError as e:
            if isinstance(e.__cause__, gexc.NotFound):
                return None
            raise

    def exists(self, key: str) -> bool:
        blob = self._blob(key)
        return self._call("exists", key, lambda: blob.exists(retry=self.retry, timeout=self.timeout))

    def copy(self, src_key: str, dest_key: str) -> bool:
        """Server-side copy (iterate's ``repo.bundle`` → ``base.bundle``, slice 4D); False if
        ``src_key`` is missing. Uses the JSON API ``rewrite`` (looping on its token), which — unlike
        ``copyTo`` — also completes for large objects; the bytes never pass through code0. Rewriting
        the same source again is idempotent, so the call is retried like an overwrite."""
        src = self._blob(src_key)
        dest = self._blob(dest_key)

        def run() -> None:
            token = None
            while True:
                token, _done_bytes, _total = dest.rewrite(
                    src, token=token, retry=self.retry, timeout=max(self.timeout, BUNDLE_TIMEOUT_S))
                if token is None:
                    return

        try:
            self._call("copy", src_key, run)
            return True
        except StorageError as e:
            if isinstance(e.__cause__, gexc.NotFound):
                return False
            raise

    def list_keys(self, prefix: str) -> list[str]:
        if prefix:
            validate_key(prefix.rstrip("/"))
        return self._call("list", prefix, lambda: sorted(
            b.name for b in self.bucket.list_blobs(prefix=prefix, retry=self.retry, timeout=self.timeout)))

    def delete(self, key: str) -> bool:
        blob = self._blob(key)
        try:
            self._call("delete", key, lambda: blob.delete(retry=self.retry, timeout=self.timeout))
            return True
        except StorageError as e:
            if isinstance(e.__cause__, gexc.NotFound):
                return False
            raise

    # ---- raw stream log (code0.storage.chunklog; GCS hooks) --------------------------------------------
    def _chunks(self, build_id: str) -> list[tuple[int, str]]:
        prefix = stream_prefix(build_id)
        out = []
        for name in self.list_keys(prefix):
            m = _CHUNK_RE.match(name[len(prefix):])
            if m:
                out.append((int(m.group(1)), name))
        return sorted(out)

    def _chunk_numbers(self, build_id: str) -> list[int]:
        return [n for n, _ in self._chunks(build_id)]

    def _discover_next_chunk(self, build_id: str) -> int:
        chunks = self._chunks(build_id)
        return chunks[-1][0] + 1 if chunks else 0

    def _create_chunk(self, build_id: str, n: int, payload: bytes) -> None:
        key = stream_key(build_id, n)
        try:
            self.put_bytes(key, payload, if_generation_match=0)  # create-only
        except StorageError as e:
            if isinstance(e.__cause__, gexc.PreconditionFailed):
                raise ChunkExists(f"stream chunk {key!r} exists") from e
            raise

    def _chunk_bytes(self, build_id: str, n: int) -> bytes | None:
        return self.get_bytes(stream_key(build_id, n))

    # ---- grants (slice 4B: V4 signed URLs for the worker's ServiceBucket) ---------------------------------
    def grant(self, key: str, method: str, *, ttl_s: int, create_only: bool = False) -> Grant:
        """A V4 signed URL for one object, valid ``ttl_s`` seconds. ``create_only`` (PUT) signs the
        header ``x-goog-if-generation-match: 0`` — the holder must send it, and GCS refuses (412) an
        upload over an existing object. Every PUT grant signs ``x-goog-content-length-range:
        0,<grants.MAX_BLOB_BYTES>`` (a larger body → GCS 400 ``EntityTooLarge``). Signed locally when ``signing_credentials`` hold a private key
        (tests), else through the IAM Credentials ``signBlob`` API as the service's own account
        (``CODE0_SERVICE_ACCOUNT_EMAIL`` or the metadata server's; needs
        ``roles/iam.serviceAccountTokenCreator`` on itself — deploy/deploy.sh step ``iam``)."""
        method = method.upper()
        if method not in ("GET", "PUT"):
            raise StorageError(f"unsupported grant method {method!r}")
        from code0.storage.grants import MAX_BLOB_BYTES

        blob = self._blob(key)
        headers: dict[str, str] = {}
        if method == "PUT":
            # Signed, so the holder must send it: GCS refuses a body outside the range (2 GiB cap).
            headers["x-goog-content-length-range"] = f"0,{MAX_BLOB_BYTES}"
            if create_only:
                headers["x-goog-if-generation-match"] = "0"
        ttl = timedelta(seconds=max(1, int(ttl_s)))
        expires_at = datetime.now(UTC) + ttl
        kwargs: dict = {"version": "v4", "expiration": ttl, "method": method,
                        "api_access_endpoint": self.signed_url_endpoint}
        if headers:
            kwargs["headers"] = dict(headers)
        sign = self._signing_kwargs()
        kwargs.update(sign)
        url = self._call("sign", key, lambda: blob.generate_signed_url(**kwargs))
        exists = self.exists(key)
        return Grant(key=key, method=method, url=url, headers=headers, expires_at=expires_at,
                     exists=exists)

    @property
    def signed_url_endpoint(self) -> str:
        if self._signed_url_endpoint:
            return self._signed_url_endpoint.rstrip("/")
        conn = getattr(self.bucket.client, "_connection", None)
        base = getattr(conn, "API_BASE_URL", None) or "https://storage.googleapis.com"
        return base.rstrip("/")

    def _signing_kwargs(self) -> dict:
        creds = self._signing_credentials
        if creds is not None and hasattr(creds, "sign_bytes") and getattr(creds, "signer_email", None):
            return {"credentials": creds}
        # Cloud Run: metadata-server credentials can't sign locally → IAM signBlob with an access
        # token (google-cloud-storage calls iamcredentials.googleapis.com itself).
        import google.auth
        from google.auth.transport.requests import Request

        if creds is None:
            creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
            self._signing_credentials = creds
        if not creds.valid:
            creds.refresh(Request())
        email = self._service_account_email or getattr(creds, "service_account_email", None)
        if not email or email == "default":
            raise StorageError("no service account e-mail to sign URLs as "
                               "(set CODE0_SERVICE_ACCOUNT_EMAIL)")
        return {"service_account_email": email, "access_token": creds.token}
