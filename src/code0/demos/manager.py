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
- At most ``CODE0_DEMO_MAX_RUNNING`` demos run or start at once (starting another stops the
  least-recently-hit running one); the reaper stops demos idle for ``CODE0_DEMO_IDLE_MIN``.
- Stopping kills the process group and deletes the demo directory (demo data is ephemeral).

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
import shutil
import time
from collections.abc import Callable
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

    @property
    def port(self) -> int | None:
        return self.proc.port if self.proc else None


@dataclass
class Lookup:
    kind: str                           # running | starting | error
    state: DemoState | None = None
    status: int = 200
    reason: str = ""
    log_tail: str = ""


def demo_dir_name(build_id: str, ref: str | None) -> str:
    return build_id if ref is None else f"{build_id}@{ref}"


class DemoManager:
    def __init__(self, *, demos_dir: Path, max_running: int, idle_s: float,
                 storage: Storage | None = None,
                 source: DemoSource | None = None,
                 is_ready: Callable[[str], bool] | None = None,
                 want_ref: Callable[[str], Ref] | None = None,
                 ref_recheck_s: float = REF_RECHECK_S):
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
        self.start_count: dict[str, int] = {}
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

    # ---- request path ----------------------------------------------------------------------------

    def dir_for(self, st: DemoState) -> Path:
        return self.demos_dir / demo_dir_name(st.build_id, st.ref)

    async def _want(self, build_id: str, *, with_bundle: bool) -> tuple[Ref, DemoTarget | None]:
        """What to serve: through the source (raises ``DemoSourceError``), else ``want_ref``."""
        if self.source is not None:
            target = await self.source.resolve(build_id, with_bundle=with_bundle)
            return (False, None) if target is None else (target.ref, target)
        return await asyncio.to_thread(self.want_ref, build_id), None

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

    async def lookup(self, build_id: str) -> Lookup:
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
        try:
            want, target = await self._want(build_id, with_bundle=True)
        except DemoSourceError:
            return Lookup("error", None, 503, UNAVAILABLE)
        if want is False:
            return Lookup("error", None, 404, "No demo for this build")
        # No await between this re-check and the insert: concurrent first hits start once.
        st = self.states.get(build_id)
        if st is not None and st.status in ("starting", "running", "stopping"):
            st.last_hit = time.monotonic()
            return Lookup("running" if st.status == "running" else "starting", st)
        st = DemoState(build_id=build_id, ref=want, target=target)
        self.states[build_id] = st
        self.start_count[build_id] = self.start_count.get(build_id, 0) + 1
        st.task = asyncio.create_task(self._start(st), name=f"demo-start-{build_id}")
        return Lookup("starting", st)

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

    def _active(self) -> list[DemoState]:
        return [s for s in self.states.values() if s.status in ("starting", "running")]

    async def _evict_for(self, st: DemoState) -> None:
        while len([s for s in self._active() if s is not st]) >= self.max_running:
            running = sorted((s for s in self._active() if s.status == "running" and s is not st),
                             key=lambda s: s.last_hit)
            if not running:  # only other starts in flight; let them finish
                return
            victim = running[0]
            log.info("demo", extra={"build_id": victim.build_id, "action": "evicted",
                                    "port": victim.port, "ms": 0})
            await self._stop(victim)

    async def _start(self, st: DemoState) -> None:
        t0 = time.monotonic()
        dest = self.dir_for(st)
        try:
            await self._evict_for(st)
            storage = self._storage_for(st)
            if st.ref is None:
                manifest = await asyncio.to_thread(launcher.prepare, st.build_id, storage, dest)
            else:
                manifest = await asyncio.to_thread(launcher.prepare, st.build_id, storage, dest,
                                                   ref=st.ref)
            if self._closed or self.states.get(st.build_id) is not st:
                return self._cleanup_dir(dest)
            st.manifest = manifest
            # Popen is fast; spawning in-loop means a cancelled start can never orphan a process.
            st.proc = launcher.start(st.build_id, dest, manifest, launcher.free_port())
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
            await asyncio.to_thread(launcher.stop, st.proc)
            self._broken(st, 502, "The demo failed to start", tail)
        except launcher.PrepareError as exc:
            reason = "No demo for this build" if exc.status == 404 else exc.reason
            if exc.status == 502 and not exc.log_tail:
                reason = f"The demo failed to start: {exc.reason}"
            self._broken(st, exc.status, reason, exc.log_tail)
        except asyncio.CancelledError:
            if st.proc is not None:
                await asyncio.to_thread(launcher.stop, st.proc)
            raise
        except Exception:  # noqa: BLE001
            log.error("demo_start_error", extra={"build_id": st.build_id}, exc_info=True)
            if st.proc is not None:
                await asyncio.to_thread(launcher.stop, st.proc)
            self._broken(st, 502, "The demo failed to start", "")
        self._cleanup_dir(dest, keep_log=False)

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
        state is ``stopping`` (hits get the starting page), so a restart never races the cleanup."""
        if st.status in ("stopping", "stopped"):
            return
        prev, st.status = st.status, "stopping"
        try:
            if st.proc is not None:
                await asyncio.to_thread(launcher.stop, st.proc)
                log.info("demo", extra={"build_id": st.build_id, "action": "stopped",
                                        "port": st.port, "ms": 0, "was": prev})
            self._cleanup_dir(self.dir_for(st))
        finally:
            st.status = "stopped"
            if self.states.get(st.build_id) is st:
                del self.states[st.build_id]

    async def stop_demo(self, build_id: str) -> None:
        st = self.states.get(build_id)
        if st is not None:
            if st.task is not None and not st.task.done():
                st.task.cancel()
                await asyncio.gather(st.task, return_exceptions=True)
            await self._stop(st)

    # ---- reaper + shutdown -----------------------------------------------------------------------

    async def reap(self) -> list[str]:
        """Stop demos idle longer than ``idle_s`` and clear crashed ones. Returns stopped ids."""
        now = time.monotonic()
        stopped = []
        for st in list(self.states.values()):
            if st.status != "running":
                continue
            dead = st.proc is not None and st.proc.popen.poll() is not None
            if dead or now - st.last_hit >= self.idle_s:
                log.info("demo", extra={"build_id": st.build_id,
                                        "action": "crashed" if dead else "idle", "port": st.port,
                                        "ms": int((now - st.last_hit) * 1000)})
                await self._stop(st)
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
            await self._stop(st)
        if self._client is not None:
            await self._client.aclose()
            self._client = None
