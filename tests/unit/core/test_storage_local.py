import pytest

from code0.storage import LocalBucket, Storage, StorageError, get_storage, reset_storage, stream_key


def test_get_storage_is_local_bucket_under_data_dir(settings):
    s = get_storage()
    assert isinstance(s, LocalBucket) and isinstance(s, Storage)
    assert s.root == settings.data_path / "bucket"
    assert get_storage() is s
    reset_storage()
    assert get_storage() is not s


def test_append_log_appends_lines(tmp_path):
    b = LocalBucket(tmp_path / "bucket")
    b.append_log("b_abc", '{"type":"system"}')
    b.append_log("b_abc", '{"type":"result"}\n')
    assert b.get_bytes(stream_key("b_abc")) == b'{"type":"system"}\n{"type":"result"}\n'


def test_bytes_and_files_round_trip(tmp_path):
    b = LocalBucket(tmp_path / "bucket")
    assert b.get_bytes("builds/x/state.json") is None and not b.exists("builds/x/state.json")
    b.put_bytes("builds/x/state.json", b"{}")
    assert b.exists("builds/x/state.json") and b.get_bytes("builds/x/state.json") == b"{}"
    src = tmp_path / "repo.bundle"
    src.write_bytes(b"bundle")
    b.put_file("builds/x/repo.bundle", src)
    dest = tmp_path / "out" / "r.bundle"
    assert b.get_file("builds/x/repo.bundle", dest) and dest.read_bytes() == b"bundle"
    assert b.get_file("builds/x/missing", tmp_path / "nope") is False


@pytest.mark.parametrize("key", ["../escape", "/abs/path", "a//b", "", "a/./b", "a\\b"])
def test_bad_keys_rejected(tmp_path, key):
    b = LocalBucket(tmp_path / "bucket")
    with pytest.raises(StorageError):
        b.put_bytes(key, b"x")


def test_gcs_not_available_in_phase1(monkeypatch):
    from code0.config import reset_settings

    monkeypatch.setenv("CODE0_STORAGE", "gcs")
    reset_settings()
    reset_storage()
    with pytest.raises(NotImplementedError):
        get_storage()
