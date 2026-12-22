"""GcsBucket specifics: chunked append, preconditions, retries, errors, paging, selection."""

from __future__ import annotations

import time

import pytest

from code0.storage import StorageError, get_storage, reset_storage, stream_key

BUCKET = "code0-test-bucket"


def _names(fake, prefix=""):
    return sorted(n for (b, n) in fake.objects if b == BUCKET and n.startswith(prefix))


def _wait_for(pred, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not pred() and time.monotonic() < deadline:
        time.sleep(0.02)
    return pred()


def test_lines_buffer_until_chunk_size_then_land_as_numbered_chunks(gcs_bucket_factory, fake_gcs):
    b = gcs_bucket_factory(chunk_bytes=20, flush_s=60)
    b.append_log("b1", "aaaaaaaa")              # 9 bytes buffered
    time.sleep(0.2)
    assert _names(fake_gcs) == []
    b.append_log("b1", "bbbbbbbbbbb")           # 21 bytes → the flusher writes chunk 0
    assert _wait_for(lambda: _names(fake_gcs) == ["builds/b1/stream/0.jsonl"])
    assert _wait_for(lambda: not b._bufs["b1"].lines)
    b.append_log("b1", "c")
    b.flush_log("b1")
    assert _names(fake_gcs) == ["builds/b1/stream/0.jsonl", "builds/b1/stream/1.jsonl"]
    assert b.read_log("b1") == b"aaaaaaaa\nbbbbbbbbbbb\nc\n"
    b.flush_log("b1")                           # nothing buffered → no empty chunk
    assert len(_names(fake_gcs)) == 2


def test_read_log_orders_chunks_numerically(gcs_bucket_factory, fake_gcs):
    b = gcs_bucket_factory(chunk_bytes=1, flush_s=60)   # every line is its own chunk
    for i in range(12):
        b.append_log("b2", str(i))
        assert _wait_for(lambda: not b._bufs["b2"].lines)   # the flusher uploaded it
    assert len(_names(fake_gcs, "builds/b2/")) == 12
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


# ---- slice 2C hardening (R4): backoff, no upload under the lock, bounded buffer --------------------


def _fast_fail_retry():
    from google.cloud.storage.retry import DEFAULT_RETRY

    return DEFAULT_RETRY.with_delay(initial=0.01, maximum=0.02).with_timeout(0.2)


def _uploads(fake):
    return sum(1 for (method, path, _q) in fake.requests if method in ("POST", "PUT") and "/upload/" in path)


def test_failed_flush_backs_off_instead_of_retrying_on_every_append(gcs_bucket_factory, fake_gcs):
    b = gcs_bucket_factory(chunk_bytes=1, flush_s=60, retry=_fast_fail_retry(), backoff_base_s=0.5)
    fake_gcs.fail_next(1000, status=503)
    b.append_log("r1", "one")                        # due → the flusher's upload fails → backoff
    assert _wait_for(lambda: b._bufs["r1"].failures == 1)
    attempts = _uploads(fake_gcs)
    for i in range(20):
        b.append_log("r1", f"more-{i}")              # within the backoff: buffered, no upload
    time.sleep(0.1)
    assert _uploads(fake_gcs) == attempts
    assert b._bufs["r1"].failures == 1 and len(b._bufs["r1"].lines) == 21
    fake_gcs._fail.clear()
    time.sleep(0.6)
    b.append_log("r1", "after")                      # backoff over → one chunk with everything
    assert _wait_for(lambda: not b._bufs["r1"].lines)
    assert _names(fake_gcs, "builds/r1/") == ["builds/r1/stream/0.jsonl"]
    assert b.read_log("r1").decode().split() == ["one", *[f"more-{i}" for i in range(20)], "after"]
    assert b._bufs["r1"].failures == 0


def test_append_never_uploads_on_the_calling_thread(gcs_bucket_factory, fake_gcs):
    """spec/agent.md §4.9: a due chunk wakes the flusher; the appender (the worker's stdout reader)
    returns at once even while the upload hangs, and never raises the upload's error."""
    import threading

    b = gcs_bucket_factory(chunk_bytes=10, flush_s=60)
    real_put = b.put_bytes
    callers, release = [], threading.Event()

    def hanging_put(key, data, **kw):
        callers.append(threading.current_thread())
        assert release.wait(10)
        return real_put(key, data, **kw)

    b.put_bytes = hanging_put
    t0 = time.monotonic()
    for i in range(200):
        b.append_log("r6", f"line-{i:04d}")          # every append is past the chunk size
    assert time.monotonic() - t0 < 1.0
    assert _wait_for(lambda: len(callers) >= 1)
    assert threading.current_thread() not in callers
    release.set()
    b.flush_log("r6")
    b.put_bytes = real_put
    assert b.read_log("r6").decode().split() == [f"line-{i:04d}" for i in range(200)]


def test_without_background_flush_appends_only_buffer(gcs_bucket_factory, fake_gcs):
    b = gcs_bucket_factory(chunk_bytes=1, background_flush=False)
    for i in range(5):
        b.append_log("r7", str(i))
    assert _names(fake_gcs) == [] and b._flusher is None
    b.flush_log("r7")
    assert b.read_log("r7").decode().split() == [str(i) for i in range(5)]


def test_backoff_grows_and_explicit_flush_ignores_it(gcs_bucket_factory, fake_gcs):
    b = gcs_bucket_factory(background_flush=False, retry=_fast_fail_retry(), backoff_base_s=1,
                           backoff_max_s=3)
    b.append_log("r2", "x")
    fake_gcs.fail_next(1000, status=503)
    delays = []
    for _ in range(4):
        with pytest.raises(StorageError):
            b.flush_log("r2")                        # explicit flush tries at once, every time
        delays.append(round(b._bufs["r2"].next_try - time.monotonic()))
    assert delays == [1, 2, 3, 3]                    # 1, 2, 4→capped 3
    fake_gcs._fail.clear()
    b.flush_log("r2")
    assert b.read_log("r2") == b"x\n"


def test_append_never_waits_for_an_upload_in_progress(gcs_bucket_factory):
    import threading

    b = gcs_bucket_factory(chunk_bytes=10**9, flush_s=60, background_flush=False)
    real_put = b.put_bytes
    entered, release = threading.Event(), threading.Event()

    def slow_put(key, data, **kw):
        entered.set()
        assert release.wait(10)
        return real_put(key, data, **kw)

    b.put_bytes = slow_put
    b.append_log("r3", "first")
    t = threading.Thread(target=b.flush_log, args=("r3",))
    t.start()
    assert entered.wait(5)                           # the upload is in flight…
    t0 = time.monotonic()
    for i in range(50):
        b.append_log("r3", f"during-{i}")            # …appends don't block on it
    b.append_log("r3", "x" * 100)
    assert time.monotonic() - t0 < 1.0
    release.set()
    t.join(10)
    b.put_bytes = real_put
    assert b.read_log("r3").decode().split() == ["first", *[f"during-{i}" for i in range(50)], "x" * 100]


def test_buffer_is_bounded_dropping_oldest_lines_with_a_counter(gcs_bucket_factory, fake_gcs, caplog):
    import logging

    b = gcs_bucket_factory(chunk_bytes=10**9, flush_s=60, background_flush=False,
                           max_buffer_bytes=100)
    with caplog.at_level(logging.WARNING, logger="code0.storage.gcs"):
        for i in range(30):
            b.append_log("r4", f"line-{i:03d}")      # 9 bytes each → 270 bytes appended
    buf = b._bufs["r4"]
    assert buf.size <= 100 and buf.dropped == 30 - len(buf.lines) > 0
    assert any(r.message == "stream_log_lines_dropped" for r in caplog.records)
    b.flush_log("r4")
    kept = b.read_log("r4").decode().split()
    assert kept == [f"line-{i:03d}" for i in range(30 - len(kept), 30)]   # newest kept, in order


def test_failed_batch_is_put_back_before_newer_lines_and_trimmed(gcs_bucket_factory, fake_gcs):
    b = gcs_bucket_factory(chunk_bytes=10**9, flush_s=60, background_flush=False,
                           retry=_fast_fail_retry(), max_buffer_bytes=40)
    for i in range(3):
        b.append_log("r5", f"old-{i}")               # 6 bytes each
    fake_gcs.fail_next(1000, status=503)
    with pytest.raises(StorageError):
        b.flush_log("r5")
    for i in range(5):
        b.append_log("r5", f"new-{i}")
    fake_gcs._fail.clear()
    b.flush_log("r5")
    log = b.read_log("r5").decode().split()
    assert log == sorted(log, key=lambda x: (x.startswith("new"), x)) and log[-1] == "new-4"
    assert sum(len(x) + 1 for x in log) <= 40 and b._bufs["r5"].dropped > 0


def test_an_old_flusher_does_not_clear_a_newer_one(gcs_bucket_factory):
    import threading

    b = gcs_bucket_factory(chunk_bytes=1, flush_s=60)
    newer = threading.Thread(target=lambda: None)
    b._flusher = newer                       # a newer flusher owns the slot
    done = threading.Event()

    def old():
        b._flush_loop()                      # nothing buffered → exits at once, as an old flusher would
        done.set()

    b._stop.clear()
    b._wake.set()
    t = threading.Thread(target=old, daemon=True)
    t.start()
    assert done.wait(5)
    assert b._flusher is newer
