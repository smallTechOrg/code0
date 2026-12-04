"""Worker-side bridge token: minting (Cloud Run) and the "finished → dispatch next" nudge.

**Minting** — ``CloudRunJobRunner`` never puts the raw token into the job execution's overrides (they
are readable by any project viewer). It sets ``CODE0_BUILD_TOKEN_SOURCE=mint`` instead and the worker
calls ``mint_build_token``: a fresh 32-byte token whose SHA-256 replaces ``builds.bridge_token_hash``,
only while the build holds its tenant slot (running/waiting/paused) and ``builds.runner_ref`` is unset or
names this execution (``CLOUD_RUN_EXECUTION``; ``local:<pid>`` locally). The raw value lives only in this
process (and the ask bridge it spawns).

**Finished nudge** — on scale-to-zero no service instance may be up to run the dispatcher tick, so on a
terminal outcome the worker calls ``POST {CODE0_INTERNAL_URL}/internal/builds/<id>/finished`` with its
bearer token (spec/api.md → Internal); the request wakes the service, which dispatches the next queued
build at once. Best effort: a few retries on connection errors / 5xx, then a log line — the build's
outcome is already recorded and the service's 2 s dispatcher tick picks the queue up whenever it runs.
"""

from __future__ import annotations

import os
import time

from code0.config import Settings, get_settings
from code0.db.models import SLOT_STATUSES, TERMINAL_STATUSES
from code0.logging import get_logger

log = get_logger("code0.worker.token")

TOKEN_SOURCE_ENV = "CODE0_BUILD_TOKEN_SOURCE"
NOTIFY_TIMEOUT_S = 10.0
NOTIFY_ATTEMPTS = 3
NOTIFY_BACKOFF_S = 1.0


def current_execution() -> str:
    """This process's execution identity: the Cloud Run execution name (``CLOUD_RUN_EXECUTION``, set
    by Cloud Run Jobs) or ``local:<pid>`` (what ``LocalRunner`` stores as ``runner_ref``)."""
    execution = os.environ.get("CLOUD_RUN_EXECUTION", "").strip()
    return f"cloudrun:{execution}" if execution else f"local:{os.getpid()}"


def ref_matches(runner_ref: str | None, execution: str) -> bool:
    """``runner_ref`` unset (the dispatcher hasn't recorded the execution yet) or naming ``execution``
    (``cloudrun:projects/…/executions/<name>`` matches ``cloudrun:<name>``)."""
    if not runner_ref:
        return True
    if runner_ref == execution:
        return True
    if execution.startswith("cloudrun:") and runner_ref.startswith("cloudrun:"):
        name = execution[len("cloudrun:"):]
        return bool(name) and runner_ref.endswith(f"/executions/{name}")
    return False


def mint_build_token(build_id: str, execution: str | None = None) -> str:
    """New raw token for an active build (its hash stored); "" if the build isn't holding a slot or
    belongs to another execution (``runner_ref`` set and not ours — a stray duplicate execution must
    not take over a build; a resume execution is recorded by the dispatcher before it starts)."""
    from code0.builds import queue
    from code0.db.engine import session_scope

    execution = execution or current_execution()
    with session_scope() as s:
        build = queue.lock_build(s, build_id)
        if build is None or build.status not in SLOT_STATUSES:
            return ""
        if not ref_matches(build.runner_ref, execution):
            log.warning("worker_token_refused", extra={"build_id": build_id, "execution": execution,
                                                       "runner_ref": build.runner_ref})
            return ""
        token = queue.new_bridge_token()
        build.bridge_token_hash = queue.hash_token(token)
    log.info("worker_token_minted", extra={"build_id": build_id})
    return token


def notify_finished(build_id: str, token: str, status: str, *, settings: Settings | None = None,
                    transport=None, backoff_s: float = NOTIFY_BACKOFF_S) -> bool:
    """Ask the service to dispatch the next queued build. Never raises; True if the service said 2xx."""
    if not token or status not in {s.value for s in TERMINAL_STATUSES}:
        return False
    import httpx

    settings = settings or get_settings()
    url = f"{settings.effective_internal_url.rstrip('/')}/internal/builds/{build_id}/finished"
    headers = {"Authorization": f"Bearer {token}"}
    for attempt in range(1, NOTIFY_ATTEMPTS + 1):
        try:
            with httpx.Client(timeout=NOTIFY_TIMEOUT_S, transport=transport) as c:
                r = c.post(url, headers=headers)
        except httpx.HTTPError as e:
            problem = e.__class__.__name__
        else:
            if r.is_success:
                try:
                    started = (r.json() or {}).get("started")
                except (ValueError, AttributeError):
                    started = None
                log.info("worker_finished_notified", extra={"build_id": build_id, "started": started})
                return True
            problem = f"HTTP {r.status_code}"
            if r.status_code < 500:
                break  # 4xx won't get better by retrying
        if attempt < NOTIFY_ATTEMPTS:
            time.sleep(backoff_s * 2 ** (attempt - 1))
    log.warning("worker_finished_notify_failed", extra={"build_id": build_id, "error": problem})
    return False
