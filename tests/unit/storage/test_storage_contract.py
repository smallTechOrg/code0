"""Shared Storage contract — every test runs against LocalBucket, GcsBucket (fake GCS server) and — slice
4B — the worker's ``ServiceBucket`` over a live service's grants, both with the service on local storage
(HMAC ``/internal/blob/…`` URLs) and on GCS (V4 signed URLs verified by the fake GCS XML API).

A ServiceBucket is bound to one build, so every test works on the fixture's ``bid``; keys of other
builds are refused by it (``StorageError``) where the bucket-wide backends simply serve them."""

from __future__ import annotations

import os

import pytest

from code0.storage import LocalBucket, Storage, StorageError, bundle_key, state_key, stream_key

BACKENDS = ["local", "gcs", "service-local", "service-gcs"]


def _harness():
    import importlib.util
    import sys
    from pathlib import Path

    name = "code0_tests_worker_harness"
    if name not in sys.modules:
        path = Path(__file__).resolve().parents[2] / "fixtures" / "worker_harness.py"
        spec = importlib.util.spec_from_file_location(name, path)
        sys.modules[name] = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sys.modules[name])
    return sys.modules[name]


@pytest.fixture
def service_backend(request, tmp_path, monkeypatch, make_build):
    """``(service storage, make ServiceBucket)`` — a live service on a free port whose storage is
    ``kind`` ("local" | "gcs"), a running build that has redeemed its claim, and its token."""
    def _make(kind: str):
        from code0.builds import worker_ops
        from code0.db.engine import session_scope
        from code0.db.models import Build, utcnow
        from code0.storage import set_storage
        from code0.storage.service import ServiceBucket
        from code0.worker.api import WorkerApi

        if kind == "local":
            backing = LocalBucket(tmp_path / "service-bucket")
        else:
            fake = request.getfixturevalue("fake_gcs")
            backing = request.getfixturevalue("gcs_bucket_factory")(
                background_flush=False, signing_credentials=fake.signing_credentials(),
                signed_url_endpoint=fake.url)
        set_storage(backing)
        service = _harness().start_live_service(monkeypatch)
        request.addfinalizer(service.stop)
        b = make_build(status="running", started_at=utcnow(), heartbeat_at=utcnow())
        with session_scope() as s:
            code = worker_ops.issue_claim(s.get(Build, b.id))
        with session_scope() as s:
            token = worker_ops.claim(s, b.id, code, "local:1")["token"]

        def make_service_bucket(**kw):
            kw.setdefault("background_flush", False)
            api = WorkerApi(service.url, b.id, token, retry_budget_s=5)
            return ServiceBucket(b.id, api, **kw)

        return b.id, backing, make_service_bucket

    return _make


@pytest.fixture(params=BACKENDS)
def backend(request, tmp_path, service_backend):
    """``(bid, make_bucket, service_side)``: ``make_bucket()`` → a backend; a second call returns a
    NEW instance on the same storage (a restarted process)."""
    kind = request.param
    if kind == "local":
        return "b_contract01", lambda: LocalBucket(tmp_path / "bucket"), None
    if kind == "gcs":
        factory = request.getfixturevalue("gcs_bucket_factory")
        return "b_contract01", lambda: factory(), None
    bid, backing, make = service_backend(kind.removeprefix("service-"))
    return bid, make, backing


@pytest.fixture
def bid(backend):
    return backend[0]


@pytest.fixture
def make_bucket(backend):
    return backend[1]


@pytest.fixture
def bucket(make_bucket):
    return make_bucket()


@pytest.fixture
def scoped(backend):
    """True for the worker's ServiceBucket (bound to one build's prefix)."""
    return backend[2] is not None


def test_is_a_storage(bucket):
    assert isinstance(bucket, Storage)


def test_append_log_round_trips_lines_verbatim(bucket, bid, scoped):
    bucket.append_log(bid, '{"type":"system"}')
    bucket.append_log(bid, '{"type":"result","text":"héllo ✓"}\n')
    bucket.flush_log(bid)
    assert bucket.read_log(bid) == '{"type":"system"}\n{"type":"result","text":"héllo ✓"}\n'.encode()
    if scoped:
        with pytest.raises(StorageError):
            bucket.read_log("b_other00001")
    else:
        assert bucket.read_log("b_other00001") == b""


def test_log_survives_restart_and_keeps_appending(make_bucket, bid):
    first = make_bucket()
    first.append_log(bid, "one")
    first.flush_log()
    second = make_bucket()               # a new worker process (e.g. a resumed job)
    assert second.read_log(bid) == b"one\n"
    second.append_log(bid, "two")
    second.flush_log(bid)
    assert make_bucket().read_log(bid) == b"one\ntwo\n"


def test_bytes_and_files_round_trip(bucket, bid, tmp_path):
    key = state_key(bid)
    assert bucket.get_bytes(key) is None and not bucket.exists(key)
    bucket.put_bytes(key, b"{}")
    assert bucket.exists(key) and bucket.get_bytes(key) == b"{}"
    bucket.put_bytes(key, b'{"v":2}')                 # overwrite replaces
    assert bucket.get_bytes(key) == b'{"v":2}'
    src = tmp_path / "repo.bundle"
    src.write_bytes(b"bundle")
    bucket.put_file(bundle_key(bid), src)
    dest = tmp_path / "out" / "deeper" / "r.bundle"
    assert bucket.get_file(bundle_key(bid), dest) and dest.read_bytes() == b"bundle"


def test_missing_get_file_returns_false_and_leaves_no_file(bucket, bid, tmp_path):
    dest = tmp_path / "nope" / "r.bundle"
    assert bucket.get_file(f"builds/{bid}/missing", dest) is False
    assert not dest.exists()
    assert not dest.parent.exists() or list(dest.parent.iterdir()) == []   # no temp file left behind


def test_empty_object_and_large_file(bucket, bid, tmp_path):
    bucket.put_bytes(f"builds/{bid}/empty", b"")
    assert bucket.exists(f"builds/{bid}/empty") and bucket.get_bytes(f"builds/{bid}/empty") == b""
    big = tmp_path / "big.bundle"
    # > 8 MiB → resumable upload on GCS; > 1 MiB through the service's blob route (no 413)
    data = os.urandom(9 * 1024 * 1024)
    big.write_bytes(data)
    bucket.put_file(bundle_key(bid), big)
    out = tmp_path / "big.out"
    assert bucket.get_file(bundle_key(bid), out) and out.read_bytes() == data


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


def test_local_log_is_numbered_chunks_read_in_numeric_order(tmp_path):
    """Phase 4: LocalBucket stores the log as ``stream/<n>.jsonl`` chunks like GcsBucket."""
    b = LocalBucket(tmp_path / "bucket")
    b.append_log("b_l", "x")
    assert b.get_bytes(stream_key("b_l", 0)) == b"x\n"
    for n in range(1, 12):                                     # other writers' chunks 1…11
        LocalBucket(tmp_path / "bucket").append_log("b_l", str(n))
    assert b.read_log("b_l").decode().split() == ["x", *[str(n) for n in range(1, 12)]]
    b.append_log("b_l", "y")                                   # this instance keeps its own chunk 0
    assert b.get_bytes(stream_key("b_l", 0)) == b"x\ny\n"
