"""The worker's "finished → dispatch next" nudge (slice 2B; Phase 4: the only thing left here).

Phase 4 (slice 4B, B3): the worker no longer mints its bridge token — it has no database access. The
service mints it when the worker redeems its one-time claim code (``POST /internal/builds/<id>/claim``,
``builds/worker_ops.claim``, which also enforces the old "only for this execution" guard).

**Finished nudge** — on scale-to-zero no service instance may be up to run the dispatcher tick, so on a
terminal outcome the worker calls ``POST {CODE0_INTERNAL_URL}/internal/builds/<id>/finished`` with its
bearer token (spec/api.md → Internal); the request wakes the service, which dispatches the next queued
build at once. The token was retired by the terminal transition; ``/finished`` still accepts it for 1 h.
Best effort: a few retries on connection errors / 5xx, then a log line — the build's outcome is already
recorded and the service's 2 s dispatcher tick picks the queue up whenever it runs.
"""

from __future__ import annotations

import time

from code0.config import Settings, get_settings
from code0.db.models import TERMINAL_STATUSES
from code0.logging import get_logger

log = get_logger("code0.worker.token")

# Round 2 R3: a repo change's worker also ends when its plan waits for approval (and, R3-F, when it
# hands the work to the service to publish — that /finished waits up to 300 s: the service publishes
# meanwhile); /finished then dispatches the next queued build.
PARKED_FOR_PEOPLE = frozenset({"awaiting_approval", "publishing"})
NOTIFY_TIMEOUT_S = 10.0
PUBLISH_TIMEOUT_S = 300.0       # a ``publishing`` repo change: the service publishes during this very call
NOTIFY_ATTEMPTS = 3
NOTIFY_BACKOFF_S = 1.0


def notify_finished(build_id: str, token: str, status: str, *, settings: Settings | None = None,
                    transport=None, backoff_s: float = NOTIFY_BACKOFF_S) -> bool:
    """Ask the service to dispatch the next queued build. Never raises; True if the service said 2xx."""
    if not token or status not in {s.value for s in TERMINAL_STATUSES} | PARKED_FOR_PEOPLE:
        return False
    import httpx

    settings = settings or get_settings()
    url = f"{settings.effective_internal_url.rstrip('/')}/internal/builds/{build_id}/finished"
    headers = {"Authorization": f"Bearer {token}"}
    problem = ""
    timeout = PUBLISH_TIMEOUT_S if status == "publishing" else NOTIFY_TIMEOUT_S
    for attempt in range(1, NOTIFY_ATTEMPTS + 1):
        try:
            with httpx.Client(timeout=timeout, transport=transport) as c:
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
