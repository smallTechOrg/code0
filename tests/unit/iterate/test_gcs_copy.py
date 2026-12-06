"""``GcsBucket.copy`` — iterate's server-side ``repo.bundle`` → ``base.bundle`` copy (slice 4D), against
``fake_gcs.py`` with the real google-cloud-storage client."""

from __future__ import annotations

import os

import pytest

from code0.storage import StorageError
from code0.storage.base import base_bundle_key, bundle_key

BUCKET = "code0-test-bucket"


def test_copy_duplicates_the_object_server_side(gcs_bucket_factory, fake_gcs):
    b = gcs_bucket_factory(background_flush=False)
    data = os.urandom(3 * 1024 * 1024)               # a multi-MB bundle
    b.put_bytes(bundle_key("b_parent0001"), data)
    uploads_before = sum(1 for m, p, _ in fake_gcs.requests if p.startswith("/upload/"))

    assert b.copy(bundle_key("b_parent0001"), base_bundle_key("b_child00001")) is True

    assert b.get_bytes(base_bundle_key("b_child00001")) == data
    assert b.get_bytes(bundle_key("b_parent0001")) == data          # the source is untouched
    assert [(s, d) for s, d, _ in fake_gcs.rewrites] == [
        ("builds/b_parent0001/repo.bundle", "builds/b_child00001/base.bundle")]
    # no bytes went through the client: no upload request for the copy
    assert sum(1 for m, p, _ in fake_gcs.requests if p.startswith("/upload/")) == uploads_before


def test_copy_follows_rewrite_tokens_for_large_objects(gcs_bucket_factory, fake_gcs):
    fake_gcs.rewrite_chunk = 1000
    b = gcs_bucket_factory(background_flush=False)
    data = os.urandom(3500)
    b.put_bytes(bundle_key("b_parent0002"), data)

    assert b.copy(bundle_key("b_parent0002"), base_bundle_key("b_child00002")) is True

    assert b.get_bytes(base_bundle_key("b_child00002")) == data
    assert [t for _, _, t in fake_gcs.rewrites] == [None, "1000", "2000", "3000"]


def test_copy_of_a_missing_source_is_false(gcs_bucket_factory, fake_gcs):
    b = gcs_bucket_factory(background_flush=False)
    assert b.copy(bundle_key("b_nothing001"), base_bundle_key("b_child00003")) is False
    assert not b.exists(base_bundle_key("b_child00003"))


def test_copy_retries_a_transient_failure(gcs_bucket_factory, fake_gcs):
    b = gcs_bucket_factory(background_flush=False)
    b.put_bytes(bundle_key("b_parent0004"), b"bundle")
    fake_gcs.fail_next(1, 503, methods={"POST"})
    assert b.copy(bundle_key("b_parent0004"), base_bundle_key("b_child00004")) is True
    assert b.get_bytes(base_bundle_key("b_child00004")) == b"bundle"


def test_copy_rejects_keys_that_escape_the_bucket_layout(gcs_bucket_factory):
    b = gcs_bucket_factory(background_flush=False)
    with pytest.raises(StorageError):
        b.copy("builds/../x", base_bundle_key("b_child00005"))
    with pytest.raises(StorageError):
        b.copy(bundle_key("b_parent0005"), "/abs/base.bundle")


def test_a_refused_copy_is_a_storage_error(gcs_bucket_factory, fake_gcs):
    b = gcs_bucket_factory(background_flush=False)
    b.put_bytes(bundle_key("b_parent0006"), b"bundle")
    fake_gcs.fail_next(1, 403, methods={"POST"})               # not retryable
    with pytest.raises(StorageError):
        b.copy(bundle_key("b_parent0006"), base_bundle_key("b_child00006"))
