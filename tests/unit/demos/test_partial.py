"""Slice 3C — partial demos, units: the gated-commit rule table (spec/data.md → "Partial demo"), the
``demo_ref`` / ``describe`` status table (spec/architecture.md → "Partial demos"), ``launcher`` checking
out a commit, and the ref-aware ``DemoManager`` (fake launcher, no real MVP)."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from code0.demos import launcher, partial
from code0.demos import manager as mgr
from code0.demos.manifest import Manifest

A, B, C = "aaaaaaa", "bbbbbbb", "ccccccc"


def ev(seq, kind, sha=None, title=None, detail=None):
    if detail is None:
        detail = {"sha": sha} if sha else {}
    return SimpleNamespace(seq=seq, kind=kind, detail=detail,
                           title=title or (f"Committed: commit {sha}" if kind == "commit" else kind))


# ---- the gated-commit rule table ------------------------------------------------------------------

RULES = [
    ("no events", [], None),
    ("gate_pass then commit", [ev(1, "gate_pass"), ev(2, "commit", A)], A),
    ("commit without a gate", [ev(1, "commit", A)], None),
    ("gate_fail then commit", [ev(1, "gate_fail"), ev(2, "commit", A)], None),
    ("pass, fail, commit", [ev(1, "gate_pass"), ev(2, "gate_fail"), ev(3, "commit", A)], None),
    ("fail, pass, commit", [ev(1, "gate_fail"), ev(2, "gate_pass"), ev(3, "commit", A)], A),
    ("a commit resets ok: second commit is not gated",
     [ev(1, "gate_pass"), ev(2, "commit", A), ev(3, "commit", B)], A),
    ("pass, A, pass, B → B", [ev(1, "gate_pass"), ev(2, "commit", A), ev(3, "gate_pass"),
                              ev(4, "commit", B)], B),
    ("pass, A, fail, B → A", [ev(1, "gate_pass"), ev(2, "commit", A), ev(3, "gate_fail"),
                              ev(4, "commit", B)], A),
    ("a commit without sha is ignored (does not reset ok)",
     [ev(1, "gate_pass"), ev(2, "commit"), ev(3, "commit", A)], A),
    ("a non-hex sha is ignored", [ev(1, "gate_pass"), ev(2, "commit", "--help"), ev(3, "commit", A)], A),
    ("a non-string sha is ignored",
     [ev(1, "gate_pass"), ev(2, "commit", detail={"sha": 1234567}), ev(3, "commit", A)], A),
    ("other kinds don't matter", [ev(1, "gate_pass"), ev(2, "note"), ev(3, "stage"), ev(4, "commit", A),
                                  ev(5, "failed")], A),
    ("two passes in a row, then commit", [ev(1, "gate_pass"), ev(2, "gate_pass"), ev(3, "commit", A)], A),
    ("only gates", [ev(1, "gate_pass"), ev(2, "gate_fail")], None),
    ("events out of order are walked by seq", [ev(3, "commit", A), ev(1, "gate_pass"), ev(2, "commit", B)],
     B),
]


@pytest.mark.parametrize("name,events,expected", RULES, ids=[r[0] for r in RULES])
def test_last_gated_commit_rule_table(name, events, expected):
    got = partial.last_gated_commit(events)
    assert (got.sha if got else None) == expected


def test_gated_commit_carries_subject_and_seq():
    got = partial.last_gated_commit([ev(1, "gate_pass"),
                                     ev(2, "commit", A, title="Committed: phase-1: grocery MVP")])
    assert got == partial.GatedCommit(sha=A, subject="phase-1: grocery MVP", seq=2)


def test_gated_commit_subject_comes_from_detail_since_the_plain_titles():
    """UI polish round 1: the title drops ``feat:`` ("Saved progress: rooms list"); the full subject
    lives in ``detail.subject`` and is what the partial demo shows."""
    got = partial.last_gated_commit([ev(1, "gate_pass"), ev(2, "commit", title="Saved progress: rooms list",
                                                            detail={"sha": A, "subject": "feat: rooms list"})])
    assert got == partial.GatedCommit(sha=A, subject="feat: rooms list", seq=2)


@pytest.mark.parametrize("title, subject, expected", [
    ("Saved progress: phase-1: grocery MVP", None, "phase-1: grocery MVP"),
    ("Committed: phase-1: grocery MVP", None, "phase-1: grocery MVP"),     # written before the polish
    ("Saved progress: rooms list", "feat: rooms list", "feat: rooms list"),
    ("Saved progress: x", "  ", "x"),
    ("Saved progress", None, "Saved progress"),
    (None, None, ""),
])
def test_subject_of(title, subject, expected):
    assert partial.subject_of(title, subject) == expected


# ---- demo_ref / describe status table ---------------------------------------------------------------


def build(status, demo_status="none", retry_count=0):
    return SimpleNamespace(id="b_aaaaaaaaaa", status=status, demo_status=demo_status,
                           retry_count=retry_count)


class NoSession:
    """Any use of the session fails the test: the cheap path must not query."""

    def __getattr__(self, name):
        raise AssertionError(f"describe/demo_ref used the session ({name}) on the cheap path")


@pytest.mark.parametrize("b,gated,ref", [
    (build("succeeded", "ready"), A, None),                    # main, whatever the events say
    (build("succeeded", "none"), A, False),                    # succeeded but not ready: no demo
    (build("failed"), A, A),                                   # failed: the gated sha
    (build("failed"), None, False),                            # failed without a gated commit
    (build("failed", retry_count=2), A, A),
    (build("queued", retry_count=1), A, A),                    # retrying, not terminal
    (build("running", retry_count=1), A, A),
    (build("waiting", retry_count=1), A, A),
    (build("paused", retry_count=1), None, False),
    (build("running"), A, False),                              # first attempt still running
    (build("queued"), A, False),
    (build("intake"), A, False),
    (build("cancelled", retry_count=1), A, False),             # terminal, not failed
    (build("cancelled"), A, False),
    (build("running", "ready", retry_count=1), A, False),      # demo_status ready but not succeeded
])
def test_demo_ref_and_describe_table(monkeypatch, b, gated, ref):
    calls = []

    def fake_gated(session, build_id):
        calls.append(build_id)
        return partial.GatedCommit(gated, "phase-1: MVP", 9) if gated else None

    monkeypatch.setattr(partial, "gated_commit", fake_gated)
    assert partial.demo_ref(NoSession(), b) == ref
    described = partial.describe(NoSession(), b)
    if isinstance(ref, str):
        assert described == {"url": "http://127.0.0.1:8002/apps/b_aaaaaaaaaa/", "sha": A,  # Phase 5: demos origin
                             "subject": "phase-1: MVP"}
    else:
        assert described is None
    eligible = partial.partial_eligible(b)
    assert len(calls) == (2 if eligible else 0)     # one query per call, only when eligible


# ---- launcher: check out a commit ------------------------------------------------------------------

GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@example.com", "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_CONFIG_NOSYSTEM": "1"}
BID = "b_aaaaaaaaaa"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
                          env={**os.environ, **GIT_ENV}).stdout.strip()


@pytest.fixture
def two_commit_bundle(tmp_path):
    """bundle for BID: main = B (version 2) on top of A (version 1). → (sha A short, sha B short)."""
    from code0.storage import bundle_key, get_storage

    repo = tmp_path / "src"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "page.txt").write_text("version 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "phase-1: v1")
    a = _git(repo, "rev-parse", "--short=7", "HEAD")
    (repo / "page.txt").write_text("version 2 (broken)\n")
    _git(repo, "commit", "-q", "-am", "phase-2: v2")
    b = _git(repo, "rev-parse", "--short=7", "HEAD")
    bundle = tmp_path / "repo.bundle"
    _git(repo, "bundle", "create", str(bundle), "--all")
    get_storage().put_file(bundle_key(BID), bundle)
    return a, b


def test_extract_checks_out_the_ref_detached(tmp_path, two_commit_bundle):
    from code0.storage import get_storage

    a, _b = two_commit_bundle
    dest = tmp_path / "demos" / f"{BID}@{a}"
    launcher.extract(BID, get_storage(), dest, ref=a)
    assert (dest / "page.txt").read_text() == "version 1\n"
    assert _git(dest, "rev-parse", "--short=7", "HEAD") == a
    assert _git(dest, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"   # detached


def test_extract_without_ref_is_main(tmp_path, two_commit_bundle):
    from code0.storage import get_storage

    dest = tmp_path / "demos" / BID
    launcher.extract(BID, get_storage(), dest)
    assert (dest / "page.txt").read_text() == "version 2 (broken)\n"


@pytest.mark.parametrize("ref", ["deadbee", "0000000000", "--help", "HEAD~1", "main", "", "a" * 41,
                                 "abc"])
def test_unknown_or_non_sha_ref_is_commit_not_found(tmp_path, two_commit_bundle, ref):
    from code0.storage import get_storage

    dest = tmp_path / "demos" / f"{BID}@x"
    with pytest.raises(launcher.CommitNotFound) as info:
        launcher.prepare(BID, get_storage(), dest, ref=ref)
    assert info.value.status == 404 and info.value.reason == "commit not found"
    assert not dest.exists()   # nothing half-extracted is left behind


def test_prepare_passes_the_ref_and_installs(tmp_path, two_commit_bundle, monkeypatch):
    from code0.storage import get_storage

    a, _b = two_commit_bundle
    installed = []
    monkeypatch.setattr(launcher, "install", lambda dest: installed.append(dest))
    monkeypatch.setattr(launcher, "load_manifest", lambda dest: Manifest(version=1, kind="asgi", app="a:b"))
    dest = tmp_path / "demos" / f"{BID}@{a}"
    launcher.prepare(BID, get_storage(), dest, ref=a)
    assert installed == [dest] and (dest / "page.txt").read_text() == "version 1\n"


# ---- manager: registry by (build_id, ref) ---------------------------------------------------------


class FakeLauncher:
    def __init__(self, monkeypatch):
        self.prepared: list[tuple[str, str | None, str]] = []
        self.stopped: list[str] = []
        monkeypatch.setattr(launcher, "prepare", self.prepare)
        monkeypatch.setattr(launcher, "start", self.start)
        monkeypatch.setattr(launcher, "stop", self.stop)

        async def healthy(_self, st):
            return True

        monkeypatch.setattr(mgr.DemoManager, "_wait_healthy", healthy)

    def prepare(self, build_id, storage, dest, ref=None):
        self.prepared.append((build_id, ref, dest.name))
        dest.mkdir(parents=True, exist_ok=True)
        return Manifest(version=1, kind="asgi", app="a:b")

    def start(self, build_id, dir, manifest, port, legacy=None):
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                             start_new_session=True)
        return launcher.DemoProcess(build_id, port, p, dir, manifest.kind)

    def stop(self, proc, grace_s=5.0):
        self.stopped.append(proc.dir.name)
        proc.popen.kill()
        proc.popen.wait()


class Wanted:
    def __init__(self, value):
        self.value = value
        self.calls = 0

    def __call__(self, build_id):
        self.calls += 1
        return self.value


def _manager(tmp_path, want, **kw):
    return mgr.DemoManager(demos_dir=tmp_path / "demos", storage=None, max_running=3, idle_s=60,
                           want_ref=want, **kw)


async def _settle(m, build_id):
    await m.states[build_id].task
    return m.states.get(build_id)


async def test_partial_ref_is_prepared_into_its_own_dir(tmp_path, monkeypatch):
    fake = FakeLauncher(monkeypatch)
    m = _manager(tmp_path, Wanted(A))
    assert (await m.lookup(BID)).kind == "starting"
    st = await _settle(m, BID)
    assert (st.status, st.ref) == ("running", A)
    assert fake.prepared == [(BID, A, f"{BID}@{A}")]
    assert (tmp_path / "demos" / f"{BID}@{A}").is_dir()
    await m.close()
    assert not (tmp_path / "demos" / f"{BID}@{A}").exists()


async def test_main_is_prepared_without_ref_and_never_rechecked(tmp_path, monkeypatch):
    fake = FakeLauncher(monkeypatch)
    want = Wanted(None)
    m = _manager(tmp_path, want, ref_recheck_s=0)
    await m.lookup(BID)
    await _settle(m, BID)
    for _ in range(5):
        assert (await m.lookup(BID)).kind == "running"
    assert fake.prepared == [(BID, None, BID)] and want.calls == 1
    await m.close()


async def test_ref_change_restarts_with_the_new_ref(tmp_path, monkeypatch):
    fake = FakeLauncher(monkeypatch)
    want = Wanted(A)
    m = _manager(tmp_path, want, ref_recheck_s=0)
    await m.lookup(BID)
    old = await _settle(m, BID)
    assert (await m.lookup(BID)).kind == "running"      # same ref: keeps running
    assert fake.stopped == []
    want.value = None                                   # the retried build succeeded → main
    assert (await m.lookup(BID)).kind == "starting"
    assert fake.stopped == [f"{BID}@{A}"] and old.status == "stopped"
    new = await _settle(m, BID)
    assert (new.status, new.ref) == ("running", None) and new is not old
    assert fake.prepared[-1] == (BID, None, BID) and m.start_count[BID] == 2
    assert not (tmp_path / "demos" / f"{BID}@{A}").exists()
    await m.close()


async def test_ref_change_to_a_newer_gated_commit(tmp_path, monkeypatch):
    fake = FakeLauncher(monkeypatch)
    want = Wanted(A)
    m = _manager(tmp_path, want, ref_recheck_s=0)
    await m.lookup(BID)
    await _settle(m, BID)
    want.value = B
    await m.lookup(BID)
    assert (await _settle(m, BID)).ref == B
    assert [p[1] for p in fake.prepared] == [A, B]
    await m.close()


async def test_no_demo_any_more_is_404(tmp_path, monkeypatch):
    fake = FakeLauncher(monkeypatch)
    want = Wanted(A)
    m = _manager(tmp_path, want, ref_recheck_s=0)
    await m.lookup(BID)
    await _settle(m, BID)
    want.value = False
    look = await m.lookup(BID)
    assert (look.kind, look.status, look.reason) == ("error", 404, "No demo for this build")
    assert fake.stopped == [f"{BID}@{A}"] and m.states == {}
    await m.close()


async def test_broken_partial_is_replaced_when_the_ref_changes(tmp_path, monkeypatch):
    fake = FakeLauncher(monkeypatch)

    def missing(build_id, storage, dest, ref=None):
        if ref is not None:
            raise launcher.CommitNotFound(ref)
        return FakeLauncher.prepare(fake, build_id, storage, dest, ref)

    monkeypatch.setattr(launcher, "prepare", missing)
    want = Wanted(A)
    m = _manager(tmp_path, want, ref_recheck_s=0)
    await m.lookup(BID)
    st = await _settle(m, BID)
    assert st.status == "broken"
    look = await m.lookup(BID)
    assert (look.kind, look.status, look.reason) == ("error", 404, "No demo for this build")
    want.value = None   # succeeded meanwhile: no 5-minute wait for the broken partial
    assert (await m.lookup(BID)).kind == "starting"
    assert (await _settle(m, BID)).status == "running"
    await m.close()


async def test_recheck_is_rate_limited(tmp_path, monkeypatch):
    FakeLauncher(monkeypatch)
    want = Wanted(A)
    m = _manager(tmp_path, want, ref_recheck_s=3600)
    await m.lookup(BID)
    await _settle(m, BID)
    m.states[BID].ref_checked = float("-inf")   # long ago (not 0: monotonic is time since boot)
    await asyncio.gather(*[m.lookup(BID) for _ in range(10)])
    assert want.calls == 2
    for _ in range(10):
        await m.lookup(BID)
    assert want.calls == 2
    await m.close()


def test_is_ready_still_works_for_phase2_callers(tmp_path):
    m = mgr.DemoManager(demos_dir=tmp_path, storage=None, max_running=1, idle_s=1,
                        is_ready=lambda b: b == BID)
    assert m.want_ref(BID) is None and m.want_ref("b_bbbbbbbbbb") is False


def test_sweep_stale_removes_partial_dirs(tmp_path):
    demos = tmp_path / "demos"
    (demos / f"{BID}@{A}").mkdir(parents=True)
    (demos / f"{BID}@{A}.log").write_text("x")
    m = mgr.DemoManager(demos_dir=demos, storage=None, max_running=1, idle_s=1, want_ref=Wanted(None))
    assert m.sweep_stale() == [f"{BID}@{A}"]
    assert list(demos.iterdir()) == []
