"""Server side of the worker's interface (slice 4B, B3 structural fix; spec/api.md → "Phase 4 — the
worker's whole interface", spec/agent.md §4.9).

Everything the build worker used to do in SQL — mint its token, load its build, append highlights,
save its session id, update the pool's Claude status, pause/resume, succeed/fail/cancel, heartbeat,
read its own state — now happens here, in the service, behind ``builds/internal_routes.py``. The rules
are the Phase 1–3 worker's, unchanged in effect.

All functions take an open session and leave the commit to the caller's ``session_scope()``. The build
passed in is already locked (``lifecycle.lock_build``) by the route for writes.

**Claim (one-time code → bridge token).** ``issue_claim(build)`` at dispatch stores only the SHA-256
of a fresh 32-byte code (+ 15-min expiry). ``claim(s, build_id, code, execution)`` is valid only while
the build holds its pool's slot, the code matches and is unexpired, and ``runner_ref`` is unset or names
``execution`` (the 2B ``worker/token.py`` guard, now server-side). It mints the bridge token (hash
stored), clears the claim (single use), clears ``retry_pending`` (returned as ``build.retry``) and
returns the build, the Claude env (``ClaudeCredentialProvider.env_for_pool(build.claude_pool)``` — the only way Claude
credentials reach a worker) and the config. Anything else → ``ClaimRefused`` (the route answers 403
without saying which check failed). A pool whose login is gone (``NoClaudeLogin``) is refused too,
after the build is failed (``auth``) and committed — the one place here that commits itself; a
credential store that can't be read → 503 (rolled back, the claim stays redeemable).
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from code0 import events, questions
from code0.timefmt import resume_label
from code0.tokens import new_token
from code0.claude import limits
from code0.config import effective_answer_timeout_min, get_settings
from code0.db.models import (
    SLOT_STATUSES,
    TERMINAL_STATUSES,
    Build,
    BuildKind,
    BuildStatus,
    BundleKind,
    DemoStatus,
    Event,
    EventKind,
    FailureKind,
    RepoChange,
    Stage,
    utcnow,
)
from code0.errors import AppError
from code0.logging import get_logger

from . import lifecycle

log = get_logger("code0.worker_ops")

CLAIM_TTL_S = 15 * 60
REPO_PLAN_MAX_MIN = 30             # Round 2 R3: a repo-change plan session's active-time cap (minutes)
HEARTBEAT_WRITE_S = 30.0          # heartbeat_at is stored at most this often (the worker beats every 5 s)
MAX_PAUSED_S = 24 * 3600          # usage-limit pauses per build (spec/agent.md §7)
# A worker-reported reset/pause time is clamped to [now, now + MAX_RESET_AHEAD]: Claude usage limits
# reset within a week, so a build session (which can call these endpoints) can halt its tenant's
# dispatch for at most this long, never indefinitely (4B audit hardening).
MAX_RESET_AHEAD = timedelta(days=8)
PAUSE_TITLE = "Paused: Claude usage limit, resumes ~{label}"
RESUME_TITLE = "Resuming after the usage limit"
MAX_EVENTS_PER_BATCH = 1000
OUTPUT_TAIL_LINES = 40
OUTPUT_TAIL_CHARS = 16_000
REASON_MAX = 500
SUMMARY_MAX = 300

# Kinds the worker may write (spec/api.md): the stream highlights (spec/agent.md §6) plus note,
# resumed. status / needs_you / answered / assumed / demo_ready / done / failed / cancelled / retry /
# paused / intake_round / brief_ready are written only by the service itself.
WORKER_EVENT_KINDS = frozenset({EventKind.stage, EventKind.progress, EventKind.subagent,
                                EventKind.gate_pass, EventKind.gate_fail, EventKind.commit,
                                EventKind.note, EventKind.resumed})
_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,200}$")
_EXECUTION_RE = re.compile(r"^(cloudrun:[A-Za-z0-9._-]{1,200}|local:\d{1,10})$")


class ClaimRefused(Exception):
    """The claim is not valid (wrong/used/expired code, build not holding its slot, other execution)."""


# ---- claim ---------------------------------------------------------------------------------------------


def hash_claim(code: str) -> str:
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


def issue_claim(build: Build, now: datetime | None = None) -> str:
    """A fresh one-time claim code for ``build`` (its hash + 15-min expiry stored; caller commits)."""
    code = new_token()
    build.claim_hash = hash_claim(code)
    build.claim_expires_at = (now or utcnow()) + timedelta(seconds=CLAIM_TTL_S)
    return code


def clear_claim(build: Build) -> None:
    build.claim_hash = None
    build.claim_expires_at = None


def ref_matches(runner_ref: str | None, execution: str) -> bool:
    """``runner_ref`` unset (the dispatcher hasn't recorded the execution yet) or naming ``execution``
    (``cloudrun:projects/…/executions/<name>`` matches ``cloudrun:<name>``; whole segment)."""
    if not runner_ref:
        return True
    if runner_ref == execution:
        return True
    if execution.startswith("cloudrun:") and runner_ref.startswith("cloudrun:"):
        name = execution[len("cloudrun:"):]
        return bool(name) and runner_ref.endswith(f"/executions/{name}")
    return False


def claim_matches(build_claim_hash: str | None, code: str) -> bool:
    """Constant-time compare of a presented claim code with the stored hash."""
    supplied = hash_claim(code) if code else "-"
    return hmac.compare_digest(supplied, build_claim_hash or "--")


def claim(s: Session, build_id: str, code: str, execution: str) -> dict[str, Any]:
    """Redeem the one-time claim (see module doc). Raises ``ClaimRefused``."""
    build = lifecycle.lock_build(s, build_id)
    if build is None or not claim_matches(build.claim_hash, code):
        raise ClaimRefused("bad claim")
    reason = None
    now = utcnow()
    if build.claim_expires_at is None or build.claim_expires_at <= now:
        reason = "expired"
    elif build.status not in SLOT_STATUSES:
        reason = "not_active"
    elif not isinstance(execution, str) or not _EXECUTION_RE.match(execution):
        reason = "bad_execution"
    elif not ref_matches(build.runner_ref, execution):
        reason = "other_execution"
    if reason is not None:
        log.warning("worker_claim_refused", extra={"build_id": build_id, "reason": reason,
                                                   "execution": execution if isinstance(execution, str)
                                                   else None})
        raise ClaimRefused(reason)
    claude_env = _claude_env_or_refuse(s, build, execution)
    if build.claude_pool is None:
        build.claude_pool = build_pool(s, build)   # a pre-R2 holder: later reports go to the same pool
    token = new_token()
    build.bridge_token_hash = lifecycle.hash_token(token)
    clear_claim(build)
    build.heartbeat_at = now
    # H3: this start resumes a build parked by a usage-limit pause; the claim clears the marker
    after_limit = build.parked_at is not None
    build.parked_at = None
    retry = None
    if build.retry_pending:
        entries = [h for h in build.hints or [] if isinstance(h, dict)]
        last = entries[-1] if entries else {}
        retry = {"attempt": int(build.retry_count or len(entries) or 1),
                 "hint": str(last.get("hint") or ""),
                 "failure_kind": last.get("failure_kind"),
                 "failure_reason": last.get("failure_reason")}
        build.retry_pending = False
    settings = get_settings()
    payload = {
        "token": token,
        "build": worker_build(s, build, retry, after_limit=after_limit),
        "claude_env": claude_env,
        "config": {
            "answer_timeout_min": effective_answer_timeout_min(build.answer_timeout_min, settings),
            "build_model": settings.build_model,
            "build_effort": settings.build_effort,
            "harness_mode": settings.harness_mode,
            "build_max_hours": settings.build_max_hours,
            "internal_url": settings.effective_internal_url,
        },
    }
    if build.kind == BuildKind.repo_change.value:   # an mvp claim's config stays byte-identical to R2
        payload["config"]["repo_plan_max_min"] = REPO_PLAN_MAX_MIN
        from code0.repo import service as repo_service

        payload["result_key"] = repo_service.result_key(build_id, build.bridge_token_hash)
    log.info("worker_claimed", extra={"build_id": build_id, "execution": execution,
                                      "retry": retry is not None, "after_limit": after_limit,
                                      "claude_env": sorted(claude_env)})  # names only, never values
    return payload


from code0.tenancy import OWNER_POOL  # noqa: E402

SHARED_RESET_AHEAD = timedelta(hours=5)   # a shared-pool report can mark the owner pool limited ≤ 5 h


def build_pool(s: Session, build: Build) -> str:
    """The login pool the build runs on: the one the dispatcher recorded, else (a pre-R2 build) the pool
    its tenant maps to now."""
    if build.claude_pool:
        return build.claude_pool
    from code0.claude.policy import get_policy

    return get_policy().pools(s, {build.tenant})[build.tenant]


def _claude_env_or_refuse(s: Session, build: Build, execution: str) -> dict[str, str]:
    """The Claude credential env of the build's pool for the claim (spec/architecture.md → "Credentials").

    - The pool's login is gone (``NoClaudeLogin`` — e.g. the team removed its saved login between dispatch
      and claim) never hands ``{}`` to a worker, which locally would fall through to the developer's own
      logged-in CLI: the build is failed (``auth``, the plain reason) and **committed here**, then the
      claim is refused (403; the worker exits without touching the build).
    - The credential store can't be read (``CredentialStoreError``) → 503 ``unavailable``; the
      transaction rolls back, so the claim stays unused and the worker's retrying client can try again.
    """
    from code0.claude.credentials import NoClaudeLogin, get_credential_provider
    from code0.tenants.store import CredentialStoreError

    pool = build_pool(s, build)
    try:
        return dict(get_credential_provider().env_for_pool(pool))
    except NoClaudeLogin as e:
        lifecycle.finish(s, build, BuildStatus.failed, failure_kind=FailureKind.auth, reason=e.reason)
        s.commit()
        log.warning("worker_claim_refused", extra={"build_id": build.id, "reason": "no_claude_login",
                                                   "tenant": build.tenant, "pool": pool,
                                                   "execution": execution})
        raise ClaimRefused("no_claude_login") from None
    except CredentialStoreError as e:
        log.error("worker_claim_store_error", extra={"build_id": build.id, "tenant": build.tenant,
                                                     "pool": pool, "reason": e.code})
        raise AppError("unavailable", "code0 couldn't read this team's Claude login. Try again shortly.",
                       status=503, detail={"reason": e.code}) from None


def worker_build(s: Session, build: Build, retry: dict[str, Any] | None, *,
                 after_limit: bool = False) -> dict[str, Any]:
    """``WorkerBuild`` (spec/api.md): what the worker needs to drive this build. ``after_limit``
    (Phase 5, H3): this start resumes a build parked by a usage-limit pause."""
    lineage = []
    if build.parent_build_id:
        rows = s.execute(
            select(Build.revision, Build.change_request, Build.status)
            .where(Build.root_build_id == build.root_build_id, Build.revision < build.revision)
            .order_by(Build.revision)).all()
        lineage = [{"revision": r.revision, "change_request": r.change_request, "status": r.status}
                   for r in rows]
    return {
        "id": build.id, "tenant": build.tenant, "title": build.title, "brief": build.brief,
        "idea": build.idea, "phase1_path": build.phase1_path,
        "assumptions": list(build.assumptions or []), "scope": build.scope, "status": build.status,
        "claude_session_id": build.claude_session_id, "resume_attempts": build.resume_attempts or 0,
        "paused_seconds": build.paused_seconds or 0, "retry": retry,
        "revision": build.revision or 1, "parent_build_id": build.parent_build_id,
        "change_request": build.change_request, "lineage_requests": lineage,
        "after_limit": bool(after_limit),
        "kind": build.kind or "mvp",
        "repo_change": repo_change_payload(s, build),
    }


def repo_change_payload(s: Session, build: Build) -> dict[str, Any] | None:
    """The claim's ``repo_change`` object (spec/api.md → claim): ``None`` for an ``mvp`` build. ``plan`` is
    the approved version and only for a ``change`` session; ``test_command`` is the command that session
    runs (the plan's, else the detected one)."""
    if (build.kind or "mvp") != BuildKind.repo_change.value:
        return None
    rc = s.get(RepoChange, build.id)
    if rc is None:
        return None
    change = rc.next_session == "change"
    plan = dict(rc.plan) if change and isinstance(rc.plan, dict) else None
    test_command = None
    if change:
        detected = rc.detected_test if isinstance(rc.detected_test, dict) else {}
        test_command = (plan or {}).get("test_command") or detected.get("command") or None
    payload = {
        "session": rc.next_session, "repo_full_name": rc.repo_full_name, "base_branch": rc.base_branch,
        "base_sha": rc.base_sha, "branch": rc.branch, "request": rc.request,
        "feedback": [str(f.get("text") or "") for f in rc.feedback or [] if isinstance(f, dict)],
        "plan": plan, "plan_version": rc.plan_version or 0, "test_command": test_command,
    }
    if not change and (rc.plan_version or 0) > 0 and isinstance(rc.plan, dict):
        # R3-E (beyond spec/api.md): a revised plan session is shown the plan it is revising
        payload["previous_plan_summary"] = str(rc.plan.get("summary") or "")
    return payload


# ---- heartbeat / state / events / session / claude status ----------------------------------------------


def heartbeat(build: Build, now: datetime | None = None) -> dict[str, Any]:
    now = now or utcnow()
    if build.heartbeat_at is None or (now - build.heartbeat_at).total_seconds() >= HEARTBEAT_WRITE_S:
        build.heartbeat_at = now
    return {"status": build.status, "cancel_requested": bool(build.cancel_requested)}


def state(build: Build) -> dict[str, Any]:
    return {"status": build.status, "last_seq": build.last_seq, "stage": build.stage,
            "resume_attempts": build.resume_attempts or 0,
            "claude_session_id": build.claude_session_id}


def _validated_events(items: Any) -> list[dict[str, Any]]:
    if not isinstance(items, list) or len(items) > MAX_EVENTS_PER_BATCH:
        raise AppError("validation", f"Send at most {MAX_EVENTS_PER_BATCH} events.")
    out = []
    for item in items:
        if not isinstance(item, dict):
            raise AppError("validation", "Each event is an object {idem, kind, title, detail}.")
        idem, kind = item.get("idem"), item.get("kind")
        title, detail = item.get("title"), item.get("detail") or {}
        if not isinstance(idem, str) or not 1 <= len(idem) <= 200:
            raise AppError("validation", "Each event needs an idempotency key (idem).")
        try:
            kind = EventKind(kind)
        except ValueError:
            raise AppError("validation", "Unknown event kind.", detail={"kind": str(kind)[:40]}) from None
        if kind not in WORKER_EVENT_KINDS:
            raise AppError("validation", "The worker may not write that event kind.",
                           detail={"kind": kind.value})
        if not isinstance(title, str) or not title.strip() or not isinstance(detail, dict):
            raise AppError("validation", "Each event needs a title and an object detail.")
        out.append({"idem": idem, "kind": kind, "title": title, "detail": detail})
    return out


def append_events(s: Session, build: Build, items: Any, stage: Any = None) -> int:
    """Append the worker's highlights in order, skipping any ``idem`` already stored (a retried batch
    never appends twice); ``stage`` updates ``builds.stage``. The whole batch is validated first."""
    batch = _validated_events(items)
    if stage is not None:
        try:
            stage = Stage(stage).value
        except ValueError:
            raise AppError("validation", "Unknown stage.") from None
    if batch:
        seen = set(s.execute(select(Event.idem).where(
            Event.build_id == build.id, Event.idem.in_([e["idem"] for e in batch]))).scalars())
        for e in batch:
            if e["idem"] in seen:
                continue
            ev = events.append(s, build.id, e["kind"], e["title"], e["detail"])
            ev.idem = e["idem"]
            seen.add(e["idem"])
        s.flush()
    if stage is not None:
        build.stage = stage
        s.flush()
    return build.last_seq


def events_since(s: Session, build_id: str, since: int) -> list[dict[str, Any]]:
    return [{"seq": e.seq, "kind": e.kind, "title": e.title, "detail": e.detail or {}}
            for e in events.since(s, build_id, max(0, since))]


def set_session(build: Build, session_id: Any) -> None:
    if not isinstance(session_id, str) or not _SESSION_ID_RE.match(session_id):
        raise AppError("validation", "Invalid Claude session id.")
    build.claude_session_id = session_id


_HEAD_RE = re.compile(r"^[0-9a-fA-F]{4,64}$")


def register_checkpoint(build: Build, head: Any) -> None:
    """``POST …/checkpoint {head}`` (Phase 5, H5/H2): the worker's uploader stored ``builds/<id>/
    repo.bundle`` at ``head`` (4–64 hex) → the build's code is its own bundle (``bundle_kind = 'repo'``)."""
    if not isinstance(head, str) or not _HEAD_RE.match(head):
        raise AppError("validation", "head must be a commit id (4–64 hex characters).")
    if build.bundle_kind != BundleKind.repo.value:
        build.bundle_kind = BundleKind.repo.value
    log.info("checkpoint_registered", extra={"build_id": build.id, "head": head[:12]})


def _dt(value: Any, field: str, *, required: bool = False) -> datetime | None:
    if value is None and not required:
        return None
    try:
        out = datetime.fromisoformat(str(value))
    except ValueError:
        raise AppError("validation", f"Invalid {field}.") from None
    return out if out.tzinfo else out.replace(tzinfo=UTC)


def clamp_reset(value: datetime | None, now: datetime | None = None) -> datetime | None:
    """A worker-supplied reset/pause instant, bounded to ``[now, now + MAX_RESET_AHEAD]``."""
    if value is None:
        return None
    now = now or utcnow()
    return min(max(value, now), now + MAX_RESET_AHEAD)


def pool_reset(s: Session, build: Build, resets_at: datetime | None, now: datetime,
               kind: str = "limit") -> datetime | None:
    """The ``resets_at`` written to the **pool row** for a worker's report. On the shared owner pool a
    report from another tenant's build is clamped to ``[now, now + SHARED_RESET_AHEAD]`` (logged
    ``limit_clamped_shared``); everything else keeps today's rules."""
    pool = build_pool(s, build)
    if pool != OWNER_POOL or build.tenant == get_settings().owner_tenant:
        return resets_at
    ceiling = now + SHARED_RESET_AHEAD
    if resets_at is None:
        return ceiling if kind == "limit" else None
    if resets_at > ceiling:
        log.info("limit_clamped_shared", extra={"build_id": build.id, "tenant": build.tenant,
                                                "pool": pool})
        return ceiling
    return resets_at


def claude_status(s: Session, build: Build, payload: Any) -> None:
    """``limits.apply_pool_signal`` for the **build's** pool (the worker cannot name a pool or tenant).

    ``resets_at`` is clamped to ``[now, now + MAX_RESET_AHEAD]``; a ``limited`` report without one
    gets ``now + limits.FALLBACK_MAX`` — a worker can never mark its tenant limited with no end."""
    if not isinstance(payload, dict) or payload.get("state") not in ("near_limit", "limited"):
        raise AppError("validation", "state must be near_limit or limited.")
    now = utcnow()
    resets_at = clamp_reset(_dt(payload.get("resets_at"), "resets_at"), now)
    if resets_at is None and payload["state"] == "limited":
        resets_at = now + limits.FALLBACK_MAX
    sig = limits.LimitSignal("limit" if payload["state"] == "limited" else "near_limit",
                             int(payload.get("shape") or 0),
                             pool_reset(s, build, resets_at, now,
                                        "limit" if payload["state"] == "limited" else "near_limit"),
                             _str(payload.get("rate_limit_type"), 60) or None,
                             _str(payload.get("message"), 300))
    limits.apply_pool_signal(s, build_pool(s, build), sig, get_settings().tz, tenant=build.tenant)


def _str(value: Any, limit: int) -> str:
    return str(value)[:limit] if value is not None else ""


# ---- transitions ---------------------------------------------------------------------------------------


def transition(s: Session, build: Build, payload: Any) -> dict[str, Any]:
    """``POST …/transition`` (spec/api.md). ``build`` is locked and holds its slot.

    Phase 5 (M8): every ``to`` goes through ``lifecycle.transition`` — a disallowed edge answers
    ``{applied: false, status}`` and writes nothing. ``paused`` (only from ``running`` / ``waiting``)
    answers ``exit: true`` (H3: the worker checkpoints and exits); ``parked`` (only from ``paused``)
    records that the worker is leaving; ``running`` (previous-image workers) only from a paused build
    that is not parked; ``succeeded`` only from ``running`` / ``waiting``."""
    if not isinstance(payload, dict):
        raise AppError("validation", "Send {to: …}.")
    to = payload.get("to")
    if to == "paused":
        return _pause(s, build, payload)
    if to == "parked":
        return _park(build)
    if to == "running":
        return _resume(s, build, payload)
    if to == "succeeded":
        return _succeed(s, build, payload)
    if to == "failed":
        return _fail(s, build, payload)
    if to == "cancelled":
        return _cancelled(s, build)
    raise AppError("validation", "to must be paused, parked, running, succeeded, failed or cancelled.")


def _refused(build: Build, **extra: Any) -> dict[str, Any]:
    return {"applied": False, "status": build.status, **extra}


def _pause(s: Session, build: Build, payload: dict[str, Any]) -> dict[str, Any]:
    now = utcnow()
    resets_at = clamp_reset(_dt(payload.get("resets_at"), "resets_at", required=True), now)
    assert resets_at is not None
    paused_until = clamp_reset(_dt(payload.get("paused_until"), "paused_until")
                               or resets_at + timedelta(seconds=60), now)
    assert paused_until is not None
    shape = int(payload.get("shape") or 0)
    rate_limit_type = _str(payload.get("rate_limit_type"), 60) or None
    if not lifecycle.allowed(build.status, BuildStatus.paused):   # e.g. paused → paused
        return _refused(build, paused_budget_s=0)
    budget = MAX_PAUSED_S - (build.paused_seconds or 0)
    if budget <= 0:
        return _refused(build, paused_budget_s=0)
    settings = get_settings()
    if build_pool(s, build) == OWNER_POOL and build.tenant != settings.owner_tenant:
        ceiling = now + SHARED_RESET_AHEAD     # a fallback team never parks on the shared slot for days
        if paused_until > ceiling:
            paused_until = ceiling
            log.info("paused_until_clamped_shared", extra={"build_id": build.id, "tenant": build.tenant,
                                                           "pool": OWNER_POOL})
    build.paused_until = paused_until
    lifecycle.transition(s, build, BuildStatus.paused, resets_at=resets_at.isoformat())
    events.append(s, build.id, EventKind.paused,
                  PAUSE_TITLE.format(label=resume_label(paused_until, settings.tz)),
                  {"resets_at": resets_at.isoformat(), "paused_until": paused_until.isoformat(),
                   "shape": shape, "rate_limit_type": rate_limit_type})
    limits.apply_pool_signal(
        s, build_pool(s, build),
        limits.LimitSignal("limit", shape, pool_reset(s, build, resets_at, now), rate_limit_type,
                           _str(payload.get("message"), 300)),
        settings.tz, tenant=build.tenant)
    return {"applied": True, "status": build.status, "paused_budget_s": int(budget), "exit": True}


def _park(build: Build) -> dict[str, Any]:
    """``{to: "parked"}`` (H3): the paused worker has checkpointed and is exiting. Not a status edge:
    ``parked_at = now``; the execution, heartbeat, bridge token (NULL — the build is not terminal) and
    any claim are cleared; no event (the ``paused`` highlight already says when it resumes)."""
    if build.status != BuildStatus.paused or build.parked_at is not None:
        return _refused(build)
    build.parked_at = utcnow()
    build.runner_ref = None
    build.heartbeat_at = None
    build.bridge_token_hash = None
    clear_claim(build)
    log.info("worker_parked", extra={"build_id": build.id,
                                     "paused_until": build.paused_until.isoformat()
                                     if build.paused_until else None})
    return {"applied": True, "status": build.status}


def _resume(s: Session, build: Build, payload: dict[str, Any]) -> dict[str, Any]:
    """``{to: "running", paused_seconds}`` — a previous-image worker that paused in-process (only from a
    paused build that is not parked)."""
    try:
        elapsed = max(0, int(payload.get("paused_seconds") or 0))
    except (TypeError, ValueError):
        raise AppError("validation", "paused_seconds must be a number.") from None
    if build.status != BuildStatus.paused or build.parked_at is not None:
        return _refused(build)
    build.paused_seconds = (build.paused_seconds or 0) + min(elapsed, MAX_PAUSED_S)
    build.paused_until = None
    lifecycle.transition(s, build, BuildStatus.running, title=RESUME_TITLE)
    return {"applied": True, "status": build.status}


def _succeed(s: Session, build: Build, payload: dict[str, Any]) -> dict[str, Any]:
    """Only from ``running`` / ``waiting`` (M8). Pending cards are cancelled — an ask-bridge give-up
    can no longer leave a "Needs you" card on a finished build."""
    if not lifecycle.edge_ok(build, BuildStatus.succeeded):   # R3: a repo change succeeds only by publishing
        return _refused(build)
    summary = payload.get("result_summary")
    build.demo_status = DemoStatus.ready.value
    build.finished_at = utcnow()
    build.result_summary = _str(summary, SUMMARY_MAX) or None
    build.stage = Stage.done.value
    build.bundle_kind = "repo"    # the worker's final snapshot put its repo.bundle in storage
    lifecycle.retire_token(build)
    questions.cancel_pending(s, build.id)
    url = f"/apps/{build.id}/"
    events.append(s, build.id, EventKind.demo_ready, "Demo ready", {"url": url})
    lifecycle.transition(s, build, BuildStatus.succeeded)
    events.append(s, build.id, EventKind.done, "Done", {"stage": Stage.done.value, "url": url})
    log.info("worker_done", extra={"build_id": build.id, "status": "succeeded"})
    return {"applied": True, "status": build.status}


def _clip_tail(text: Any) -> str | None:
    if not isinstance(text, str) or not text.strip():
        return None
    lines = text[-OUTPUT_TAIL_CHARS:].splitlines()[-OUTPUT_TAIL_LINES:]
    return "\n".join(lines) or None


def _fail(s: Session, build: Build, payload: dict[str, Any]) -> dict[str, Any]:
    try:
        kind = FailureKind(payload.get("failure_kind"))
    except ValueError:
        raise AppError("validation", "Unknown failure_kind.") from None
    reason = " ".join(_str(payload.get("reason"), REASON_MAX).split()) or None
    if not lifecycle.allowed(build.status, BuildStatus.failed):
        return _refused(build)
    build.output_tail = _clip_tail(payload.get("output_tail"))
    lifecycle.finish(s, build, BuildStatus.failed, failure_kind=kind, reason=reason)
    log.info("worker_done", extra={"build_id": build.id, "status": "failed",
                                   "failure_kind": kind.value})
    return {"applied": True, "status": build.status}


def _cancelled(s: Session, build: Build) -> dict[str, Any]:
    if not build.cancel_requested:
        return {"applied": False, "status": build.status}
    if not lifecycle.finish(s, build, BuildStatus.cancelled,
                            by_name=lifecycle.cancel_requested_by(s, build.id)):
        return _refused(build)
    log.info("worker_done", extra={"build_id": build.id, "status": "cancelled"})
    return {"applied": True, "status": build.status}


def is_terminal(build: Build) -> bool:
    return build.status in TERMINAL_STATUSES
