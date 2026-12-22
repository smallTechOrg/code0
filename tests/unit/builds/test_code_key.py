"""5H (H2/M7) — ``builds.code.code_key``: a build's code is its ``repo.bundle``, else (revision) its
``base.bundle``; decided from ``bundle_kind`` with no storage call, a NULL resolved once (persisted when
terminal, cached 30 s in-process otherwise)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from code0.builds import code
from code0.storage import StorageError, base_bundle_key, bundle_key


class SpyStorage:
    def __init__(self, present=(), fail=False):
        self.present = set(present)
        self.fail = fail
        self.calls: list[str] = []

    def exists(self, key):
        self.calls.append(key)
        if self.fail:
            raise StorageError("down")
        return key in self.present


class FakeSession:
    def __init__(self):
        self.flushes = 0

    def flush(self):
        self.flushes += 1


def _build(bid="b_codekey001", status="succeeded", kind=None, parent=None):
    return SimpleNamespace(id=bid, status=status, bundle_kind=kind, parent_build_id=parent)


@pytest.fixture(autouse=True)
def _clean_cache():
    code.clear_cache()
    yield
    code.clear_cache()


@pytest.mark.parametrize("kind,expected", [
    ("repo", bundle_key("b_codekey001")), ("base", base_bundle_key("b_codekey001")), ("none", None)])
def test_known_kind_needs_no_storage_call(kind, expected):
    storage = SpyStorage()
    assert code.code_key(FakeSession(), _build(kind=kind, parent="b_parent0001"), storage) == expected
    assert storage.calls == []


def test_null_terminal_repo_is_looked_up_once_and_persisted():
    b, s = _build(), FakeSession()
    storage = SpyStorage(present={bundle_key(b.id)})
    assert code.code_key(s, b, storage) == bundle_key(b.id)
    assert b.bundle_kind == "repo" and s.flushes == 1
    assert storage.calls == [bundle_key(b.id)]
    assert code.code_key(s, b, storage) == bundle_key(b.id)
    assert len(storage.calls) == 1


def test_null_revision_falls_back_to_base_bundle():
    b = _build(status="cancelled", parent="b_parent0001")
    storage = SpyStorage(present={base_bundle_key(b.id)})
    assert code.code_key(FakeSession(), b, storage) == base_bundle_key(b.id)
    assert b.bundle_kind == "base"
    assert storage.calls == [bundle_key(b.id), base_bundle_key(b.id)]


def test_a_first_build_never_reads_a_base_bundle():
    b = _build(status="failed")
    storage = SpyStorage(present={base_bundle_key(b.id)})
    assert code.code_key(FakeSession(), b, storage) is None
    assert b.bundle_kind == "none" and storage.calls == [bundle_key(b.id)]


def test_intake_has_no_code_and_no_lookup():
    storage = SpyStorage(present={bundle_key("b_codekey001")})
    assert code.code_key(FakeSession(), _build(status="intake"), storage) is None
    assert storage.calls == []


def test_non_terminal_unknown_is_cached_for_30_s_and_not_persisted(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(code.time, "monotonic", lambda: clock[0])
    b, s = _build(status="running"), FakeSession()
    storage = SpyStorage()
    assert code.code_key(s, b, storage) is None
    storage.present.add(bundle_key(b.id))
    clock[0] += 29
    assert code.code_key(s, b, storage) is None            # cached
    assert len(storage.calls) == 1 and b.bundle_kind is None and s.flushes == 0
    clock[0] += 2
    assert code.code_key(s, b, storage) == bundle_key(b.id)  # expired → looked up again
    assert len(storage.calls) == 2 and b.bundle_kind is None


def test_storage_error_propagates_and_nothing_is_kept():
    b, s = _build(), FakeSession()
    with pytest.raises(StorageError):
        code.code_key(s, b, SpyStorage(fail=True))
    assert b.bundle_kind is None and s.flushes == 0
    storage = SpyStorage(present={bundle_key(b.id)})
    assert code.code_key(s, b, storage) == bundle_key(b.id)


def test_detached_row_resolves_without_persisting():
    b = _build()
    assert code.code_key(None, b, SpyStorage(present={bundle_key(b.id)})) == bundle_key(b.id)
    assert b.bundle_kind is None


def test_key_for_unknown_kind_is_none():
    assert code.key_for("b_codekey001", None) is None
    assert code.key_for("b_codekey001", "bogus") is None
