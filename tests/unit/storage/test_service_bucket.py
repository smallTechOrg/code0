"""Slice 4B: the worker's ``ServiceBucket`` scope rules and the service's grants (``GcsBucket.grant``
V4 signed URLs on the fake GCS XML API; signing through IAM ``signBlob`` in Cloud Run)."""

from __future__ import annotations

import time
from types import SimpleNamespace

import httpx
import pytest

from code0.storage import StorageError, bundle_key, state_key, stream_key
from code0.storage.service import ServiceBucket

BID = "b_svcbucket1"


class RecordingApi:
    def __init__(self, error: Exception | None = None):
        self.calls: list = []
        self.error = error

    def grants(self, ops):
        self.calls.append(ops)
        if self.error:
            raise self.error
        return [{**op, "url": "http://127.0.0.1:9/x", "headers": {}, "expires_at": "x",
                 "exists": False} for op in ops]


@pytest.mark.parametrize("key", [f"builds/b_otherbuild/{'repo.bundle'}", f"builds/{BID}x/state.json",
                                 f"builds/{BID}/../b_otherbuild/repo.bundle",
                                 f"builds/{BID}/%2e%2e/state.json", f"builds/{BID}", "state.json"])
def test_keys_outside_the_build_fail_before_any_call(key, tmp_path):
    api = RecordingApi()
    sb = ServiceBucket(BID, api, background_flush=False)
    src = tmp_path / "f"
    src.write_bytes(b"x")
    for call in (lambda: sb.get_bytes(key), lambda: sb.put_bytes(key, b"x"), lambda: sb.exists(key),
                 lambda: sb.put_file(key, src), lambda: sb.get_file(key, tmp_path / "o")):
        with pytest.raises(StorageError):
            call()
    with pytest.raises(StorageError):
        sb.append_log("b_otherbuild", "line")
    assert api.calls == []


def test_the_worker_cannot_issue_grants():
    with pytest.raises(StorageError):
        ServiceBucket(BID, RecordingApi()).grant(state_key(BID), "GET", ttl_s=60)


def test_api_failures_surface_as_storage_errors():
    from code0.worker.api import ApiUnavailable

    sb = ServiceBucket(BID, RecordingApi(ApiUnavailable("POST storage/grants: HTTP 503")))
    with pytest.raises(StorageError):
        sb.get_bytes(state_key(BID))


def test_data_plane_errors_surface_as_storage_errors():
    def handler(req):
        return httpx.Response(500)

    sb = ServiceBucket(BID, RecordingApi(), transport=httpx.MockTransport(handler))
    with pytest.raises(StorageError):
        sb.put_bytes(state_key(BID), b"{}")


# ---- GcsBucket.grant → V4 signed URLs ------------------------------------------------------------------


@pytest.fixture
def signer_bucket(gcs_bucket_factory, fake_gcs):
    return gcs_bucket_factory(background_flush=False, signing_credentials=fake_gcs.signing_credentials(),
                              signed_url_endpoint=fake_gcs.url)


def test_v4_grants_round_trip_and_are_short_lived(signer_bucket, fake_gcs):
    key = bundle_key(BID)
    put = signer_bucket.grant(key, "PUT", ttl_s=900)
    assert "X-Goog-Algorithm=GOOG4-RSA-SHA256" in put.url and "X-Goog-Expires=900" in put.url
    assert "code0-run%40test-project.iam.gserviceaccount.com" in put.url
    assert put.exists is False
    assert put.headers == {"x-goog-content-length-range": f"0,{2 * 1024 ** 3}"}   # the 2 GiB cap, signed
    assert httpx.put(put.url, content=b"bundle").status_code == 403      # the signed header is required
    assert httpx.put(put.url, content=b"bundle", headers=put.headers).status_code == 200
    get = signer_bucket.grant(key, "GET", ttl_s=900)
    assert get.exists is True
    r = httpx.get(get.url)
    assert r.status_code == 200 and r.content == b"bundle"
    # method-bound and key-bound: a GET URL can't PUT, and can't be pointed at another object
    assert httpx.put(get.url, content=b"evil").status_code == 403
    assert httpx.get(get.url.replace("repo.bundle", "state.json")).status_code == 403
    # short-lived: an expired URL is refused
    quick = signer_bucket.grant(key, "GET", ttl_s=1)
    time.sleep(2.1)
    assert httpx.get(quick.url).status_code == 400
    assert signer_bucket.get_bytes(key) == b"bundle"


