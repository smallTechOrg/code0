"""On-demand demo registry (spec/capabilities/demo-serving.md → Business Rules).

One ``DemoManager`` per demos app (``app.state.demos``, ``demos/app.py``), living in its event loop.
Phase 5 (B1/B2): the manager runs only in the demos app — on its own origin — and never touches the
database: what to serve and the bundle credential come from a ``DemoSource`` (``demos/source.py``,
``GET /internal/demos/{id}`` on the service).

- ``lookup(build_id)`` decides what a request gets: ``running`` (proxy it), ``starting`` (the
  "Starting demo…" page / 503), or ``error`` (404/502/503 page with a log tail).
- The first hit on a stopped demo asks the source (``bundle=1``) and schedules ONE start task (the
  check-and-set has no ``await`` in between, so concurrent first hits start it once).
- Start = ``launcher.prepare`` (the granted bundle via ``GrantedBundleStorage`` →
  ``{data}/demos/<id>/`` + ``uv sync --frozen``, in a thread)
  → ``launcher.start`` on a free port → async health poll. Failures mark the demo ``broken`` for
  ``BROKEN_RETRY_S``; the next hit after that retries.
- The reaper stops demos idle for ``CODE0_DEMO_IDLE_MIN``.
- Stopping kills the process group and deletes the demo directory (demo data is ephemeral).

Phase 5 start control (H1, L5; spec/architecture.md → "Demo start control"):

- ``asyncio.Semaphore(max_running)`` around prepare + spawn + health wait: at most ``max_running``
  prepares at once. A start waiting for it is ``starting`` with ``queued = True`` (the same "Starting
  demo…" page; log ``demo action=queued``). Right before spawning, a start stops least-recently-hit
  running demos until fewer than ``max_running`` processes are live — so at most ``max_running`` run.
  A demo being stopped still counts as live until its process is gone: a start that finds only
  stopping demos in the way waits for one of those stops to finish instead of spawning beside it.
- Whether the MVP's ``uv.lock`` carries its server (``launcher.server_in_lock``: file read + TOML
  parse) is decided on the demo executor right after ``prepare`` and passed to ``launcher.start`` —
  the spawn itself (``Popen``) is the only launcher call made on the loop.
- Every blocking call (``prepare``, ``launcher.stop``, directory cleanup, a sync ``want_ref``) runs on
  the manager's own ``ThreadPoolExecutor(max_running + 2, thread_name_prefix="demo")``, never the loop's
  default executor, so a slow ``uv sync`` can't starve the service's loops sharing a local process.
- A lookup that would create a new start: at most ``CODE0_DEMO_FIRST_HITS_PER_MIN`` per client IP per
  minute (sliding window, LRU of ``MAX_LIMITED_IPS``) → else ``Lookup("limited", 429)``; more than
  ``CODE0_DEMO_MAX_QUEUED`` starts would be waiting → ``Lookup("busy", 503)``. Hits on starting/running
  demos are never limited; ``client_ip=None`` (internal callers) is not limited.
- (F2) A lookup that must ask the source (no running/starting/stopping state for that build, or a broken
  one whose retry window passed) also counts against ``CODE0_DEMO_LOOKUPS_PER_MIN`` per client IP
  (same sliding window/LRU) → else ``Lookup("limited", 429)`` and the source is not called. A "no demo"
  answer is remembered per build id for ``NO_DEMO_TTL_S`` (LRU of ``MAX_NO_DEMO``): a cached 404 never
  calls the source and is not counted.
- L5: ``start_count`` is a ``BoundedCounter`` (≤ ``MAX_STATES`` ids, tests/logs only); ``states`` is
  capped at ``MAX_STATES`` (oldest non-running, non-starting first) and the reaper drops ``broken``
  states whose retry window passed.

Phase 3 (3C, partial demos): what a build serves is a *ref* — ``None`` = ``main``, a sha = a partial
demo of that commit (``demos.partial.demo_ref``). A demo's identity is ``(build_id, ref)``: the state
records its ref and extracts to ``{data}/demos/<id>`` (main) or ``{data}/demos/<id>@<sha>`` (partial).
There is still at most one demo per build (one ``/apps/<id>/``), so ``states`` stays keyed by build id.
A running or broken PARTIAL demo re-asks the source (``bundle=0``) at most every ``ref_recheck_s``;
when the wanted ref differs (the retried build succeeded → ``main``, failed again → a newer gated
commit, or no demo any more) the old process is stopped and the next hit starts the new ref. A ``main`` demo never changes ref
(a succeeded build is terminal), so it costs no extra call.

Without a source (unit tests, Phase 1/2 callers) a sync ``want_ref``/``is_ready`` callable and a
``storage`` stand in for it.
"""

