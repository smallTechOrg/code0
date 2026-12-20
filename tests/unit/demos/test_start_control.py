"""Slice 5C — demo start control (H1, L5; spec/architecture.md → "Demo start control").

Fake launcher (no real MVP); ``prepare`` can block on a ``threading.Event`` so the tests can hold starts
mid-flight and look at the manager from the outside:

- at most ``max_running`` prepares at once (``asyncio.Semaphore``), at most ``max_running`` demos run;
- queued starts answer "starting" (the "Starting demo…" page through the app);
- blocking work runs on the manager's own executor, so the loop's default executor (which the service's
  dispatcher/intake/outbox share in one local process) is never starved;
- per-IP first-hit limit (429), queue cap (503 busy), hits on live demos never limited;
- bounded ``states`` / start counter after thousands of broken builds;
- (F2) per-IP lookup budget for lookups that ask the source, and the 30 s "no demo" negative cache;
- (F4) no new executor after ``close()``;
- (B1) a forged ``X-Forwarded-For`` through a real uvicorn server never escapes the per-IP limits.
"""

from __future__ import annotations

import asyncio
import contextlib
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
import uvicorn

from code0.demos import launcher, manager as mgr
from code0.demos.manifest import Manifest
from code0.demos.source import DemoTarget

def bid(n: int) -> str:
    """A valid build id (``b_`` + 10 base32 chars) for ``n``."""
    chars = "abcdefghijklmnopqrstuvwxyz234567"
    out = ""
    for _ in range(10):
        out = chars[n % 32] + out
        n //= 32
    return "b_" + out


class BlockingLauncher:
    """Fake launcher whose ``prepare`` blocks on ``gate`` (a ``threading.Event``) and counts how many
    prepares and demo processes are alive at once."""

    def __init__(self, monkeypatch, *, block: bool = True, fail: Exception | None = None):
        self.gate = threading.Event()
        if not block:
            self.gate.set()
        self.fail = fail
        self.lock = threading.Lock()
        self.preparing = self.max_preparing = 0
        self.alive = self.max_alive = 0
        self.prepare_threads: set[str] = set()
        self.started: list[str] = []
        self.stop_gate = threading.Event()     # cleared by a test: ``stop`` holds the process alive
        self.stop_gate.set()                   # (like the real SIGTERM grace) until it is set
        self.stop_calls: list[str] = []
        monkeypatch.setattr(launcher, "prepare", self.prepare)
        monkeypatch.setattr(launcher, "start", self.start)
        monkeypatch.setattr(launcher, "stop", self.stop)

        async def healthy(_self, st):
            return True

        monkeypatch.setattr(mgr.DemoManager, "_wait_healthy", healthy)

    def prepare(self, build_id, storage, dest, ref=None):
        with self.lock:
            self.preparing += 1
            self.max_preparing = max(self.max_preparing, self.preparing)
            self.prepare_threads.add(threading.current_thread().name)
        try:
            assert self.gate.wait(10), "test never released the prepares"
            if self.fail is not None:
                raise self.fail
            dest.mkdir(parents=True, exist_ok=True)
            return Manifest(version=1, kind="asgi", app="a:b")
        finally:
            with self.lock:
                self.preparing -= 1

    def start(self, build_id, dir, manifest, port, legacy=None):
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                             start_new_session=True)
        with self.lock:
            self.alive += 1
            self.max_alive = max(self.max_alive, self.alive)
            self.started.append(build_id)
        return launcher.DemoProcess(build_id, port, p, dir, manifest.kind)

    def stop(self, proc, grace_s=5.0):
        with self.lock:
            self.stop_calls.append(proc.build_id)
        assert self.stop_gate.wait(10), "test never released the stops"
        if proc.popen.poll() is None:
            proc.popen.kill()
            proc.popen.wait()
            with self.lock:
                self.alive -= 1


def _manager(tmp_path, **kw):
    kw.setdefault("max_running", 1)
    kw.setdefault("idle_s", 600)
    return mgr.DemoManager(demos_dir=tmp_path / "demos", storage=None, want_ref=lambda b: None, **kw)


async def _until(cond, timeout=10.0):
    deadline = time.monotonic() + timeout
    while not cond():
        assert time.monotonic() < deadline, "condition never became true"
        await asyncio.sleep(0.01)


@pytest.fixture
def tiny_default_executor():
    """A one-thread default executor: if the manager used it, a blocked prepare would starve every
    ``asyncio.to_thread`` in the loop (what the dispatcher/intake/outbox loops use locally)."""
    pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="default")
    yield pool
    pool.shutdown(wait=False, cancel_futures=True)


# ---- H1: semaphore + dedicated executor ---------------------------------------------------------------


async def test_ten_first_hits_start_one_at_a_time_on_the_demo_executor(tmp_path, monkeypatch,
                                                                    tiny_default_executor):
    asyncio.get_running_loop().set_default_executor(tiny_default_executor)
    fake = BlockingLauncher(monkeypatch)
    m = _manager(tmp_path, max_running=1, first_hits_per_min=100)
    ids = [bid(i) for i in range(10)]

    looks = await asyncio.gather(*[m.lookup(b, client_ip="203.0.113.7") for b in ids])
    assert [lk.kind for lk in looks] == ["starting"] * 10
    await _until(lambda: fake.preparing == 1)
    await asyncio.sleep(0.2)                       # give any wrongly-unbounded start time to show up
    assert fake.preparing == 1 and fake.max_preparing == 1
    queued = [m.states[b] for b in ids if m.states[b].queued]
    assert len(queued) == 9
    for b in ids:                                  # queued and preparing hits both say "starting"
        assert (await m.lookup(b, client_ip="203.0.113.7")).kind == "starting"

    # The loop's default executor is free while prepares block: the service's loops keep running.
    t0 = time.monotonic()
    assert await asyncio.wait_for(asyncio.to_thread(lambda: 1), 1) == 1
    assert time.monotonic() - t0 < 0.1
    assert fake.prepare_threads and all(n.startswith("demo") for n in fake.prepare_threads)

    fake.gate.set()
    await asyncio.wait_for(asyncio.gather(*[m.states[b].task for b in ids if b in m.states]), 15)
    await _until(lambda: len(fake.started) == 10)
    assert fake.max_preparing == 1 and fake.max_alive == 1     # one by one, never more than 1 demo
    assert sorted(fake.started) == sorted(ids)
    running = [s for s in m.states.values() if s.status == "running"]
    assert len(running) == 1 and not any(s.queued for s in m.states.values())
    await m.close()
    assert fake.alive == 0


