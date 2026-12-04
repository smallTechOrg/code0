"""GcsBucket specifics: chunked append, preconditions, retries, errors, paging, selection."""

from __future__ import annotations

import time

import pytest

from code0.storage import StorageError, get_storage, reset_storage, stream_key

BUCKET = "code0-test-bucket"


def _names(fake, prefix=""):
    return sorted(n for (b, n) in fake.objects if b == BUCKET and n.startswith(prefix))


def test_lines_buffer_until_chunk_size_then_land_as_numbered_chunks(gcs_bucket_factory, fake_gcs):
    b = gcs_bucket_factory(chunk_bytes=20, flush_s=60, background_flush=False)
    b.append_log("b1", "aaaaaaaa")              # 9 bytes buffered
    assert _names(fake_gcs) == []
    b.append_log("b1", "bbbbbbbbbbb")           # 21 bytes → chunk 0
    assert _names(fake_gcs) == ["builds/b1/stream/0.jsonl"]
    b.append_log("b1", "c")
    b.flush_log("b1")
    assert _names(fake_gcs) == ["builds/b1/stream/0.jsonl", "builds/b1/stream/1.jsonl"]
    assert b.read_log("b1") == b"aaaaaaaa\nbbbbbbbbbbb\nc\n"
    b.flush_log("b1")                           # nothing buffered → no empty chunk
    assert len(_names(fake_gcs)) == 2


def test_read_log_orders_chunks_numerically(gcs_bucket_factory):
    b = gcs_bucket_factory(chunk_bytes=1, background_flush=False)   # every line is its own chunk
    for i in range(12):
        b.append_log("b2", str(i))
    assert b.read_log("b2").decode().split() == [str(i) for i in range(12)]   # 10, 11 after 9


def test_quiet_stream_is_flushed_by_background_thread(gcs_bucket_factory, fake_gcs):
    b = gcs_bucket_factory(flush_s=0.2)
    b.append_log("b3", "waiting for an answer")
    deadline = time.monotonic() + 5
    while not _names(fake_gcs) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert _names(fake_gcs) == ["builds/b3/stream/0.jsonl"]
    b.close()
    assert b._flusher is None


def test_two_writers_never_clobber_a_chunk(gcs_bucket_factory):
    a = gcs_bucket_factory(background_flush=False)
    c = gcs_bucket_factory(background_flush=False)
    a.append_log("b4", "from-a-1")
    c.append_log("b4", "from-c-1")
    a.flush_log()          # a discovers n=0 and writes 0
    c.flush_log()          # c discovers n=1
    a.append_log("b4", "from-a-2")
    c.append_log("b4", "from-c-2")
    c.flush_log()          # c writes 2
    a.flush_log()          # a's next is 1 → 412 → not overwritten, moves on to 3
    log = a.read_log("b4").decode().split()
    assert sorted(log) == ["from-a-1", "from-a-2", "from-c-1", "from-c-2"]


def test_transient_errors_are_retried(gcs_bucket_factory, fake_gcs, tmp_path):
    b = gcs_bucket_factory()
    fake_gcs.fail_next(2, status=503)
    b.put_bytes("builds/t/state.json", b"{}")             # unconditional overwrite still retried
    fake_gcs.fail_next(1, status=429)
    assert b.get_bytes("builds/t/state.json") == b"{}"
    src = tmp_path / "r.bundle"
    src.write_bytes(b"B")
    fake_gcs.fail_next(1, status=500)
    b.put_file("builds/t/repo.bundle", src)
    fake_gcs.fail_next(1, status=503)
    assert b.exists("builds/t/repo.bundle")


def test_persistent_failure_raises_storage_error_and_keeps_buffer(gcs_bucket_factory, fake_gcs):
    from google.cloud.storage.retry import DEFAULT_RETRY

    b = gcs_bucket_factory(background_flush=False,
                           retry=DEFAULT_RETRY.with_delay(initial=0.01, maximum=0.02).with_timeout(0.3))
    b.append_log("b5", "precious")
    fake_gcs.fail_next(1000, status=503)
    with pytest.raises(StorageError):
        b.flush_log("b5")
    with pytest.raises(OSError):
        b.put_bytes("builds/b5/state.json", b"{}")
    fake_gcs._fail.clear()
    b.flush_log("b5")
    assert b.read_log("b5") == b"precious\n"


def test_non_transient_error_is_not_retried(gcs_bucket_factory, fake_gcs):
    b = gcs_bucket_factory()
    fake_gcs.fail_next(1, status=403)
    with pytest.raises(StorageError, match="403"):
        b.put_bytes("builds/x/state.json", b"{}")
    assert ("builds/x/state.json") not in [n for (_, n) in fake_gcs.objects]


def test_list_keys_pages_and_delete(gcs_bucket_factory, fake_gcs):
    fake_gcs.page_size = 2
    b = gcs_bucket_factory()
    for i in range(5):
        b.put_bytes(f"builds/p/k{i}", b"x")
    b.put_bytes("builds/q/k", b"x")
    assert b.list_keys("builds/p/") == [f"builds/p/k{i}" for i in range(5)]
    assert b.delete("builds/p/k0") is True and b.delete("builds/p/k0") is False
    assert not b.exists("builds/p/k0")
    with pytest.raises(StorageError):
        b.list_keys("../")


def test_selected_by_env_without_touching_the_network(monkeypatch):
    from code0.config import reset_settings
    from code0.storage.gcs import GcsBucket

    monkeypatch.setenv("CODE0_STORAGE", "gcs")
    monkeypatch.setenv("CODE0_GCS_BUCKET", "code0-builds-example")
    reset_settings()
    reset_storage()
    s = get_storage()
    assert isinstance(s, GcsBucket) and s.bucket_name == "code0-builds-example"
    assert s._client is None                      # ADC client is created lazily on first use
    assert get_storage() is s


def test_gcs_selection_requires_bucket(monkeypatch):
    from code0.config import reset_settings

    monkeypatch.setenv("CODE0_STORAGE", "gcs")
    monkeypatch.delenv("CODE0_GCS_BUCKET", raising=False)
    monkeypatch.setenv("CODE0_GCS_BUCKET", "")
    reset_settings()
    reset_storage()
    with pytest.raises(StorageError, match="CODE0_GCS_BUCKET"):
        get_storage()


def test_local_is_default(settings):
    from code0.storage import LocalBucket

    s = get_storage()
    assert isinstance(s, LocalBucket) and s.root == settings.data_path / "bucket"
    reset_storage()
    assert get_storage() is not s


def test_chunk_key_shape():
    assert stream_key("b_x", 3) == "builds/b_x/stream/3.jsonl"