from __future__ import annotations

import asyncio
import functools
import shutil
import time
from collections import OrderedDict, deque
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import httpx

from code0.demos import launcher
from code0.demos.manifest import Manifest
from code0.demos.source import DemoSource, DemoSourceError, DemoTarget, GrantedBundleStorage
from code0.logging import get_logger
from code0.storage.base import Storage

log = get_logger("code0.demos")

BROKEN_RETRY_S = 300.0
START_TIMEOUT_S = 60.0
REF_RECHECK_S = 2.0
UNAVAILABLE = "Demos are unavailable right now"
RATE_LIMITED = "Too many demos were started from your network. Try again in a minute."
BUSY = "Demos are busy right now. Try again in a minute."
FIRST_HITS_PER_MIN = 6      # CODE0_DEMO_FIRST_HITS_PER_MIN default
LOOKUPS_PER_MIN = 30        # CODE0_DEMO_LOOKUPS_PER_MIN default
NO_DEMO_TTL_S = 30.0        # (F2) a "no demo" answer is cached this long per build id
MAX_NO_DEMO = 4096          # (F2) negative cache size (least recently stored forgotten first)
MAX_QUEUED = 12             # CODE0_DEMO_MAX_QUEUED default
MAX_STATES = 1024           # L5: states and the start counter stay this small
MAX_LIMITED_IPS = 4096

Ref = str | None | Literal[False]   # None = main, sha = partial commit, False = no demo


@dataclass
class DemoState:
    build_id: str
    status: str = "starting"           # starting | running | stopping | stopped | broken
    ref: str | None = None             # None = main; a sha = partial demo of that commit
    proc: launcher.DemoProcess | None = None
    manifest: Manifest | None = None
    last_hit: float = field(default_factory=time.monotonic)
    error_status: int = 502
    error_reason: str = ""
    error_tail: str = ""
    broken_until: float = 0.0
    task: asyncio.Task | None = None
    ref_checked: float = field(default_factory=time.monotonic)
    target: DemoTarget | None = None   # what the source answered for this start (bundle grant)
    queued: bool = False               # (Phase 5) starting, but waiting for a start slot
    stop_done: asyncio.Event | None = None   # set once a ``stopping`` demo's process is gone

    @property
    def port(self) -> int | None:
        return self.proc.port if self.proc else None


@dataclass
class Lookup:
    kind: str                           # running | starting | error | limited (429) | busy (503)
    state: DemoState | None = None
    status: int = 200
    reason: str = ""
    log_tail: str = ""


def demo_dir_name(build_id: str, ref: str | None) -> str:
    return build_id if ref is None else f"{build_id}@{ref}"


class BoundedCounter(OrderedDict):
    """(L5) start counts for at most ``maxlen`` build ids (least recently counted forgotten first)."""

    def __init__(self, maxlen: int = MAX_STATES):
        super().__init__()
        self.maxlen = maxlen

    def incr(self, key: str) -> int:
        n = self.pop(key, 0) + 1
        self[key] = n
        while len(self) > self.maxlen:
            self.popitem(last=False)
        return n