async def test_max_running_three_never_more_than_three_prepares_or_demos(tmp_path, monkeypatch):
    fake = BlockingLauncher(monkeypatch)
    m = _manager(tmp_path, max_running=3, first_hits_per_min=100)
    ids = [bid(100 + i) for i in range(8)]
    for b in ids:
        await m.lookup(b, client_ip="198.51.100.1")
    await _until(lambda: fake.preparing == 3)
    await asyncio.sleep(0.1)
    assert fake.preparing == 3 and sum(1 for s in m.states.values() if s.queued) == 5
    fake.gate.set()
    await _until(lambda: len(fake.started) == 8)
    await _until(lambda: not any(s.status == "starting" for s in m.states.values()))
    assert fake.max_preparing <= 3 and fake.max_alive <= 3
    assert sum(1 for s in m.states.values() if s.status == "running") == 3
    await m.close()


async def _two_running(m, fake, ids, ip):
    for b in ids:
        await m.lookup(b, client_ip=ip)
    fake.gate.set()
    await _until(lambda: all(b in m.states and m.states[b].status == "running" for b in ids))
    for i, b in enumerate(ids):                       # ids[0] is the least recently hit
        m.states[b].last_hit = time.monotonic() - 100 + i
    assert fake.alive == 2


async def test_eviction_race_two_starts_never_spawn_beside_a_demo_still_stopping(tmp_path, monkeypatch):
    """(5C fix round 2) start A evicts R1, whose stop is held (SIGTERM grace); start B must not count
    R1 as gone: it evicts R2 too and spawns only once a process is really gone — never 3 alive."""
    fake = BlockingLauncher(monkeypatch)
    m = _manager(tmp_path, max_running=2, first_hits_per_min=100)
    r1, r2, a, b = bid(700), bid(701), bid(702), bid(703)
    await _two_running(m, fake, [r1, r2], "198.51.100.70")
    fake.stop_gate.clear()
    await m.lookup(a, client_ip="198.51.100.71")
    await m.lookup(b, client_ip="198.51.100.72")
    # Both starts hold a slot and reached eviction: two stops held, or (the bug) a third process.
    await _until(lambda: len(fake.stop_calls) == 2 or fake.max_alive > 2)
    await asyncio.sleep(0.2)                        # room for a wrongly-early spawn to show up
    assert fake.max_alive == 2 and sorted(fake.stop_calls) == sorted([r1, r2])
    assert m.states[r1].status == m.states[r2].status == "stopping"
    assert sorted(fake.started) == sorted([r1, r2])
    assert m.states[a].status == m.states[b].status == "starting"   # hits see the starting page
    fake.stop_gate.set()
    await asyncio.wait_for(asyncio.gather(m.states[a].task, m.states[b].task), 10)
    assert m.states[a].status == m.states[b].status == "running"
    assert r1 not in m.states and r2 not in m.states
    assert fake.max_alive == 2 and fake.alive == 2
    await m.close()
    assert fake.alive == 0


async def test_a_start_waits_for_demos_already_stopping_before_spawning(tmp_path, monkeypatch):
    """Only stopping demos stand in the way (the reaper / a ref change is stopping them): the start
    waits for one of those stops to finish instead of spawning next to their live processes."""
    fake = BlockingLauncher(monkeypatch)
    m = _manager(tmp_path, max_running=2, first_hits_per_min=100)
    r1, r2, a = bid(710), bid(711), bid(712)
    await _two_running(m, fake, [r1, r2], "198.51.100.80")
    fake.stop_gate.clear()
    stops = [asyncio.create_task(m.stop_demo(r)) for r in (r1, r2)]
    await _until(lambda: len(fake.stop_calls) == 2)
    await m.lookup(a, client_ip="198.51.100.81")
    await asyncio.sleep(0.3)                        # prepare done; the start is waiting on the stops
    assert sorted(fake.started) == sorted([r1, r2]) and fake.max_alive == 2
    assert m.states[a].status == "starting" and not m.states[a].queued
    assert len(fake.stop_calls) == 2                # it waited: it did not try to stop them again
    fake.stop_gate.set()
    await asyncio.wait_for(asyncio.gather(m.states[a].task, *stops), 10)
    assert m.states[a].status == "running" and fake.max_alive == 2 and fake.alive == 1
    await m.close()


async def test_lock_is_read_on_the_demo_executor_never_the_event_loop(tmp_path, monkeypatch):
    """(5C fix round 2) ``server_in_lock`` (uv.lock read + TOML parse) runs on a ``demo`` executor thread;
    the real ``launcher.start`` (spawned in-loop) gets ``legacy`` decided and never reads the lock."""
    loop_thread = threading.current_thread()
    lock_text = (
        'version = 1\n\n[[package]]\nname = "mvp"\nversion = "0.1.0"\nsource = { virtual = "." }\n'
        'dependencies = [{ name = "uvicorn" }]\n\n[[package]]\nname = "uvicorn"\nversion = "1.0"\n')

    def prepare(build_id, storage, dest, ref=None):
        dest.mkdir(parents=True, exist_ok=True)
        (dest / "uv.lock").write_text(lock_text)
        return Manifest(version=1, kind="asgi", app="a:b")

    threads: list[tuple[str, threading.Thread]] = []
    real_in_lock, real_tomllib, real_start = launcher.server_in_lock, launcher.tomllib, launcher.start

    def in_lock(*a, **kw):
        threads.append(("server_in_lock", threading.current_thread()))
        return real_in_lock(*a, **kw)

    class RecordingToml:
        TOMLDecodeError = real_tomllib.TOMLDecodeError

        @staticmethod
        def loads(text):
            threads.append(("tomllib.loads", threading.current_thread()))
            return real_tomllib.loads(text)

    legacies = []

    def start(*a, **kw):
        legacies.append(kw.get("legacy"))
        assert threading.current_thread() is loop_thread     # the spawn itself stays in-loop
        return real_start(*a, **kw)

    async def healthy(_self, st):
        return True

    monkeypatch.setattr(launcher, "prepare", prepare)
    monkeypatch.setattr(launcher, "server_in_lock", in_lock)
    monkeypatch.setattr(launcher, "tomllib", RecordingToml)
    monkeypatch.setattr(launcher, "start", start)
    # the real start spawns a sleeper instead of uv (extra argv is ignored by ``python -c``)
    monkeypatch.setattr(launcher, "uv_argv", lambda: [sys.executable, "-c", "import time; time.sleep(30)"])
    monkeypatch.setattr(mgr.DemoManager, "_wait_healthy", healthy)
    m = _manager(tmp_path, max_running=1)
    b = bid(720)
    await m.lookup(b, client_ip="198.51.100.90")
    await asyncio.wait_for(m.states[b].task, 10)
    assert m.states[b].status == "running" and m.states[b].proc.popen.poll() is None
    assert legacies == [False]                                 # decided: the lock carries uvicorn
    assert [name for name, _ in threads] == ["server_in_lock", "tomllib.loads"]
    assert all(t is not loop_thread and t.name.startswith("demo") for _, t in threads)
    await m.close()


