"""The dispatcher: one build at a time per Claude login pool (R2-D), the worker watchdog, recovery after a restart, and
(Phase 5, H3) the re-dispatch of builds parked by a usage-limit pause — moved out of
``builds/queue.py`` in slice 5F (M10 split; ``queue.Dispatcher`` still works).

``Dispatcher(runner)`` — ``recover()`` once at startup, then ``tick()`` every ``DISPATCH_INTERVAL_S``
(locally; in production the scheduler tick / nudge call the same steps): persist expired usage limits
as ``ok``, watchdog (cancel backstop, stale heartbeat / dead worker → ``interrupted`` or a resume from
the checkpoint, active-time cap → ``timeout``), then per login pool (``owner``, shared by every tenant without its own
login, or ``tenant:<t>``): re-dispatch its parked slot holder when the pause is over, else start the
oldest ``queued`` build (FIFO across the tenants mapped to the pool) when the slot (``running`` /
``waiting`` / ``paused``) is free and the pool's Claude status is not ``limited``. The dispatcher records
the pool in ``builds.claude_pool``; the build keeps it for the whole attempt.

Phase 4 (slice 4B, B3): dispatch issues a **one-time claim code** (``worker_ops.issue_claim``: only its
SHA-256 + a 15-min expiry are stored) and starts the runner with ``CODE0_BUILD_CLAIM``,
``CODE0_STORAGE=service`` and ``CODE0_INTERNAL_URL`` — nothing secret.

**Resume after an interruption (Phase 2, spec/agent.md §4.6):** a build whose worker is gone (dead
execution / stale heartbeat) with a checkpoint (``state.json`` + ``repo.bundle``) and
``resume_attempts < MAX_RESUMES`` goes back to ``queued`` (its original ``queued_at``) with "Interrupted
— resuming from the last checkpoint", ``resume_attempts`` + 1, pending build cards cancelled and an open
pause accounted. No checkpoint, or attempts used up → ``failed interrupted``.

**Parked builds (Phase 5, H3; spec/architecture.md → "Usage-limit pause = checkpoint and exit"):** a
``paused`` build with ``parked_at`` set has no worker and keeps its pool's slot. The watchdog skips
its heartbeat / liveness / active-time checks; ``cancel_requested`` → ``cancelled`` at once; total
paused time over ``MAX_PAUSED_S`` → ``failed usage_limit_stuck``. ``recover()`` leaves it alone. The
liveness check races the worker's own park (snapshot → the worker parks and exits → ``is_alive`` is
False): the interruption paths re-check ``is_parked`` on the locked row and leave a parked build
alone; likewise a build whose locked row names another ``runner_ref`` than the one found dead (another
process re-dispatched it since the snapshot) is not requeued or failed. Once
``paused_until`` has passed and the pool is not ``limited``, ``dispatch_pool`` re-dispatches that
build (open pause accounted, ``resumed`` "Resumed after the usage limit", ``running`` "Resuming after
the usage limit", a fresh claim). Parking and re-dispatching never touch ``resume_attempts``.
``parked_at`` stays set until the claim — also across an interruption requeue of the re-dispatched
build (its worker died before claiming), so the next dispatch's claim still says ``after_limit`` and
the new worker restores the wip.

**Hint & retry (Phase 3):** the retry's dispatch sets ``attempt_started_at`` and titles it "Retrying the
build"; the watchdog's active-time cap counts from ``attempt_started_at``.

``Dispatcher.dispatch_next()`` is what ``POST /internal/builds/<id>/finished`` calls.
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime
from typing import Any

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.orm import Session

from code0 import events, questions
from code0.claude import limits
from code0.claude.policy import get_policy
from code0.config import get_settings
from code0.db.engine import session_scope
from code0.db.models import (
    SLOT_STATUSES,
    Build,
    BuildKind,
    BuildStatus,
    ClaudeState,
    ClaudePoolStatus,
    EventKind,
    FailureKind,
    RepoChange,
    utcnow,
)
from code0.logging import get_logger

from . import lifecycle, timers, worker_ops
from .lifecycle import (SERVER_FAILURES, cancel_requested_by, finish, lock_build, pause_events,
                        timeout_sentence)
from .runner import BuildRunner, RunnerError

log = get_logger("code0.queue")

DISPATCH_INTERVAL_S = 2.0
MAX_RESUMES = 2             # resume-from-checkpoint attempts per build (spec/agent.md §4.6)
RESUME_TITLE = "Interrupted — resuming from the last checkpoint"
HEARTBEAT_STALE_S = 180.0   # spec/agent.md §8 `interrupted`: heartbeat older than 3 min
CANCEL_GRACE_S = 15.0       # worker's own cancel path (agent.md §4: ≤2 s poll + 5 s CLI grace)
                            # must finish first; module-level so tests monkeypatch it down
RETRY_DISPATCH_TITLE = "Retrying the build"
PARKED_RESUMED_TITLE = "Resumed after the usage limit"         # the `resumed` highlight (H3)
PARKED_RUNNING_TITLE = "Resuming after the usage limit"        # the `status` event (H3)


_ANY_REF: Any = object()     # ``_interrupted`` without a snapshot's runner_ref: no execution check


def _parked_due(now: datetime):
    """SQL: a parked build whose pause is over (``paused_until`` passed; NULL never blocks it)."""
    return and_(Build.status == BuildStatus.paused.value, Build.parked_at.is_not(None),
                or_(Build.paused_until.is_(None), Build.paused_until <= now))


def total_paused_seconds(session: Session, build: Build, now: datetime) -> float:
    """``paused_seconds`` + the open pause (the 24 h ``MAX_PAUSED_S`` budget's measure)."""
    return float(build.paused_seconds or 0) + timers.open_pause_seconds(
        pause_events(session, build.id), now)


class Dispatcher:
    """One build at a time per login pool; worker watchdog; recovery after a server restart."""

    def __init__(self, runner: BuildRunner, storage: Any = None):
        self.runner = runner
        self._storage = storage
        self._cancel_seen: dict[str, float] = {}
        self._task: asyncio.Task | None = None
        self._stopping: asyncio.Event | None = None  # created in start() (inside the loop)

    @property
    def storage(self):
        if self._storage is None:
            from code0.storage import get_storage

            self._storage = get_storage()
        return self._storage

    # -- loop -----------------------------------------------------------------------------------
    async def start(self) -> None:
        self._stopping = asyncio.Event()
        await asyncio.to_thread(self.recover)
        self._task = asyncio.create_task(self._loop(), name="code0-dispatcher")

    async def stop(self) -> None:
        if self._stopping is not None:
            self._stopping.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=15)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._task.cancel()
            self._task = None

    async def _loop(self) -> None:
        assert self._stopping is not None
        while not self._stopping.is_set():
            try:
                await asyncio.to_thread(self.tick)
            except Exception:  # noqa: BLE001 — the loop must survive a bad tick
                log.error("dispatch_tick_failed", exc_info=True)
            try:
                await asyncio.wait_for(self._stopping.wait(), timeout=DISPATCH_INTERVAL_S)
            except asyncio.TimeoutError:
                pass

    def tick(self) -> list[str]:
        self.reset_expired_limits()
        self.watchdog()
        return self.dispatch()

    # -- recovery -------------------------------------------------------------------------------
    def recover(self) -> list[str]:
        """At startup: builds holding a slot whose worker is gone → resumed from their checkpoint
        (re-queued) when possible, else failed ``interrupted``. Returns the ids it acted on.

        A worker that survived the restart (own process group) keeps its build; the heartbeat
        watchdog still covers it. A parked build (H3) has no worker by design and is left alone.
        """
        with session_scope() as s:
            rows = s.execute(select(Build.id, Build.runner_ref, Build.status, Build.parked_at).where(
                Build.status.in_([st.value for st in SLOT_STATUSES]))).all()
        failed = []
        for bid, ref, status, parked_at in rows:
            if status == BuildStatus.paused and parked_at is not None:
                continue
            # ``_interrupted`` re-checks on the locked row: the worker may have parked since the snapshot,
            # or another process may have re-dispatched the build (a new runner_ref)
            if ref is None or not self.runner.is_alive(ref):
                if self._interrupted(bid, expected_ref=ref):
                    failed.append(bid)
        if failed:
            log.info("dispatch", extra={"action": "recovered", "interrupted": failed})
        return failed

    # -- watchdog -------------------------------------------------------------------------------
    def reset_expired_limits(self) -> None:
        now = utcnow()
        with session_scope() as s:
            s.execute(update(ClaudePoolStatus).where(
                ClaudePoolStatus.state != ClaudeState.ok.value, ClaudePoolStatus.resets_at.is_not(None),
                ClaudePoolStatus.resets_at <= now,
            ).values(state=ClaudeState.ok.value, resets_at=None, message="", updated_at=now))

    def watchdog(self) -> None:
        now = utcnow()
        settings = get_settings()
        with session_scope() as s:
            builds = list(s.execute(select(Build).where(
                Build.status.in_([st.value for st in SLOT_STATUSES]))).scalars())
            # per-attempt cap: counts from the current attempt's dispatch (hint & retry, Phase 3)
            active = {b.id: timers.active_seconds(b, pause_events(s, b.id), now,
                                                  since=b.attempt_started_at)
                      for b in builds}
            paused_total = {b.id: total_paused_seconds(s, b, now) for b in builds
                            if lifecycle.is_parked(b)}
            for b in builds:
                s.expunge(b)
        seen_ids = set()
        for b in builds:
            seen_ids.add(b.id)
            if lifecycle.is_parked(b):
                self._watch_parked(b, paused_total[b.id])
                continue
            if b.cancel_requested:
                first = self._cancel_seen.setdefault(b.id, time.monotonic())
                if time.monotonic() - first >= CANCEL_GRACE_S:
                    if b.runner_ref:
                        self.runner.stop(b.runner_ref)
                    with session_scope() as s:
                        build = lock_build(s, b.id)
                        if build is not None and build.status in SLOT_STATUSES:
                            finish(s, build, BuildStatus.cancelled,
                                   by_name=cancel_requested_by(s, b.id))
                continue
            beat = b.heartbeat_at or b.started_at
            if beat is not None and (now - beat).total_seconds() > HEARTBEAT_STALE_S:
                if b.runner_ref:
                    self.runner.stop(b.runner_ref)
                self._interrupted(b.id, expected_ref=b.runner_ref)
                continue
            if b.runner_ref and not self.runner.is_alive(b.runner_ref):
                self._interrupted(b.id, expected_ref=b.runner_ref)
                continue
            if active[b.id] > settings.build_max_hours * 3600:
                self._stop_and_fail(b, FailureKind.timeout, timeout_sentence(settings.build_max_hours))
        for bid in list(self._cancel_seen):
            if bid not in seen_ids:
                del self._cancel_seen[bid]

    def _watch_parked(self, b: Build, paused_total: float) -> None:
        """A parked build (no worker): no heartbeat / liveness / active-time check. A cancel ends it at
        once (no worker to stop, no grace); past the 24 h pause budget it fails ``usage_limit_stuck``."""
        if b.cancel_requested:
            with session_scope() as s:
                build = lock_build(s, b.id)
                if build is not None and lifecycle.is_parked(build):
                    finish(s, build, BuildStatus.cancelled, by_name=cancel_requested_by(s, b.id))
            return
        if paused_total > worker_ops.MAX_PAUSED_S:
            with session_scope() as s:
                build = lock_build(s, b.id)
                if build is not None and lifecycle.is_parked(build):
                    finish(s, build, BuildStatus.failed, failure_kind=FailureKind.usage_limit_stuck,
                           reason=SERVER_FAILURES[FailureKind.usage_limit_stuck])

    def _stop_and_fail(self, b: Build, kind: FailureKind, reason: str) -> None:
        if b.runner_ref:
            self.runner.stop(b.runner_ref)
        self._fail_if_active(b.id, kind, reason)

    def _can_resume(self, build_id: str) -> bool:
        from code0.worker.checkpoint import has_checkpoint

        try:
            return has_checkpoint(self.storage, build_id)
        except OSError:  # StorageError included: can't see the checkpoint → don't loop on it
            log.warning("checkpoint_lookup_failed", extra={"build_id": build_id}, exc_info=True)
            return False

    def _interrupted(self, build_id: str, *, expected_ref: Any = _ANY_REF) -> bool:
        """The worker is gone: re-queue to resume from the checkpoint, or fail ``interrupted``. A build
        that parked since the caller's snapshot (its worker exited on purpose, H3) is left alone: False.
        ``expected_ref`` (the liveness paths): the ``runner_ref`` the caller found dead — a build whose
        locked row names another execution by now was re-dispatched by another process: left alone.
        """
        with session_scope() as s:
            build = s.get(Build, build_id)
            if build is not None and lifecycle.is_parked(build):
                return False
            attempts = build.resume_attempts if build is not None else 0
            plan_session = self._is_plan_session(s, build)
        # R3: a plan session takes no checkpoints and starts fresh, so it re-queues without one
        if (attempts or 0) < MAX_RESUMES and (plan_session or self._can_resume(build_id)):
            if self._requeue_for_resume(build_id, expected_ref=expected_ref):
                return True
        return self._fail_if_active(build_id, FailureKind.interrupted,
                                    SERVER_FAILURES[FailureKind.interrupted], unless_parked=True,
                                    expected_ref=expected_ref)

    @staticmethod
    def _is_plan_session(s: Session, build: Build | None) -> bool:
        """A repo change whose next worker session is the (checkpoint-less, read-only) plan session."""
        if build is None or build.kind != BuildKind.repo_change.value:
            return False
        rc = s.get(RepoChange, build.id)
        return rc is not None and rc.next_session == "plan"

    def _requeue_for_resume(self, build_id: str, *, expected_ref: Any = _ANY_REF) -> bool:
        with session_scope() as s:
            build = lock_build(s, build_id)
            if build is None or build.status not in SLOT_STATUSES \
                    or (build.resume_attempts or 0) >= MAX_RESUMES:
                return False
            if lifecycle.is_parked(build):   # parked since the snapshot: not an interruption (H3)
                return False
            if expected_ref is not _ANY_REF and build.runner_ref != expected_ref:
                return False                 # re-dispatched since the snapshot: not this execution
            now = utcnow()
            lifecycle.account_open_pause(s, build, now)
            build.resume_attempts = (build.resume_attempts or 0) + 1
            build.queued_at = build.queued_at or now
            build.heartbeat_at = None
            build.claim_hash = None          # the next dispatch issues a fresh claim (4B)
            build.claim_expires_at = None
            # …and the lingering execution's bridge token dies with it (a zombie can't write).
            build.bridge_token_hash = None
            # ``parked_at`` is NOT cleared (H3: it stays set until the claim): a re-dispatched parked
            # build whose worker died before claiming resumes after_limit, with its wip, next time.
            questions.cancel_pending(s, build.id)
            lifecycle.transition(s, build, BuildStatus.queued, title=RESUME_TITLE,   # slot → queued
                                 reason="interrupted", resume_attempt=build.resume_attempts)
            attempt = build.resume_attempts
        log.info("dispatch", extra={"build_id": build_id, "action": "resume_queued",
                                    "attempt": attempt})
        return True

    def _fail_if_active(self, build_id: str, kind: FailureKind, reason: str, *,
                        unless_parked: bool = False, expected_ref: Any = _ANY_REF) -> bool:
        """Fail a slot-holding build. ``unless_parked`` (the interruption use): a build parked by now has
        no worker by design — leave it (False). ``expected_ref``: only if the locked row still names
        that execution (else another process re-dispatched it — False)."""
        with session_scope() as s:
            build = lock_build(s, build_id)
            if build is None or build.status not in SLOT_STATUSES:
                return False
            if unless_parked and lifecycle.is_parked(build):
                return False
            if expected_ref is not _ANY_REF and build.runner_ref != expected_ref:
                return False
            return finish(s, build, BuildStatus.failed, failure_kind=kind, reason=reason)

    # -- dispatch -------------------------------------------------------------------------------
    def dispatch_next(self) -> list[str]:
        """A worker finished: start the next queued build(s) now (safe alongside the tick loop —
        ``dispatch_pool`` serialises per pool with an advisory lock)."""
        self.reset_expired_limits()
        return self.dispatch()

    def dispatch(self) -> list[str]:
        """Per login pool with work (a tenant with a queued build, or a parked build whose pause is
        over): one dispatch. Pools are independent; the owner pool is shared by every tenant without
        its own login."""
        now = utcnow()
        with session_scope() as s:
            queued = set(s.execute(select(Build.tenant).where(
                Build.status == BuildStatus.queued.value).distinct()).scalars())
            parked = list(s.execute(select(Build.tenant, Build.claude_pool).where(
                _parked_due(now))).all())
            mapping = get_policy().pools(s, queued | {t for t, _ in parked})
            pools = {mapping[t] for t in queued}
            pools |= {p or mapping[t] for t, p in parked}
        started = []
        for pool in sorted(pools):
            bid = self.dispatch_pool(pool)
            if bid:
                started.append(bid)
        return started

    def dispatch_tenant(self, tenant: str) -> str | None:
        """The pool this tenant's new work runs on (old callers)."""
        with session_scope() as s:
            pool = get_policy().pools(s, {tenant})[tenant]
        return self.dispatch_pool(pool)

    def _holder(self, s: Session, pool: str) -> Build | None:
        """The build holding the pool's slot (``running`` / ``waiting`` / ``paused``): its recorded pool,
        or — a pre-R2 holder with NULL — the pool its tenant maps to now."""
        rows = s.execute(select(Build).where(
            Build.status.in_([st.value for st in SLOT_STATUSES]),
            or_(Build.claude_pool == pool, Build.claude_pool.is_(None))).order_by(Build.created_at)
        ).scalars().all()
        if not rows:
            return None
        null_tenants = {b.tenant for b in rows if b.claude_pool is None}
        mapping = get_policy().pools(s, null_tenants) if null_tenants else {}
        for b in rows:
            if (b.claude_pool or mapping[b.tenant]) == pool:
                return b
        return None

    def dispatch_pool(self, pool: str) -> str | None:
        with session_scope() as s:
            # One dispatcher at a time per login pool, across processes.
            s.execute(select(func.pg_advisory_xact_lock(func.hashtext(f"code0.dispatch:{pool}"))))
            holder = self._holder(s, pool)
            if holder is not None:
                # The slot is held. Only a parked holder whose pause is over is (re)started (H3);
                # any other holder's row is never locked here.
                if not lifecycle.is_parked(holder):
                    return None
                started = self._redispatch_parked(s, holder.id, pool)
                if started is None:
                    return None
                build_id, claim = started
            else:
                if limits.read_pool_status(s, pool)["state"] == ClaudeState.limited:
                    return None
                build = self._next_queued(s, pool)
                if build is None:
                    return None
                now = utcnow()
                resuming = (build.resume_attempts or 0) > 0
                if build.retry_pending:
                    # A retry's attempt starts at its dispatch (``retry`` cleared the field; a
                    # re-dispatch of the same attempt keeps it). Before any retry it stays null → the
                    # cap counts from ``started_at`` (= the first dispatch).
                    build.attempt_started_at = build.attempt_started_at or now
                    title = RETRY_DISPATCH_TITLE
                else:
                    title = "Resuming the build" if resuming else "Build starting"
                build.claude_pool = pool    # the login this attempt keeps (cleared again by any requeue)
                lifecycle.transition(s, build, BuildStatus.running, title=title)   # queued → running
                claim = self._prepare_start(build, now)
                build_id = build.id
                log.info("dispatch", extra={"build_id": build_id, "action": "pool_start",
                                            "tenant": build.tenant, "pool": pool})
        return self._start(build_id, claim, pool)

    @staticmethod
    def _next_queued(s: Session, pool: str) -> Build | None:
        """FIFO across tenants inside the pool: the first queued build (queued_at, created_at, id) whose
        tenant maps to ``pool`` that can be locked while still queued."""
        rows = s.execute(select(Build.id, Build.tenant).where(Build.status == BuildStatus.queued.value)
                         .order_by(Build.queued_at, Build.created_at, Build.id)).all()
        if not rows:
            return None
        mapping = get_policy().pools(s, {t for _, t in rows})
        for bid, tenant in rows:
            if mapping.get(tenant) != pool:
                continue
            build = s.execute(select(Build).where(Build.id == bid,
                                                  Build.status == BuildStatus.queued.value)
                              .with_for_update(skip_locked=True)
                              .execution_options(populate_existing=True)).scalar_one_or_none()
            if build is not None:
                return build
        return None

    def _prepare_start(self, build: Build, now: datetime) -> str:
        # The token is minted at the claim; until then no bridge token is valid for this build.
        build.bridge_token_hash = None
        claim = worker_ops.issue_claim(build, now)
        build.started_at = build.started_at or now
        build.heartbeat_at = now
        build.runner_ref = None
        return claim

    def _redispatch_parked(self, s: Session, build_id: str, pool: str) -> tuple[str, str] | None:
        """The slot holder is parked, its pause is over and the pool is not limited → that build goes
        ``paused → running`` with a fresh claim (``parked_at`` stays until the claim, which then says
        ``after_limit: true``). None when it isn't due."""
        now = utcnow()
        build = lock_build(s, build_id)
        if build is None or not lifecycle.is_parked(build):
            return None
        if build.paused_until is not None and build.paused_until > now:
            return None
        if limits.read_pool_status(s, pool)["state"] == ClaudeState.limited:
            return None
        if build.claude_pool is None:
            build.claude_pool = pool      # a pre-R2 holder keeps the pool it was counted on
        lifecycle.account_open_pause(s, build, now)
        events.append(s, build.id, EventKind.resumed, PARKED_RESUMED_TITLE, {"from": "usage_limit"})
        lifecycle.transition(s, build, BuildStatus.running, title=PARKED_RUNNING_TITLE,  # paused → running
                             reason="usage_limit")
        claim = self._prepare_start(build, now)
        log.info("dispatch", extra={"build_id": build.id, "action": "parked_redispatch",
                                    "tenant": build.tenant, "pool": pool})
        return build.id, claim

    def _start(self, build_id: str, claim: str, pool: str | None = None) -> str | None:
        env = {"CODE0_BUILD_CLAIM": claim, "CODE0_STORAGE": "service",
               "CODE0_INTERNAL_URL": get_settings().effective_internal_url}
        try:
            ref = self.runner.start(build_id, env)
        except (RunnerError, OSError) as e:
            log.error("dispatch_failed", extra={"build_id": build_id, "error": str(e), "pool": pool})
            self._fail_if_active(build_id, FailureKind.internal, SERVER_FAILURES[FailureKind.internal])
            return None
        # Record the execution right away (the claim is redeemed only for an unset or matching
        # runner_ref — builds/worker_ops.claim).
        with session_scope() as s:
            s.execute(update(Build).where(Build.id == build_id, Build.runner_ref.is_(None))
                      .values(runner_ref=ref))
        log.info("dispatch", extra={"build_id": build_id, "action": "started", "runner_ref": ref,
                                    "pool": pool})
        return build_id