class FirstHitLimiter:
    """(H1) sliding-window count of new demo starts per client IP; at most ``max_ips`` IPs remembered
    (least recently seen forgotten first)."""

    def __init__(self, per_min: int, max_ips: int = MAX_LIMITED_IPS, window_s: float = 60.0):
        self.per_min = per_min
        self.max_ips = max_ips
        self.window_s = window_s
        self._hits: OrderedDict[str, deque[float]] = OrderedDict()

    def __len__(self) -> int:
        return len(self._hits)

    def _recent(self, ip: str, now: float) -> deque[float] | None:
        hits = self._hits.get(ip)
        if hits is not None:
            while hits and now - hits[0] >= self.window_s:
                hits.popleft()
        return hits

    def allow(self, ip: str) -> bool:
        hits = self._recent(ip, time.monotonic())
        return hits is None or len(hits) < self.per_min

    def record(self, ip: str) -> None:
        now = time.monotonic()
        hits = self._recent(ip, now)
        if hits is None:
            hits = self._hits[ip] = deque()
        hits.append(now)
        self._hits.move_to_end(ip)
        while len(self._hits) > self.max_ips:
            self._hits.popitem(last=False)


class NoDemoCache:
    """(F2) build ids the source said have no demo, each for ``ttl_s``; at most ``maxlen`` remembered."""

    def __init__(self, ttl_s: float = NO_DEMO_TTL_S, maxlen: int = MAX_NO_DEMO):
        self.ttl_s = ttl_s
        self.maxlen = maxlen
        self._until: OrderedDict[str, float] = OrderedDict()

    def __len__(self) -> int:
        return len(self._until)

    def __contains__(self, build_id: object) -> bool:
        until = self._until.get(build_id)  # type: ignore[arg-type]
        if until is None:
            return False
        if time.monotonic() >= until:
            del self._until[build_id]  # type: ignore[arg-type]
            return False
        return True

    def add(self, build_id: str) -> None:
        self._until.pop(build_id, None)
        self._until[build_id] = time.monotonic() + self.ttl_s
        while len(self._until) > self.maxlen:
            self._until.popitem(last=False)

    def discard(self, build_id: str) -> None:
        self._until.pop(build_id, None)


