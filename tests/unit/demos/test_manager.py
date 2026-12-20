"""DemoManager state machine with a fake launcher (no real processes): single start, broken
window + retry, LRU eviction order, idle reaping, shutdown."""

from __future__ import annotations

import asyncio
import subprocess
import sys

import pytest

from code0.demos import launcher, manager as mgr
from code0.demos.manifest import Manifest

IDS = ["b_aaaaaaaaaa", "b_bbbbbbbbbb", "b_cccccccccc"]


class FakeLauncher:
    def __init__(self, monkeypatch, fail_prepare=None):
        self.prepared, self.started, self.stopped = [], [], []
        self.fail_prepare = fail_prepare
        monkeypatch.setattr(launcher, "prepare", self.prepare)
        monkeypatch.setattr(launcher, "start", self.start)
        monkeypatch.setattr(launcher, "stop", self.stop)

        async def healthy(_self, st):
            return True

        monkeypatch.setattr(mgr.DemoManager, "_wait_healthy", healthy)

    def prepare(self, build_id, storage, dest):
        self.prepared.append(build_id)
        if self.fail_prepare:
            raise self.fail_prepare
        dest.mkdir(parents=True, exist_ok=True)
        return Manifest(version=1, kind="asgi", app="a:b")

    def start(self, build_id, dir, manifest, port, legacy=None):
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                             start_new_session=True)
        self.started.append(build_id)
        return launcher.DemoProcess(build_id, port, p, dir, manifest.kind)

    def stop(self, proc, grace_s=5.0):
        self.stopped.append(proc.build_id)
        proc.popen.kill()
        proc.popen.wait()


def _manager(tmp_path, **kw):
    kw.setdefault("max_running", 3)
    kw.setdefault("idle_s", 60)
    return mgr.DemoManager(demos_dir=tmp_path / "demos", storage=None, is_ready=lambda b: b in IDS,
                           **kw)


async def _settle(m, build_id):
    st = m.states[build_id]
    await st.task
    return m.states.get(build_id)


async def test_concurrent_lookups_start_once(tmp_path, monkeypatch):
    fake = FakeLauncher(monkeypatch)
    m = _manager(tmp_path)
    looks = await asyncio.gather(*[m.lookup(IDS[0]) for _ in range(10)])
    assert {lk.kind for lk in looks} == {"starting"}
    st = await _settle(m, IDS[0])
    assert st.status == "running" and fake.started == [IDS[0]] and m.start_count[IDS[0]] == 1
    assert (await m.lookup(IDS[0])).kind == "running"
    await m.close()
    assert fake.stopped == [IDS[0]] and m.states == {}


async def test_not_ready_is_404_without_starting(tmp_path, monkeypatch):
    fake = FakeLauncher(monkeypatch)
    m = _manager(tmp_path)
    look = await m.lookup("b_zzzzzzzzzz")
    assert look.kind == "error" and look.status == 404 and fake.prepared == []


async def test_install_failure_is_broken_then_retried(tmp_path, monkeypatch):
    fake = FakeLauncher(monkeypatch, fail_prepare=launcher.InstallError("installing failed", "E: boom"))
    m = _manager(tmp_path)
    await m.lookup(IDS[0])
    st = await _settle(m, IDS[0])
    assert st.status == "broken"
    look = await m.lookup(IDS[0])
    assert (look.kind, look.status, look.log_tail) == ("error", 503, "E: boom")
    assert fake.prepared == [IDS[0]]  # no retry inside the window
    st.broken_until = 0  # the 5-minute window has passed
    fake.fail_prepare = None
    assert (await m.lookup(IDS[0])).kind == "starting"
    assert (await _settle(m, IDS[0])).status == "running" and m.start_count[IDS[0]] == 2
    await m.close()


async def test_lru_eviction_stops_least_recently_hit(tmp_path, monkeypatch):
    fake = FakeLauncher(monkeypatch)
    m = _manager(tmp_path, max_running=2)
    for bid in IDS[:2]:
        await m.lookup(bid)
        await _settle(m, bid)
    await m.lookup(IDS[0])  # A is now more recent than B
    await m.lookup(IDS[2])
    await _settle(m, IDS[2])
    assert fake.stopped == [IDS[1]]
    assert sorted(m.states) == sorted([IDS[0], IDS[2]])
    await m.close()


async def test_reap_stops_idle_and_dead(tmp_path, monkeypatch):
    fake = FakeLauncher(monkeypatch)
    m = _manager(tmp_path, idle_s=0.05)
    assert m.reaper_interval() == 0.5
    await m.lookup(IDS[0])
    await _settle(m, IDS[0])
    await m.lookup(IDS[1])
    await _settle(m, IDS[1])
    m.states[IDS[1]].proc.popen.kill()
    m.states[IDS[1]].proc.popen.wait()
    m.states[IDS[1]].last_hit += 100  # recent, but dead
    await asyncio.sleep(0.1)
    assert sorted(await m.reap()) == sorted(IDS[:2])
    assert m.states == {} and not (tmp_path / "demos" / IDS[0]).exists()