def test_create_only_grant_signs_the_precondition_header(signer_bucket):
    key = stream_key(BID, 0)
    g = signer_bucket.grant(key, "PUT", ttl_s=60, create_only=True)
    assert g.headers == {"x-goog-if-generation-match": "0",
                         "x-goog-content-length-range": f"0,{2 * 1024 ** 3}"}
    assert httpx.put(g.url, content=b"x").status_code == 403            # the signed header is required
    assert httpx.put(g.url, content=b"a\n", headers=g.headers).status_code == 200
    g2 = signer_bucket.grant(key, "PUT", ttl_s=60, create_only=True)
    assert g2.exists is True
    assert httpx.put(g2.url, content=b"b\n", headers=g2.headers).status_code == 412
    assert signer_bucket.get_bytes(key) == b"a\n"


def test_put_grant_caps_the_object_size_with_a_signed_content_length_range(signer_bucket, monkeypatch):
    """4B audit hardening: a PUT grant can't upload more than ``grants.MAX_BLOB_BYTES`` — the range is
    signed (the holder can neither drop nor widen it) and GCS (here: fake_gcs) enforces it."""
    from code0.storage import grants

    monkeypatch.setattr(grants, "MAX_BLOB_BYTES", 16)
    key = bundle_key(BID)
    g = signer_bucket.grant(key, "PUT", ttl_s=60)
    assert g.headers == {"x-goog-content-length-range": "0,16"}
    r = httpx.put(g.url, content=b"x" * 17, headers=g.headers)
    assert r.status_code == 400 and b"EntityTooLarge" in r.content
    assert signer_bucket.get_bytes(key) is None
    widened = {"x-goog-content-length-range": "0,999999"}
    assert httpx.put(g.url, content=b"x" * 17, headers=widened).status_code == 403   # signature breaks
    assert httpx.put(g.url, content=b"x" * 16, headers=g.headers).status_code == 200
    assert signer_bucket.get_bytes(key) == b"x" * 16


def test_cloud_run_signing_goes_through_iam_signblob_as_the_service_account(gcs_bucket_factory,
                                                                           monkeypatch):
    """Metadata-server credentials hold no private key: sign with ``service_account_email`` +
    ``access_token`` (google-cloud-storage calls IAM ``signBlob``) — no key file anywhere."""
    creds = SimpleNamespace(valid=True, token="ya29.metadata-token",
                            service_account_email="code0-run@p.iam.gserviceaccount.com")
    b = gcs_bucket_factory(signing_credentials=creds)
    assert b._signing_kwargs() == {"service_account_email": "code0-run@p.iam.gserviceaccount.com",
                                   "access_token": "ya29.metadata-token"}
    explicit = gcs_bucket_factory(signing_credentials=creds, service_account_email="sa@x.iam")
    assert explicit._signing_kwargs()["service_account_email"] == "sa@x.iam"
    nameless = gcs_bucket_factory(signing_credentials=SimpleNamespace(valid=True, token="t",
                                                                       service_account_email="default"))
    with pytest.raises(StorageError, match="CODE0_SERVICE_ACCOUNT_EMAIL"):
        nameless._signing_kwargs()


def test_get_storage_service_mode_needs_a_claim(monkeypatch):
    from code0.config import reset_settings
    from code0.storage import get_storage, reset_storage

    monkeypatch.setenv("CODE0_STORAGE", "service")
    reset_settings()
    reset_storage()
    with pytest.raises(StorageError, match="claim"):
        get_storage()