class DemoManager:
    def __init__(self, *, demos_dir: Path, max_running: int, idle_s: float,
                 storage: Storage | None = None,
                 source: DemoSource | None = None,
                 is_ready: Callable[[str], bool] | None = None,
                 want_ref: Callable[[str], Ref] | None = None,
                 ref_recheck_s: float = REF_RECHECK_S,
                 first_hits_per_min: int = FIRST_HITS_PER_MIN,
                 max_queued: int = MAX_QUEUED,
                 lookups_per_min: int = LOOKUPS_PER_MIN):
        self.demos_dir = Path(demos_dir)
        self.storage = storage
        self.source = source
        self.max_running = max_running
        self.idle_s = idle_s
        if want_ref is None and is_ready is not None:
            # ``is_ready`` (Phase 1/2 callers and tests): ready → main, else no demo
            want_ref = lambda b: None if is_ready(b) else False  # noqa: E731
        if want_ref is None and source is None:
            raise ValueError("DemoManager needs a source (or a want_ref for tests)")
        self.want_ref = want_ref
        self.ref_recheck_s = ref_recheck_s
        self.states: dict[str, DemoState] = {}
        self.start_count = BoundedCounter(MAX_STATES)
        self.first_hits_per_min = first_hits_per_min
        self.max_queued = max_queued
        self._limiter = FirstHitLimiter(first_hits_per_min)
        self.lookups_per_min = lookups_per_min
        self._lookup_limiter = FirstHitLimiter(lookups_per_min)
        self.no_demo = NoDemoCache()
        self._slots = asyncio.Semaphore(max_running)
        self._holding = 0                  # starts holding a slot (prepare → spawn → health)
        self._executor: ThreadPoolExecutor | None = None
        self._executor_shut = False         # (F4) close() shut the pool down: never make a new one
        self._closed = False
        self._reaper: asyncio.Task | None = None
        self._client: httpx.AsyncClient | None = None

    # ---- shared upstream client ------------------------------------------------------------------

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(connect=5.0, read=None, write=60.0, pool=10.0),
                follow_redirects=False, trust_env=False,
                limits=httpx.Limits(max_connections=100, max_keepalive_connections=20))
        return self._client

    # ---- the manager's own executor ----------------------------------------------------------------

    @property
    def executor(self) -> ThreadPoolExecutor:
        """Created on first use; after ``close()`` shut it down, asking for it raises (F4) — a new pool
        would leak threads past the app's shutdown."""
        if self._executor_shut:
            raise RuntimeError("the demo manager is closed")
        if self._executor is None:
            self._executor = ThreadPoolExecutor(max_workers=self.max_running + 2,
                                                thread_name_prefix="demo")
        return self._executor

    async def _blocking(self, fn: Callable, *args, **kwargs):
        """Run a blocking call on the demo executor (never the loop's default one)."""
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self.executor, functools.partial(fn, *args, **kwargs))

    # ---- request path ----------------------------------------------------------------------------

    def dir_for(self, st: DemoState) -> Path:
        return self.demos_dir / demo_dir_name(st.build_id, st.ref)

    async def _want(self, build_id: str, *, with_bundle: bool) -> tuple[Ref, DemoTarget | None]:
        """What to serve: through the source (raises ``DemoSourceError``), else ``want_ref``."""
        if self.source is not None:
            target = await self.source.resolve(build_id, with_bundle=with_bundle)
            return (False, None) if target is None else (target.ref, target)
        return await self._blocking(self.want_ref, build_id), None

    def _storage_for(self, st: DemoState) -> Storage | None:
        if st.target is not None and st.target.bundle is not None:
            return GrantedBundleStorage(st.target,
                                        transport=getattr(self.source, "bundle_transport", None))
        return self.storage

    async def _ref_changed(self, st: DemoState) -> bool:
        """For a running/broken partial demo: re-ask what to serve (rate-limited). On a change the
        old demo is stopped (and forgotten) and True is returned."""
        now = time.monotonic()
        if st.ref is None or st.status not in ("running", "broken") or \
                now - st.ref_checked < self.ref_recheck_s:
            return False
        st.ref_checked = now   # set before the await: concurrent hits re-check once
        try:
            want, _ = await self._want(st.build_id, with_bundle=False)
        except DemoSourceError:
            return False       # the service can't be asked right now: keep serving what runs
        if want is not False and want == st.ref:
            return False
        if self.states.get(st.build_id) is not st or st.status not in ("running", "broken"):
            return False
        log.info("demo", extra={"build_id": st.build_id, "action": "ref_changed", "port": st.port,
                                "ms": 0, "ref": st.ref, "new_ref": want if want is not False else "none"})
        await self._stop(st)
        return True

    def _pending(self) -> int:
        """Starts created but not yet holding a slot."""
        return sum(1 for s in self.states.values() if s.queued and s.status == "starting")

    def _refuse_new_start(self, client_ip: str | None) -> Lookup | None:
        """The per-IP first-hit limit and the queue cap, for a lookup that would create a start."""
        if client_ip is not None and not self._limiter.allow(client_ip):
            log.info("demo", extra={"action": "rate_limited", "port": None, "ms": 0,
                                    "client_ip": client_ip})
            return Lookup("limited", None, 429, RATE_LIMITED)
        waiting_after = self._pending() + 1 - (self.max_running - self._holding)
        if waiting_after > self.max_queued:
            log.warning("demo", extra={"action": "busy", "port": None, "ms": 0,
                                       "queued": self._pending()})
            return Lookup("busy", None, 503, BUSY)
        return None

    async def lookup(self, build_id: str, client_ip: str | None = None) -> Lookup:
        st = self.states.get(build_id)
        if st is not None and await self._ref_changed(st):
            st = self.states.get(build_id)
        now = time.monotonic()
        if st is not None:
            if st.status == "running":
                if st.proc is not None and st.proc.popen.poll() is not None:
                    return await self._crashed(st)
                st.last_hit = now
                return Lookup("running", st)
            if st.status in ("starting", "stopping"):
                st.last_hit = now
                return Lookup("starting", st)
            if st.status == "broken" and now < st.broken_until:
                return Lookup("error", st, st.error_status, st.error_reason, st.error_tail)
        if self._closed:
            return Lookup("error", None, 503, "code0 is shutting down")
        # (F2) a recent "no demo" answer: no source call, not counted.
        if build_id in self.no_demo:
            return Lookup("error", None, 404, "No demo for this build")
        # Cheap refusal first: an over-limit IP or a full queue never reaches the service.
        refused = self._refuse_new_start(client_ip)
        if refused is not None:
            return refused
        # (F2) this lookup asks the source: it counts against the IP's lookup budget.
        if client_ip is not None:
            if not self._lookup_limiter.allow(client_ip):
                log.info("demo", extra={"action": "lookups_limited", "port": None, "ms": 0,
                                        "client_ip": client_ip})
                return Lookup("limited", None, 429, RATE_LIMITED)
            self._lookup_limiter.record(client_ip)
        try:
            want, target = await self._want(build_id, with_bundle=True)
        except DemoSourceError:
            return Lookup("error", None, 503, UNAVAILABLE)
        if want is False:
            self.no_demo.add(build_id)
            return Lookup("error", None, 404, "No demo for this build")
        # No await between this re-check and the insert: concurrent first hits start once.
        st = self.states.get(build_id)
        if st is not None and st.status in ("starting", "running", "stopping"):
            st.last_hit = time.monotonic()
            return Lookup("running" if st.status == "running" else "starting", st)
        if self._closed:
            return Lookup("error", None, 503, "code0 is shutting down")
        refused = self._refuse_new_start(client_ip)   # again: other first hits ran during the await
        if refused is not None:
            return refused
        if client_ip is not None:
            self._limiter.record(client_ip)
        st = DemoState(build_id=build_id, ref=want, target=target, queued=True)
        self.states.pop(build_id, None)
        self.states[build_id] = st                     # newest last: the cap drops the oldest first
        self._cap_states()
        self.start_count.incr(build_id)
        st.task = asyncio.create_task(self._start(st), name=f"demo-start-{build_id}")
        return Lookup("starting", st)

    def _cap_states(self) -> None:
        """(L5) at most ``MAX_STATES`` states: drop the oldest that are not running/starting/stopping
        (broken, mostly). Live ones are never dropped (they hold a process or a start task)."""
        excess = len(self.states) - MAX_STATES
        if excess <= 0:
            return
        for key, st in list(self.states.items()):
            if excess <= 0:
                break
            if st.status in ("broken", "stopped"):
                del self.states[key]
                excess -= 1

    async def report_unreachable(self, st: DemoState) -> Lookup:
        """The proxy could not reach a ``running`` demo."""
        if st.proc is not None and st.proc.popen.poll() is not None:
            return await self._crashed(st)
        return Lookup("error", st, 502, "The demo is not responding",
                      launcher.log_tail(st.proc) if st.proc else "")

    async def _crashed(self, st: DemoState) -> Lookup:
        tail = launcher.log_tail(st.proc) if st.proc else ""
        code = st.proc.popen.returncode if st.proc else None
        log.warning("demo", extra={"build_id": st.build_id, "action": "crashed", "port": st.port,
                                   "ms": 0, "exit_code": code})
        await self._stop(st)  # the next hit starts it again
        return Lookup("error", None, 502, "The demo stopped unexpectedly", tail)

    # ---- start / stop ------------------------------------------------------------------------------

    def _live_procs(self, st: DemoState) -> list[DemoState]:
        """Other demos whose process may still be alive: running, spawned and waiting for health, or
        being stopped (``launcher.stop`` waits up to its grace period after SIGTERM)."""
        return [s for s in self.states.values()
                if s is not st and s.proc is not None
                and s.status in ("starting", "running", "stopping")]

    async def _evict_for(self, st: DemoState) -> None:
        """Stop least-recently-hit running demos until fewer than ``max_running`` processes are live.

        A demo another start (or the reaper) is already stopping still counts until its stop is done;
        when only such demos stand in the way, wait for one of their stops instead of spawning next to
        a process that is still alive. Only starts holding a slot spawn and each spawns once, so with
        ``max_running`` slots this keeps at most ``max_running`` demo processes alive at any time."""
        while len(live := self._live_procs(st)) >= self.max_running:
            running = sorted((s for s in live if s.status == "running"), key=lambda s: s.last_hit)
            if running:
                victim = running[0]
                log.info("demo", extra={"build_id": victim.build_id, "action": "evicted",
                                        "port": victim.port, "ms": 0})
                await self._stop(victim)
                continue
            stopping = [s.stop_done for s in live if s.status == "stopping" and s.stop_done is not None]
            if not stopping:
                # Only spawned starts, each holding one of the other slots: at most max_running - 1
                # of them, so the loop condition can't hold here. Never spin.
                return
            waits = [asyncio.ensure_future(ev.wait()) for ev in stopping]
            try:
                await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for w in waits:
                    w.cancel()

    async def _start(self, st: DemoState) -> None:
        if self._holding >= self.max_running:
            log.info("demo", extra={"build_id": st.build_id, "action": "queued", "port": None, "ms": 0,
                                    "queued": self._pending()})
        async with self._slots:
            self._holding += 1
            st.queued = False
            try:
                if self._closed or self.states.get(st.build_id) is not st:
                    return
                await self._start_holding_slot(st)
            finally:
                self._holding -= 1

    async def _start_holding_slot(self, st: DemoState) -> None:
        t0 = time.monotonic()
        dest = self.dir_for(st)
        try:
            storage = self._storage_for(st)
            if st.ref is None:
                manifest = await self._blocking(launcher.prepare, st.build_id, storage, dest)
            else:
                manifest = await self._blocking(launcher.prepare, st.build_id, storage, dest,
                                                ref=st.ref)
            if self._closed or self.states.get(st.build_id) is not st:
                return await self._blocking(self._cleanup_dir, dest)
            # Reading + parsing uv.lock is blocking: decide the launch command off the loop.
            legacy = not await self._blocking(launcher.server_in_lock, dest, manifest.kind)
            if self._closed or self.states.get(st.build_id) is not st:
                return await self._blocking(self._cleanup_dir, dest)
            st.manifest = manifest
            await self._evict_for(st)
            if self._closed or self.states.get(st.build_id) is not st:
                return await self._blocking(self._cleanup_dir, dest)
            # Popen is fast; spawning in-loop means a cancelled start can never orphan a process.
            # No await between the eviction check above and this spawn.
            st.proc = launcher.start(st.build_id, dest, manifest, launcher.free_port(), legacy=legacy)
            if await self._wait_healthy(st):
                st.status = "running"
                st.last_hit = time.monotonic()
                log.info("demo", extra={"build_id": st.build_id, "action": "started",
                                        "port": st.port, "ref": st.ref,
                                        "ms": int((time.monotonic() - t0) * 1000)})
                return
            if self._closed:
                return
            tail = launcher.log_tail(st.proc)
            return await self._stop_failed_start(st, 502, "The demo failed to start", tail)
        except launcher.PrepareError as exc:
            reason = "No demo for this build" if exc.status == 404 else exc.reason
            if exc.status == 502 and not exc.log_tail:
                reason = f"The demo failed to start: {exc.reason}"
            self._broken(st, exc.status, reason, exc.log_tail)
        except asyncio.CancelledError:
            if st.proc is not None:
                # Shielded like every stop: a second cancel can't leave a live process behind a
                # "starting" state nobody owns — it stays ``stopping`` (counted) until it is gone.
                try:
                    await self._stop(st)
                except Exception:  # noqa: BLE001 — logged as demo_stop_error; the cancel wins
                    pass
            raise
        except Exception:  # noqa: BLE001
            log.error("demo_start_error", extra={"build_id": st.build_id}, exc_info=True)
            if st.proc is not None:
                return await self._stop_failed_start(st, 502, "The demo failed to start", "")
            self._broken(st, 502, "The demo failed to start", "")
        await self._blocking(self._cleanup_dir, dest, keep_log=False)

    async def _stop_failed_start(self, st: DemoState, status: int, reason: str, tail: str) -> None:
        """A start whose own spawned process failed: stop it through ``_stop`` (shielded, the process
        stays counted as ``stopping`` until it is gone, its dir is deleted), then keep the state as
        ``broken`` so hits get the error page until the retry window passes. If cancelled meanwhile,
        the cancel propagates and the deferred stop finishes the cleanup. A stop that raises (already
        logged as ``demo_stop_error``) still leaves the state ``broken``."""
        try:
            await self._stop(st)
        except Exception:  # noqa: BLE001
            pass
        self._broken(st, status, reason, tail)
        if self.states.get(st.build_id) is None and not self._closed:
            self.states[st.build_id] = st   # no await since ``_stop`` dropped it: nothing took the key

    async def _wait_healthy(self, st: DemoState) -> bool:
        assert st.proc is not None and st.manifest is not None
        url = launcher.health_url(st.proc, st.manifest)
        deadline = time.monotonic() + START_TIMEOUT_S
        while time.monotonic() < deadline and not self._closed:
            if st.proc.popen.poll() is not None:
                return False
            try:
                r = await self.client.get(url, timeout=2.0)
                if r.status_code == 200:
                    return True
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.2)
        return False

    def _broken(self, st: DemoState, status: int, reason: str, tail: str) -> None:
        st.status = "broken"
        st.proc = None
        st.error_status, st.error_reason, st.error_tail = status, reason, tail
        st.broken_until = time.monotonic() + BROKEN_RETRY_S
        log.warning("demo", extra={"build_id": st.build_id, "action": "broken", "port": None,
                                   "ms": 0, "reason": reason, "status": status})

    def _cleanup_dir(self, dest: Path, keep_log: bool = False) -> None:
        shutil.rmtree(dest, ignore_errors=True)
        launcher.pid_path(dest).unlink(missing_ok=True)
        if not keep_log:
            launcher.log_path(dest).unlink(missing_ok=True)

    def sweep_stale(self) -> list[str]:
        """Startup: a previous code0 process may have died without stopping its demos. Kill any
        recorded demo process group still alive, then delete every leftover demo dir/log/pid.
        Only called before this manager has started anything. Returns the swept build ids."""
        if self.states or not self.demos_dir.is_dir():
            return []
        swept = set()
        for entry in self.demos_dir.iterdir():
            name = entry.name.removesuffix(".log").removesuffix(".pid")
            dest = self.demos_dir / name
            if name not in swept:
                launcher.kill_recorded(dest)
                swept.add(name)
        for name in swept:
            self._cleanup_dir(self.demos_dir / name)
        if swept:
            log.info("demo_sweep", extra={"count": len(swept)})
        return sorted(swept)

    async def _stop(self, st: DemoState) -> None:
        """Kill the process, delete its directory, then forget the state. While this runs the
        state is ``stopping`` (hits get the starting page), so a restart never races the cleanup, and
        a start that needs its slot waits on ``stop_done``. A second call while it is stopping waits
        for that stop to finish."""
        if st.status == "stopping":
            if st.stop_done is not None:
                await st.stop_done.wait()
            return
        if st.status == "stopped":
            return
        prev, st.status = st.status, "stopping"
        st.stop_done = asyncio.Event()

        def finish(fut: asyncio.Future | None = None) -> None:
            # Retrieve the job's exception on every path (awaited, cancelled awaiter, deferred), so
            # a failed stop is always logged and never left as "exception was never retrieved".
            if fut is not None and fut.done() and not fut.cancelled() and fut.exception() is not None:
                log.error("demo_stop_error", extra={"build_id": st.build_id},
                          exc_info=fut.exception())
            st.status = "stopped"
            st.stop_done.set()
            if self.states.get(st.build_id) is st:
                del self.states[st.build_id]

        def stop_and_clean() -> None:
            if st.proc is not None:
                launcher.stop(st.proc)
                log.info("demo", extra={"build_id": st.build_id, "action": "stopped",
                                        "port": st.port, "ms": 0, "was": prev})
            self._cleanup_dir(self.dir_for(st))

        # "Process gone" follows the executor future, never the awaiting coroutine: if the caller is
        # cancelled (a start cancelled mid-eviction), ``launcher.stop`` keeps running in its thread and
        # the process stays alive for its grace period, so the state stays ``stopping`` (counted by
        # ``_live_procs``, waited on via ``stop_done``) until the thread returns or raises.
        deferred = False
        fut: asyncio.Future | None = None
        try:
            fut = asyncio.get_running_loop().run_in_executor(self.executor, stop_and_clean)
            try:
                await asyncio.shield(fut)
            except asyncio.CancelledError:
                if not fut.done():
                    fut.add_done_callback(finish)   # runs on the loop once the stop really returned
                    deferred = True
                raise
        finally:
            if not deferred:
                finish(fut)

    async def stop_demo(self, build_id: str) -> None:
        st = self.states.get(build_id)
        if st is not None:
            if st.task is not None and not st.task.done():
                st.task.cancel()
                await asyncio.gather(st.task, return_exceptions=True)
            await self._stop(st)

    # ---- reaper + shutdown -----------------------------------------------------------------------

    async def reap(self) -> list[str]:
        """Stop demos idle longer than ``idle_s`` and clear crashed ones; forget ``broken`` states whose
        retry window passed (L5). Returns stopped ids."""
        now = time.monotonic()
        stopped = []
        for st in list(self.states.values()):
            if st.status == "broken" and now >= st.broken_until:
                if self.states.get(st.build_id) is st:
                    del self.states[st.build_id]
                continue
            if st.status != "running":
                continue
            dead = st.proc is not None and st.proc.popen.poll() is not None
            if dead or now - st.last_hit >= self.idle_s:
                log.info("demo", extra={"build_id": st.build_id,
                                        "action": "crashed" if dead else "idle", "port": st.port,
                                        "ms": int((now - st.last_hit) * 1000)})
                try:
                    await self._stop(st)
                except Exception:  # noqa: BLE001 — logged as demo_stop_error; reap the others
                    continue
                stopped.append(st.build_id)
        return stopped

    def reaper_interval(self) -> float:
        return max(0.5, min(30.0, self.idle_s / 2))

    async def _reap_loop(self) -> None:
        while not self._closed:
            await asyncio.sleep(self.reaper_interval())
            try:
                await self.reap()
            except Exception:  # noqa: BLE001 — never let the reaper die
                log.error("demo_reaper_error", exc_info=True)

    def start_reaper(self) -> None:
        if self._reaper is None:
            self._reaper = asyncio.create_task(self._reap_loop(), name="demo-reaper")

    async def close(self) -> None:
        """Stop every demo subprocess (app shutdown)."""
        self._closed = True
        if self._reaper is not None:
            self._reaper.cancel()
            await asyncio.gather(self._reaper, return_exceptions=True)
            self._reaper = None
        tasks = [s.task for s in self.states.values() if s.task is not None and not s.task.done()]
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.wait(tasks, timeout=15)
        for st in list(self.states.values()):
            try:
                await self._stop(st)
            except Exception:  # noqa: BLE001 — logged as demo_stop_error; stop the rest, then tear down
                pass
        if self._client is not None:
            await self._client.aclose()
            self._client = None
        if self._executor is not None:
            # A prepare blocked in a thread can't be interrupted; its start sees ``_closed`` after.
            self._executor.shutdown(wait=False, cancel_futures=True)
            self._executor = None
        self._executor_shut = True