async def test_a_failed_start_releases_its_slot(tmp_path, monkeypatch):
    fake = BlockingLauncher(monkeypatch, block=False, fail=launcher.InstallError("install failed", "E"))
    m = _manager(tmp_path, max_running=1)
    a, b = bid(200), bid(201)
    await m.lookup(a, client_ip="192.0.2.1")
    await m.lookup(b, client_ip="192.0.2.1")
    await asyncio.wait_for(asyncio.gather(m.states[a].task, m.states[b].task), 5)
    assert m.states[a].status == m.states[b].status == "broken"
    fake.fail = None
    c = bid(202)
    await m.lookup(c, client_ip="192.0.2.1")
    await asyncio.wait_for(m.states[c].task, 5)
    assert m.states[c].status == "running"
    await m.close()


async def test_close_while_starts_are_queued_leaves_nothing_behind(tmp_path, monkeypatch):
    fake = BlockingLauncher(monkeypatch)
    m = _manager(tmp_path, max_running=1, first_hits_per_min=100)
    for i in range(4):
        await m.lookup(bid(300 + i), client_ip="192.0.2.9")
    await _until(lambda: fake.preparing == 1)
    closing = asyncio.create_task(m.close())
    await asyncio.sleep(0.05)
    fake.gate.set()                                # the blocked prepare returns into a closed manager
    await asyncio.wait_for(closing, 10)
    assert m.states == {} and fake.alive == 0 and fake.started == []
    assert (await m.lookup(bid(399), client_ip="192.0.2.9")).status == 503


# ---- per-IP first-hit limit + queue cap ---------------------------------------------------------------


async def test_per_ip_first_hit_limit(tmp_path, monkeypatch):
    fake = BlockingLauncher(monkeypatch, block=False)
    m = _manager(tmp_path, max_running=10)                   # default: 6 new starts per IP per minute
    assert m.first_hits_per_min == 6
    ip = "203.0.113.50"
    for i in range(6):
        assert (await m.lookup(bid(400 + i), client_ip=ip)).kind == "starting"
    seventh = await m.lookup(bid(406), client_ip=ip)
    assert (seventh.kind, seventh.status) == ("limited", 429)
    assert bid(406) not in m.states
    # another IP is allowed
    assert (await m.lookup(bid(407), client_ip="203.0.113.51")).kind == "starting"
    # hits on starting / running demos from the limited IP are never limited
    await _until(lambda: all(m.states[bid(400 + i)].status == "running" for i in range(6)))
    for _ in range(20):
        assert (await m.lookup(bid(400), client_ip=ip)).kind == "running"
    # a build with no demo does not consume the budget (and an over-limit IP never reaches the source)
    asked = []
    m.want_ref = lambda b: asked.append(b) or False
    assert (await m.lookup(bid(408), client_ip=ip)).status == 429 and asked == []
    # the window slides: a minute later the IP may start again
    m._limiter.window_s = 0.0
    m.want_ref = lambda b: None
    assert (await m.lookup(bid(409), client_ip=ip)).kind == "starting"
    # Count spawns only once every allowed start has really spawned: ``close()`` cancels starts still
    # in flight, so counting after it (under CPU load) undercounts.
    allowed = [bid(400 + i) for i in range(6)] + [bid(407), bid(409)]
    await _until(lambda: all(b in m.states and m.states[b].status == "running" for b in allowed))
    assert sorted(fake.started) == sorted(allowed)            # never 406 or 408 (the limited hits)
    await m.close()
    assert fake.alive == 0


async def test_concurrent_first_hits_from_one_ip_cannot_exceed_the_limit(tmp_path, monkeypatch):
    BlockingLauncher(monkeypatch)
    m = _manager(tmp_path, max_running=1, first_hits_per_min=3)
    looks = await asyncio.gather(*[m.lookup(bid(500 + i), client_ip="198.51.100.9") for i in range(8)])
    assert sorted(lk.kind for lk in looks) == ["limited"] * 5 + ["starting"] * 3
    await m.close()


def test_limiter_lru_is_bounded():
    lim = mgr.FirstHitLimiter(per_min=1, max_ips=4)
    for i in range(10):
        assert lim.allow(f"10.0.0.{i}") and lim.record(f"10.0.0.{i}") is None
    assert len(lim) == 4
    assert not lim.allow("10.0.0.9") and lim.allow("10.0.0.0")   # the oldest IPs were forgotten


async def test_queue_cap_13th_queued_start_is_busy(tmp_path, monkeypatch):
    fake = BlockingLauncher(monkeypatch)
    m = _manager(tmp_path, max_running=1, first_hits_per_min=100)
    assert m.max_queued == 12
    ids = [bid(600 + i) for i in range(14)]
    looks = [await m.lookup(b, client_ip=f"192.0.2.{i}") for i, b in enumerate(ids)]
    # 1 holds the start slot + 12 queued; the 13th queued start is refused
    assert [lk.kind for lk in looks[:13]] == ["starting"] * 13
    busy = looks[13]
    assert (busy.kind, busy.status) == ("busy", 503) and ids[13] not in m.states
    await _until(lambda: fake.preparing == 1)
    assert sum(1 for s in m.states.values() if s.queued) == 12
    # hits on queued demos are still "starting", never busy
    assert (await m.lookup(ids[5], client_ip="192.0.2.200")).kind == "starting"
    fake.gate.set()
    await _until(lambda: len(fake.started) == 13)
    assert (await m.lookup(ids[13], client_ip="192.0.2.13")).kind == "starting"   # room again
    await m.close()


