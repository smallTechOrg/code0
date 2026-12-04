"""Shared Storage contract — every test runs against BOTH LocalBucket and GcsBucket (fake GCS server)."""

from __future__ import annotations

import os

import pytest

from code0.storage import LocalBucket, Storage, StorageError, bundle_key, state_key, stream_key


@pytest.fixture(params=["local", "gcs"])
def make_bucket(request, tmp_path):
    """``make_bucket()`` → a backend; a second call returns a NEW instance on the same storage
    (simulates a restarted process)."""
    if request.param == "local":
        return lambda: LocalBucket(tmp_path / "bucket")
    factory = request.getfixturevalue("gcs_bucket_factory")
    return lambda: factory()


@pytest.fixture
def bucket(make_bucket):
    return make_bucket()


def test_is_a_storage(bucket):
    assert isinstance(bucket, Storage)


def test_append_log_round_trips_lines_verbatim(bucket):
    bucket.append_log("b_abc", '{"type":"system"}')
    bucket.append_log("b_abc", '{"type":"result","text":"héllo ✓"}\n')
    bucket.flush_log("b_abc")
    assert bucket.read_log("b_abc") == '{"type":"system"}\n{"type":"result","text":"héllo ✓"}\n'.encode()
    assert bucket.read_log("b_other") == b""


def test_log_survives_restart_and_keeps_appending(make_bucket):
    first = make_bucket()
    first.append_log("b_r", "one")
    first.flush_log()
    second = make_bucket()               # a new worker process (e.g. a resumed job)
    assert second.read_log("b_r") == b"one\n"
    second.append_log("b_r", "two")
    second.flush_log("b_r")
    assert make_bucket().read_log("b_r") == b"one\ntwo\n"


def test_bytes_and_files_round_trip(bucket, tmp_path):
    assert bucket.get_bytes(state_key("x")) is None and not bucket.exists(state_key("x"))
    bucket.put_bytes(state_key("x"), b"{}")
    assert bucket.exists(state_key("x")) and bucket.get_bytes(state_key("x")) == b"{}"
    bucket.put_bytes(state_key("x"), b'{"v":2}')                 # overwrite replaces
    assert bucket.get_bytes(state_key("x")) == b'{"v":2}'
    src = tmp_path / "repo.bundle"
    src.write_bytes(b"bundle")
    bucket.put_file(bundle_key("x"), src)
    dest = tmp_path / "out" / "deeper" / "r.bundle"
    assert bucket.get_file(bundle_key("x"), dest) and dest.read_bytes() == b"bundle"


def test_missing_get_file_returns_false_and_leaves_no_file(bucket, tmp_path):
    dest = tmp_path / "nope" / "r.bundle"
    assert bucket.get_file("builds/x/missing", dest) is False
    assert not dest.exists()
    assert not dest.parent.exists() or list(dest.parent.iterdir()) == []   # no temp file left behind


def test_empty_object_and_large_file(bucket, tmp_path):
    bucket.put_bytes("builds/e/empty", b"")
    assert bucket.exists("builds/e/empty") and bucket.get_bytes("builds/e/empty") == b""
    big = tmp_path / "big.bundle"
    data = os.urandom(9 * 1024 * 1024)                              # > 8 MiB → resumable upload on GCS
    big.write_bytes(data)
    bucket.put_file(bundle_key("big"), big)
    out = tmp_path / "big.out"
    assert bucket.get_file(bundle_key("big"), out) and out.read_bytes() == data


@pytest.mark.parametrize("key", ["../escape", "/abs/path", "a//b", "", "a/./b", "a\\b", "a/b/", "a/\x00"])
def test_bad_keys_rejected_everywhere(bucket, tmp_path, key):
    src = tmp_path / "f"
    src.write_bytes(b"x")
    for call in (lambda: bucket.put_bytes(key, b"x"), lambda: bucket.get_bytes(key),
                 lambda: bucket.put_file(key, src), lambda: bucket.get_file(key, tmp_path / "d"),
                 lambda: bucket.exists(key)):
        with pytest.raises(StorageError):
            call()


@pytest.mark.parametrize("build_id", ["..", "../x", "a/../../b", ""])
def test_bad_build_id_rejected_for_log(bucket, build_id):
    with pytest.raises(StorageError):
        bucket.append_log(build_id, "line")


def test_storage_error_is_oserror():
    assert issubclass(StorageError, OSError)        # the worker's `except OSError` paths depend on it


def test_local_log_is_single_chunk(tmp_path):
    b = LocalBucket(tmp_path / "bucket")
    b.append_log("b_l", "x")
    assert b.get_bytes(stream_key("b_l")) == b"x\n"
