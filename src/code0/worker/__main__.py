"""``python -m code0.worker run <build_id>`` (also ``python -m code0 worker run <build_id>``, the
container entrypoint form) — drives one build (spec/agent.md §4.5, §4.9).

Phase 4 (slice 4B, B3): the worker holds no database URL and no secrets. The runner starts it with a
one-time claim code in ``CODE0_BUILD_CLAIM`` (popped from the env at once, so nothing the build session
starts can read it from this process's environment), ``CODE0_STORAGE=service`` and
``CODE0_INTERNAL_URL``. The worker redeems the code at ``POST /internal/builds/<id>/claim`` for its
bridge token, the build, the Claude env and the config; a refused claim (used, expired, build not
holding its slot, another execution) exits 1 without touching the build. From then on everything —
state, events, storage (``ServiceBucket``: short-lived signed URLs for its own ``builds/<id>/`` keys
only) — goes through the internal API with that token.

SIGTERM/SIGINT raise ``WorkerTerminated`` so the Claude CLI's process group is terminated before the
worker exits. On a terminal outcome the worker asks the service to dispatch the next queued build
(``POST /internal/builds/<id>/finished``; best effort).
"""

from __future__ import annotations

import os
import signal
import sys

USAGE = "usage: python -m code0.worker run <build_id> | ask <ask_id>"
CLAIM_ENV = "CODE0_BUILD_CLAIM"
# Legacy (Phases 1–3) token hand-over variables: never honoured, always dropped from the env.
LEGACY_ENV = ("CODE0_BUILD_TOKEN", "CODE0_BUILD_TOKEN_SOURCE")


def seal_database() -> None:
    """Make any later import of the database engine (or the queue that uses it) fail in this process:
    the worker must reach state only through the internal API (spec/agent.md §4.9). A no-op for a
    module already imported (an in-process test harness), so it only ever guards a fresh worker."""
    for name in ("code0.db.engine", "code0.builds.queue"):
        if name not in sys.modules:
            sys.modules[name] = None  # type: ignore[assignment]


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 2 or argv[0] not in ("run", "ask") or not argv[1]:
        print(USAGE, file=sys.stderr)
        return 2
    seal_database()  # both entry forms: `python -m code0.worker` and `python -m code0 worker`
    if argv[0] == "ask":     # Round 2 R4: a code question (spec/agent.md §4.12) — its own claim, no build
        from code0.worker.ask import run_ask

        return run_ask(argv[1])
    # Pop the claim before anything else runs (the CLI's env is scrubbed of CODE0_* anyway).
    claim_code = os.environ.pop(CLAIM_ENV, "")
    for k in LEGACY_ENV:
        os.environ.pop(k, None)
    from code0.config import ConfigError, get_settings, set_process_role
    from code0.logging import get_logger, setup_logging

    set_process_role("worker")  # no CODE0_SESSION_SECRET in the build job (deploy/deploy.sh)
    try:
        settings = get_settings()
    except (ConfigError, ValueError) as e:
        msg = str(e).splitlines()[0] if str(e) else e.__class__.__name__
        print(f"refusing to start: {msg}", file=sys.stderr)
        return 2
    setup_logging(settings.log_level)
    import logging

    # httpx logs every request URL at INFO — signed storage URLs are short-lived capabilities.
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
    log = get_logger("code0.worker")
    build_id = argv[1]
    if not claim_code:
        print(f"refusing to run build {build_id}: no claim code ({CLAIM_ENV})", file=sys.stderr)
        return 1

    from code0 import storage as storage_mod
    from code0.storage.service import ServiceBucket
    from code0.worker.api import ApiError, ApiRefused, WorkerApi
    from code0.worker.session import BuildWorker, WorkerTerminated
    from code0.worker.token import notify_finished

    def _terminate(signum, _frame):
        raise WorkerTerminated(signum)

    signal.signal(signal.SIGTERM, _terminate)
    signal.signal(signal.SIGINT, _terminate)
    api = WorkerApi(settings.effective_internal_url, build_id)
    try:
        claim = api.claim(claim_code)
    except ApiRefused:
        print(f"refusing to run build {build_id}: claim refused (used, expired, not active, or "
              f"held by another execution)", file=sys.stderr)
        return 1
    except ApiError as e:
        log.error("worker_claim_failed", extra={"build_id": build_id, "error": e.__class__.__name__})
        print(f"refusing to run build {build_id}: could not claim it ({e.__class__.__name__})",
              file=sys.stderr)
        return 1
    finally:
        claim_code = ""
    storage = ServiceBucket(build_id, api)
    storage_mod.set_storage(storage)
    worker = BuildWorker(claim, api, storage=storage)
    status = worker.run()
    signal.signal(signal.SIGTERM, signal.SIG_DFL)  # the outcome is recorded; a late stop just exits
    notify_finished(build_id, claim.token, status)
    api.close()
    if status in ("lost", "missing"):
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