# ---- F2: per-IP lookup budget + "no demo" negative cache ----------------------------------------------


class CountingSource:
    """A ``DemoSource`` that knows only ``known`` build ids and counts every call."""

    def __init__(self, known=()):
        self.known = set(known)
        self.calls: list[str] = []

    async def resolve(self, build_id, *, with_bundle):
        self.calls.append(build_id)
        if build_id not in self.known:
            return None
        return DemoTarget(build_id=build_id, ref=None, kind="main", bundle=None)


def _sourced(tmp_path, source, **kw):
    kw.setdefault("max_running", 3)
    kw.setdefault("idle_s", 600)
    return mgr.DemoManager(demos_dir=tmp_path / "demos", source=source, **kw)


async def test_lookup_budget_31st_unknown_build_is_429_without_asking_the_source(tmp_path):
    src = CountingSource()
    m = _sourced(tmp_path, src)
    assert m.lookups_per_min == 30
    ip = "203.0.113.60"
    looks = [await m.lookup(bid(1200 + i), client_ip=ip) for i in range(31)]
    assert [lk.status for lk in looks[:30]] == [404] * 30
    assert (looks[30].kind, looks[30].status, looks[30].reason) == ("limited", 429, mgr.RATE_LIMITED)
    assert len(src.calls) == 30 and bid(1230) not in src.calls
    # another IP is unaffected
    other = await m.lookup(bid(1231), client_ip="203.0.113.61")
    assert other.status == 404 and src.calls[-1] == bid(1231)
    # an already cached "no demo" is still answered (not counted, no source call)
    assert (await m.lookup(bid(1200), client_ip=ip)).status == 404 and len(src.calls) == 31
    # the window slides
    m._lookup_limiter.window_s = 0.0
    assert (await m.lookup(bid(1232), client_ip=ip)).status == 404 and src.calls[-1] == bid(1232)
    await m.close()


async def test_no_demo_answer_is_cached_per_build_for_30s(tmp_path):
    src = CountingSource()
    m = _sourced(tmp_path, src, lookups_per_min=2)
    assert m.no_demo.ttl_s == mgr.NO_DEMO_TTL_S == 30.0
    unknown = bid(1300)
    for _ in range(40):                       # cached 404s are neither asked nor counted
        look = await m.lookup(unknown, client_ip="198.51.100.30")
        assert (look.status, look.reason) == (404, "No demo for this build")
    assert src.calls == [unknown]
    # past the TTL the source is asked again
    m.no_demo._until[unknown] = 0.0
    assert (await m.lookup(unknown, client_ip="198.51.100.30")).status == 404
    assert src.calls == [unknown, unknown]
    # a source error is never cached
    src.calls.clear()
    from code0.demos.source import DemoSourceError

    async def down(build_id, *, with_bundle):
        src.calls.append(build_id)
        raise DemoSourceError("down")

    src.resolve = down
    flaky = bid(1301)
    assert (await m.lookup(flaky, client_ip="198.51.100.31")).status == 503
    assert flaky not in m.no_demo
    await m.close()


def test_no_demo_cache_is_bounded():
    cache = mgr.NoDemoCache(maxlen=4)
    assert mgr.MAX_NO_DEMO == 4096
    for i in range(10):
        cache.add(bid(i))
    assert len(cache) == 4
    assert bid(9) in cache and bid(0) not in cache      # the oldest were forgotten


async def test_running_and_starting_demos_never_count_against_the_lookup_budget(tmp_path, monkeypatch):
    fake = BlockingLauncher(monkeypatch)
    live, waiting = bid(1400), bid(1401)
    src = CountingSource(known={live, waiting})
    m = _sourced(tmp_path, src, max_running=2, lookups_per_min=3)
    ip = "192.0.2.140"
    assert (await m.lookup(live, client_ip=ip)).kind == "starting"
    assert (await m.lookup(waiting, client_ip=ip)).kind == "starting"
    await _until(lambda: fake.preparing == 2)
    for _ in range(50):                       # hits on starting demos: never asked, never counted
        assert (await m.lookup(live, client_ip=ip)).kind == "starting"
        assert (await m.lookup(waiting, client_ip=ip)).kind == "starting"
    fake.gate.set()
    await _until(lambda: m.states[live].status == m.states[waiting].status == "running")
    for _ in range(50):
        assert (await m.lookup(live, client_ip=ip)).kind == "running"
        assert (await m.lookup(waiting, client_ip=ip)).kind == "running"
    assert src.calls == [live, waiting]
    # 2 of 3 used: one more lookup asks the source, the next is over budget
    assert (await m.lookup(bid(1402), client_ip=ip)).status == 404
    assert (await m.lookup(bid(1403), client_ip=ip)).status == 429
    assert src.calls == [live, waiting, bid(1402)]
    await m.close()


async def test_app_lookup_budget_answers_the_429_page_and_json(tmp_path):
    from code0.demos.app import create_demos_app

    src = CountingSource()
    m = _sourced(tmp_path, src, lookups_per_min=2)
    app = create_demos_app(src)
    app.state.demos = m
    transport = httpx.ASGITransport(app=app, client=("203.0.113.70", 4000))
    async with httpx.AsyncClient(transport=transport, base_url="http://demos.test") as c:
        for i in range(2):
            assert (await c.get(f"/apps/{bid(1500 + i)}/")).status_code == 404
        page = await c.get(f"/apps/{bid(1502)}/", headers={"Accept": "text/html"})
        assert page.status_code == 429 and page.headers["retry-after"] == "60"
        assert mgr.RATE_LIMITED in page.text and "sandbox" in page.headers["content-security-policy"]
        j = await c.get(f"/apps/{bid(1503)}/x", headers={"Accept": "application/json"})
        assert j.status_code == 429 and j.json()["error"]["code"] == "rate_limited"
        assert j.headers["retry-after"] == "60"
    assert len(src.calls) == 2
    await m.close()


# ---- F4: no executor after close ------------------------------------------------------------------------


async def test_executor_is_not_recreated_after_close(tmp_path, monkeypatch):
    BlockingLauncher(monkeypatch, block=False)
    m = _manager(tmp_path)
    await m.lookup(bid(1600), client_ip="192.0.2.160")
    await m.states[bid(1600)].task
    assert m._executor is not None
    await m.close()
    assert m._executor is None
    with pytest.raises(RuntimeError, match="closed"):
        m.executor
    assert m._executor is None
    with pytest.raises(RuntimeError):
        await m._blocking(lambda: None)
    # a manager closed before it ever made a pool refuses too
    fresh = _manager(tmp_path)
    await fresh.close()
    with pytest.raises(RuntimeError):
        fresh.executor


# ---- L5: bounded counters and states ------------------------------------------------------------------


async def test_two_thousand_broken_builds_keep_states_and_counter_bounded(tmp_path, monkeypatch):
    BlockingLauncher(monkeypatch, block=False, fail=launcher.InstallError("install failed", "E"))
    m = _manager(tmp_path, max_running=3, first_hits_per_min=10_000, max_queued=10_000,
                 lookups_per_min=10_000)
    for i in range(2000):
        b = bid(10_000 + i)
        await m.lookup(b, client_ip="192.0.2.77")
        st = m.states.get(b)
        if st is not None and st.task is not None:
            await st.task
    assert len(m.states) <= mgr.MAX_STATES == 1024
    assert len(m.start_count) <= 1024
    assert all(s.status == "broken" for s in m.states.values())
    assert bid(10_000 + 1999) in m.states and bid(10_000) not in m.states   # oldest dropped first
    await m.close()


async def test_states_cap_never_drops_running_or_starting(tmp_path, monkeypatch):
    fake = BlockingLauncher(monkeypatch, block=False)
    monkeypatch.setattr(mgr, "MAX_STATES", 5)
    m = _manager(tmp_path, max_running=2, first_hits_per_min=10_000)
    keep = [bid(700), bid(701)]
    for b in keep:
        await m.lookup(b, client_ip="192.0.2.1")
        await m.states[b].task
    fake.fail = launcher.InstallError("install failed", "E")
    for i in range(10):
        b = bid(710 + i)
        await m.lookup(b, client_ip="192.0.2.1")
        await m.states[b].task
    assert len(m.states) <= 5
    assert all(m.states[b].status == "running" for b in keep)
    await m.close()


async def test_reaper_drops_expired_broken_states(tmp_path, monkeypatch):
    BlockingLauncher(monkeypatch, block=False, fail=launcher.InstallError("install failed", "E"))
    m = _manager(tmp_path)
    a, b = bid(800), bid(801)
    for x in (a, b):
        await m.lookup(x, client_ip="192.0.2.1")
        await m.states[x].task
    m.states[a].broken_until = 0                  # its retry window passed
    await m.reap()
    assert a not in m.states and m.states[b].status == "broken"
    await m.close()


def test_bounded_counter():
    c = mgr.BoundedCounter(maxlen=3)
    for k in "abcab":
        c.incr(k)
    c.incr("d")
    assert dict(c) == {"a": 2, "b": 2, "d": 1} and len(c) == 3


# ---- the demos app: pages and client IP ---------------------------------------------------------------


class _Source:
    async def resolve(self, build_id, *, with_bundle):
        return DemoTarget(build_id=build_id, ref=None, kind="main", bundle=None)


def _app(m):
    from code0.demos.app import create_demos_app

    app = create_demos_app(_Source())
    app.state.demos = m
    return app


async def test_app_pages_for_queued_limited_and_busy(tmp_path, monkeypatch):
    fake = BlockingLauncher(monkeypatch)
    m = _manager(tmp_path, max_running=1, first_hits_per_min=2, max_queued=1)
    transport = httpx.ASGITransport(app=_app(m), client=("203.0.113.9", 4000))
    html = {"Accept": "text/html"}
    async with httpx.AsyncClient(transport=transport, base_url="http://demos.test") as c:
        r1 = await c.get(f"/apps/{bid(900)}/", headers=html)
        r2 = await c.get(f"/apps/{bid(901)}/", headers=html)          # queued
        assert r1.status_code == r2.status_code == 200
        assert "Starting demo" in r2.text and r2.headers["refresh"] == "2"
        api = await c.get(f"/apps/{bid(901)}/api", headers={"Accept": "application/json"})
        assert api.status_code == 503 and api.json()["error"]["code"] == "demo_starting"

        r3 = await c.get(f"/apps/{bid(902)}/", headers=html)          # 3rd start from this IP
        assert r3.status_code == 429
        assert "Too many demos were started from your network. Try again in a minute." in r3.text
        assert "sandbox" in r3.headers["content-security-policy"]
        j = await c.get(f"/apps/{bid(902)}/x", headers={"Accept": "application/json"})
        assert j.status_code == 429 and j.json()["error"]["code"] == "rate_limited"
        assert "retry-after" in j.headers

    other = httpx.ASGITransport(app=_app(m), client=("203.0.113.10", 4000))
    async with httpx.AsyncClient(transport=other, base_url="http://demos.test") as c:
        busy = await c.get(f"/apps/{bid(903)}/", headers=html)        # 1 holding + 1 queued: full
        assert busy.status_code == 503 and busy.headers["retry-after"] == "30"
        assert "Demos are busy right now. Try again in a minute." in busy.text
        assert "sandbox" in busy.headers["content-security-policy"]
        bj = await c.get(f"/apps/{bid(903)}/", headers={"Accept": "application/json"})
        assert bj.status_code == 503 and bj.json()["error"]["code"] == "unavailable"
        assert bj.headers["retry-after"] == "30"
    fake.gate.set()
    await m.close()


@pytest.mark.parametrize("env,xff,peer,expected", [
    ("local", "1.1.1.1, 2.2.2.2", "127.0.0.1", "127.0.0.1"),          # locally: the socket peer
    ("production", "6.6.6.6, 203.0.113.4", "169.254.1.1", "203.0.113.4"),   # Cloud Run: the LAST entry
    ("production", "203.0.113.4", "169.254.1.1", "203.0.113.4"),
    ("production", None, "169.254.1.1", "169.254.1.1"),
    ("production", " , ", "169.254.1.1", "169.254.1.1"),
])
def test_client_ip(monkeypatch, env, xff, peer, expected):
    from types import SimpleNamespace

    from code0.demos import app as demos_app

    monkeypatch.setattr(demos_app, "get_settings", lambda: SimpleNamespace(env=env))
    headers = {"x-forwarded-for": xff} if xff is not None else {}
    req = SimpleNamespace(headers=headers, client=SimpleNamespace(host=peer))
    assert demos_app.client_ip(req) == expected


# ---- B1: a forged X-Forwarded-For through a REAL uvicorn server -----------------------------------------
# The demos server runs uvicorn with ``proxy_headers=False``: uvicorn's ProxyHeadersMiddleware trusts
# 127.0.0.1 by default and would hand the demos app a client-forged ``X-Forwarded-For`` as the peer, so
# every first hit from one local client could look like a new IP. Built with the same config helper
# ``python -m code0`` uses (``code0.__main__.demos_config``).

from code0 import __main__ as entry  # noqa: E402
from code0.config import get_settings  # noqa: E402
from code0.demos.app import create_demos_app  # noqa: E402


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextlib.asynccontextmanager
async def _real_demos_server(m: mgr.DemoManager):
    app = create_demos_app(_Source())
    app.state.demos = m                      # the lifespan keeps (and closes) this manager
    settings = get_settings().model_copy(update={"host": "127.0.0.1"})
    port = _free_port()
    server = uvicorn.Server(entry.demos_config(app, settings, port))
    task = asyncio.create_task(server.serve())
    try:
        for _ in range(500):
            if server.started:
                break
            assert not task.done(), "the demos server failed to start"
            await asyncio.sleep(0.01)
        assert server.started
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False) as c:
            yield c
    finally:
        server.should_exit = True
        await asyncio.wait_for(task, 20)


def test_demos_config_never_trusts_proxy_headers():
    s = get_settings()
    assert entry.demos_config(object(), s, 1).proxy_headers is False


async def test_forged_x_forwarded_for_does_not_bypass_the_first_hit_limit(tmp_path, monkeypatch):
    BlockingLauncher(monkeypatch)            # prepares block: every start stays "starting"
    m = mgr.DemoManager(demos_dir=tmp_path / "demos", storage=None, want_ref=lambda b: None,
                        max_running=1, idle_s=600, max_queued=100)
    assert m.first_hits_per_min == 6
    json_ = {"Accept": "application/json"}
    async with _real_demos_server(m) as c:
        for i in range(6):                   # six first hits, each claiming a different client IP
            r = await c.get(f"/apps/{bid(1000 + i)}/", headers={**json_,
                                                                "X-Forwarded-For": f"198.51.100.{i}"})
            assert r.status_code == 503 and r.json()["error"]["code"] == "demo_starting", r.text
        seventh = await c.get(f"/apps/{bid(1006)}/", headers={**json_, "X-Forwarded-For": "198.51.100.77"})
        assert seventh.status_code == 429 and seventh.json()["error"]["code"] == "rate_limited"
        assert seventh.headers["retry-after"] == "60"
        no_xff = await c.get(f"/apps/{bid(1007)}/", headers=json_)
        assert no_xff.status_code == 429
        # the limit was counted against the real peer, never the forged values
        assert "127.0.0.1" in m._limiter._hits
        assert not any(k.startswith("198.51.100.") for k in m._limiter._hits)
        assert bid(1006) not in m.states and bid(1007) not in m.states


async def test_forged_x_forwarded_for_does_not_bypass_the_lookup_budget(tmp_path, monkeypatch):
    """(F2) the per-IP lookup budget also counts the real peer: unknown builds asked with a fresh forged
    XFF each time still run out at ``lookups_per_min``."""
    asked: list[str] = []
    m = mgr.DemoManager(demos_dir=tmp_path / "demos", storage=None,
                        want_ref=lambda b: asked.append(b) or False, max_running=1, idle_s=600,
                        lookups_per_min=3)
    async with _real_demos_server(m) as c:
        codes = [(await c.get(f"/apps/{bid(1100 + i)}/",
                              headers={"X-Forwarded-For": f"203.0.113.{i}"})).status_code
                 for i in range(4)]
    assert codes == [404, 404, 404, 429] and len(asked) == 3


def test_both_demos_entry_points_use_the_demos_config(monkeypatch):
    """The in-process local demos server and ``python -m code0 demos`` both get ``proxy_headers=False``;
    the service keeps its own config."""
    seen: list[list[uvicorn.Config]] = []

    async def fake_serve_all(configs):
        seen.append(configs)
        return 0

    monkeypatch.setattr(entry, "serve_all", fake_serve_all)
    monkeypatch.setattr(entry, "set_process_role", lambda role: None)
    monkeypatch.setattr(entry, "_settings_or_exit",
                        lambda: get_settings().model_copy(update={"demos_url": None,
                                                                  "demos_port": 8002}))
    entry.main([])
    service, demos = seen[-1]
    assert service.app == "code0.main:app" and service.proxy_headers is True
    assert demos.port == 8002 and demos.proxy_headers is False
    entry.main(["demos"])
    (only,) = seen[-1]
    assert only.proxy_headers is False


async def test_a_cancelled_eviction_keeps_the_victim_counted_until_its_process_is_gone(tmp_path,
                                                                                    monkeypatch):
    """(5C fix round 3) start A evicts R1 with R1's stop held (SIGTERM grace); cancelling A
    (``stop_demo``) cancels the ``_stop(R1)`` it awaits. R1's process is still alive, so R1 must stay
    ``stopping`` until ``launcher.stop`` returns — B must not spawn beside it."""
    fake = BlockingLauncher(monkeypatch, block=False)
    m = _manager(tmp_path, max_running=1, first_hits_per_min=100)
    r1, a, b = bid(900), bid(901), bid(902)
    await m.lookup(r1, client_ip="198.51.100.90")
    await asyncio.wait_for(m.states[r1].task, 10)
    assert m.states[r1].status == "running"
    fake.stop_gate.clear()
    await m.lookup(a, client_ip="198.51.100.91")
    await _until(lambda: len(fake.stop_calls) == 1)
    await asyncio.wait_for(m.stop_demo(a), 10)       # cancels A mid-eviction
    assert a not in m.states
    assert r1 in m.states and m.states[r1].status == "stopping"   # its process is still alive
    assert not m.states[r1].stop_done.is_set()
    await m.lookup(b, client_ip="198.51.100.92")
    await asyncio.sleep(0.3)                          # room for a wrongly-early spawn to show up
    assert fake.started == [r1] and fake.max_alive == 1
    assert m.states[b].status == "starting"
    fake.stop_gate.set()                              # R1's process exits
    await asyncio.wait_for(m.states[b].task, 10)
    assert m.states[b].status == "running" and r1 not in m.states
    assert fake.started == [r1, b] and fake.max_alive == 1 and fake.alive == 1
    assert not (m.demos_dir / r1).exists()            # the victim's dir was still cleaned up
    await asyncio.wait_for(m.close(), 10)
    assert fake.alive == 0 and m.states == {}


async def test_a_stop_that_raises_still_finishes_and_frees_the_slot(tmp_path, monkeypatch):
    fake = BlockingLauncher(monkeypatch, block=False)
    m = _manager(tmp_path, max_running=1, first_hits_per_min=100)
    r1, a = bid(910), bid(911)
    await m.lookup(r1, client_ip="198.51.100.93")
    await asyncio.wait_for(m.states[r1].task, 10)
    st = m.states[r1]
    real_stop = fake.stop

    def failing_stop(proc, grace_s=5.0):
        real_stop(proc, grace_s)                      # the process is gone, then stop errors
        raise OSError("kill failed")

    monkeypatch.setattr(launcher, "stop", failing_stop)
    with pytest.raises(OSError):
        await m.stop_demo(r1)
    assert st.status == "stopped" and st.stop_done.is_set() and r1 not in m.states
    monkeypatch.setattr(launcher, "stop", real_stop)
    await m.lookup(a, client_ip="198.51.100.94")
    await asyncio.wait_for(m.states[a].task, 10)
    assert m.states[a].status == "running" and fake.alive == 1
    await asyncio.wait_for(m.close(), 10)
    assert fake.alive == 0


async def test_a_cancelled_stop_whose_launcher_stop_raises_still_finishes(tmp_path, monkeypatch):
    fake = BlockingLauncher(monkeypatch, block=False)
    m = _manager(tmp_path, max_running=1, first_hits_per_min=100)
    r1 = bid(920)
    await m.lookup(r1, client_ip="198.51.100.95")
    await asyncio.wait_for(m.states[r1].task, 10)
    st = m.states[r1]
    real_stop = fake.stop

    def failing_stop(proc, grace_s=5.0):
        real_stop(proc, grace_s)
        raise OSError("kill failed")

    monkeypatch.setattr(launcher, "stop", failing_stop)
    fake.stop_gate.clear()
    stopping = asyncio.create_task(m.stop_demo(r1))
    await _until(lambda: len(fake.stop_calls) == 1)
    stopping.cancel()
    await asyncio.gather(stopping, return_exceptions=True)
    assert st.status == "stopping" and not st.stop_done.is_set()
    fake.stop_gate.set()
    await asyncio.wait_for(st.stop_done.wait(), 10)
    assert st.status == "stopped" and r1 not in m.states and fake.alive == 0
    await asyncio.wait_for(m.close(), 10)


async def test_a_start_cancelled_twice_keeps_its_own_process_counted_until_it_is_gone(tmp_path,
                                                                                    monkeypatch):
    """(5C fix round 4) start A has spawned and waits for health; a first cancel makes it stop its own
    process (held: SIGTERM grace), a second cancel interrupts that wait. A's process is still alive, so
    A must stay ``stopping`` (counted) until ``launcher.stop`` returns — B must not spawn beside it."""
    fake = BlockingLauncher(monkeypatch, block=False)
    healthy_gate = asyncio.Event()

    async def wait_healthy(_self, st):
        await healthy_gate.wait()
        return True

    monkeypatch.setattr(mgr.DemoManager, "_wait_healthy", wait_healthy)
    m = _manager(tmp_path, max_running=1, first_hits_per_min=100)
    a, b = bid(930), bid(931)
    await m.lookup(a, client_ip="198.51.100.96")
    st_a = m.states[a]
    await _until(lambda: fake.started == [a])
    fake.stop_gate.clear()
    st_a.task.cancel()                                # 1st cancel: A stops its own process...
    await _until(lambda: fake.stop_calls == [a])
    st_a.task.cancel()                                # ...2nd cancel lands while that stop is held
    await asyncio.gather(st_a.task, return_exceptions=True)
    assert st_a.task.cancelled()
    assert m.states.get(a) is st_a and st_a.status == "stopping" and not st_a.stop_done.is_set()
    assert fake.alive == 1
    healthy_gate.set()
    await m.lookup(b, client_ip="198.51.100.97")
    await asyncio.sleep(0.3)                          # room for a wrongly-early spawn to show up
    assert fake.started == [a] and fake.max_alive == 1
    assert m.states[b].status == "starting"
    fake.stop_gate.set()                              # A's process exits
    await asyncio.wait_for(m.states[b].task, 10)
    assert m.states[b].status == "running" and a not in m.states and st_a.status == "stopped"
    assert fake.started == [a, b] and fake.max_alive == 1 and fake.alive == 1
    assert not m.dir_for(st_a).exists()               # A's dir was still cleaned up
    await asyncio.wait_for(m.close(), 10)
    assert fake.alive == 0 and m.states == {}


async def test_a_start_whose_process_fails_health_is_broken_and_its_process_gone(tmp_path,
                                                                                monkeypatch):
    """The failed-health path stops the start's own process through the shielded stop, then keeps the
    state ``broken`` (error page until the retry window) with no process and no dir left."""
    fake = BlockingLauncher(monkeypatch, block=False)

    async def unhealthy(_self, st):
        return False

    monkeypatch.setattr(mgr.DemoManager, "_wait_healthy", unhealthy)
    m = _manager(tmp_path, max_running=1, first_hits_per_min=100)
    a = bid(940)
    await m.lookup(a, client_ip="198.51.100.98")
    st = m.states[a]
    await asyncio.wait_for(st.task, 10)
    assert m.states.get(a) is st and st.status == "broken" and st.proc is None
    assert (st.error_status, st.error_reason) == (502, "The demo failed to start")
    assert fake.stop_calls == [a] and fake.alive == 0 and not m.dir_for(st).exists()
    look = await m.lookup(a, client_ip="198.51.100.98")
    assert (look.kind, look.status) == ("error", 502)
    await asyncio.wait_for(m.close(), 10)


async def test_a_stop_error_racing_the_awaiters_cancel_is_still_logged(tmp_path, monkeypatch, caplog):
    """(5C fix round 4) the stop job raises and the awaiter is cancelled in the same loop turn: the job
    is already done, so nothing is deferred — its exception must still be retrieved and logged."""
    fake = BlockingLauncher(monkeypatch, block=False)
    m = _manager(tmp_path, max_running=1, first_hits_per_min=100)
    r1 = bid(950)
    await m.lookup(r1, client_ip="198.51.100.99")
    await asyncio.wait_for(m.states[r1].task, 10)
    st = m.states[r1]
    real_stop = fake.stop

    def failing_stop(proc, grace_s=5.0):
        real_stop(proc, grace_s)
        raise OSError("kill failed")

    monkeypatch.setattr(launcher, "stop", failing_stop)
    fake.stop_gate.clear()
    stopping = asyncio.create_task(m.stop_demo(r1))
    await _until(lambda: len(fake.stop_calls) == 1)
    fake.stop_gate.set()
    # Block the loop until the stop thread has raised: its result is queued (call_soon_threadsafe)
    # ahead of the cancel's wake-up, so the awaiter sees CancelledError with the job already done.
    deadline = time.monotonic() + 10
    while st.proc.popen.poll() is None and time.monotonic() < deadline:
        time.sleep(0.01)
    time.sleep(0.2)
    stopping.cancel()
    await asyncio.gather(stopping, return_exceptions=True)
    assert st.status == "stopped" and st.stop_done.is_set() and r1 not in m.states
    errors = [r for r in caplog.records if r.getMessage() == "demo_stop_error"]
    assert len(errors) == 1 and isinstance(errors[0].exc_info[1], OSError)
    await asyncio.wait_for(m.close(), 10)


def _fail_first_stop(monkeypatch, fake):
    """``launcher.stop`` kills the process, then raises on its first call only."""
    real_stop, calls = fake.stop, {"n": 0}

    def failing_first(proc, grace_s=5.0):
        real_stop(proc, grace_s)
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("kill failed")

    monkeypatch.setattr(launcher, "stop", failing_first)


async def test_close_stops_every_demo_and_tears_down_when_one_stop_raises(tmp_path, monkeypatch, caplog):
    """(5C fix round 5, B1) a failed stop is logged, never aborts ``close()``: the other demos are still
    stopped and the client/executor teardown still runs."""
    fake = BlockingLauncher(monkeypatch, block=False)
    m = _manager(tmp_path, max_running=3, first_hits_per_min=100)
    ids = [bid(960 + i) for i in range(3)]
    for i in ids:
        await m.lookup(i, client_ip="198.51.100.100")
        await asyncio.wait_for(m.states[i].task, 10)
    assert fake.alive == 3
    _fail_first_stop(monkeypatch, fake)
    await asyncio.wait_for(m.close(), 20)
    assert fake.alive == 0 and m.states == {}
    assert m._executor is None and m._client is None
    errors = [r for r in caplog.records if r.getMessage() == "demo_stop_error"]
    assert len(errors) == 1 and isinstance(errors[0].exc_info[1], OSError)


async def test_reap_reaps_every_idle_demo_when_one_stop_raises(tmp_path, monkeypatch):
    fake = BlockingLauncher(monkeypatch, block=False)
    m = _manager(tmp_path, max_running=3, first_hits_per_min=100, idle_s=600)
    ids = [bid(970 + i) for i in range(3)]
    for i in ids:
        await m.lookup(i, client_ip="198.51.100.101")
        await asyncio.wait_for(m.states[i].task, 10)
    for st in m.states.values():
        st.last_hit = time.monotonic() - 3600
    _fail_first_stop(monkeypatch, fake)
    stopped = await m.reap()
    assert len(fake.stop_calls) == 3 and fake.alive == 0 and m.states == {}
    assert stopped == ids[1:]                          # the failed one is logged, not reported
    await asyncio.wait_for(m.close(), 10)


async def test_a_start_whose_health_check_errors_and_whose_stop_raises_is_broken(tmp_path, monkeypatch):
    """(5C fix round 5) the stop on the unexpected-error path raises: the state ends ``broken`` and the
    start task finishes cleanly (the stop error is logged by ``_stop``)."""
    fake = BlockingLauncher(monkeypatch, block=False)

    async def boom(_self, st):
        raise RuntimeError("health check blew up")

    monkeypatch.setattr(mgr.DemoManager, "_wait_healthy", boom)
    _fail_first_stop(monkeypatch, fake)
    m = _manager(tmp_path, max_running=1, first_hits_per_min=100)
    a = bid(980)
    await m.lookup(a, client_ip="198.51.100.102")
    st = m.states[a]
    await asyncio.gather(st.task, return_exceptions=True)
    assert not st.task.cancelled() and st.task.exception() is None
    assert m.states.get(a) is st and st.status == "broken" and st.proc is None
    assert fake.alive == 0
    await asyncio.wait_for(m.close(), 10)


async def test_a_cancelled_start_whose_stop_raises_stays_cancelled(tmp_path, monkeypatch):
    """(5C fix round 5) cancel a spawned start whose own stop raises: the task ends cancelled (the
    original ``CancelledError``), not with the stop's error."""
    fake = BlockingLauncher(monkeypatch, block=False)

    async def wait_forever(_self, st):
        await asyncio.Event().wait()

    monkeypatch.setattr(mgr.DemoManager, "_wait_healthy", wait_forever)
    _fail_first_stop(monkeypatch, fake)
    m = _manager(tmp_path, max_running=1, first_hits_per_min=100)
    a = bid(990)
    await m.lookup(a, client_ip="198.51.100.103")
    st = m.states[a]
    await _until(lambda: fake.started == [a])
    st.task.cancel()
    await asyncio.gather(st.task, return_exceptions=True)
    assert st.task.cancelled()
    assert st.status == "stopped" and fake.alive == 0 and a not in m.states
    await asyncio.wait_for(m.close(), 10)
