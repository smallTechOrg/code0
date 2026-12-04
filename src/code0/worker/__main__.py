"""``python -m code0.worker run <build_id>`` (also ``python -m code0 worker run <build_id>``, the
container entrypoint form) — drives one build (spec/agent.md §4.5).

Started by the runner with the raw per-build bridge token in ``CODE0_BUILD_TOKEN`` (``LocalRunner``),
or with ``CODE0_BUILD_TOKEN_SOURCE=mint`` and no token (``CloudRunJobRunner``: the worker mints its own,
see ``code0.worker.token``; a refused mint — build not active, or ``runner_ref`` naming another
execution — exits 1 without touching the build). SIGTERM/SIGINT raise ``WorkerTerminated`` so the Claude CLI's process group
is terminated before the worker exits. On a terminal outcome the worker asks the service to dispatch
the next queued build (``POST /internal/builds/<id>/finished``; best effort).
"""

from __future__ import annotations

import os
import signal
import sys

USAGE = "usage: python -m code0.worker run <build_id>"


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 2 or argv[0] != "run" or not argv[1]:
        print(USAGE, file=sys.stderr)
        return 2
    from code0.config import ConfigError, get_settings, set_process_role
    from code0.logging import setup_logging

    set_process_role("worker")  # no CODE0_SESSION_SECRET in the build job (deploy/deploy.sh)
    try:
        settings = get_settings()
    except (ConfigError, ValueError) as e:
        msg = str(e).splitlines()[0] if str(e) else e.__class__.__name__
        print(f"refusing to start: {msg}", file=sys.stderr)
        return 2
    setup_logging(settings.log_level)

    from code0.worker.session import BuildWorker, WorkerTerminated
    from code0.worker.token import TOKEN_SOURCE_ENV, mint_build_token, notify_finished

    def _terminate(signum, _frame):
        raise WorkerTerminated(signum)

    signal.signal(signal.SIGTERM, _terminate)
    signal.signal(signal.SIGINT, _terminate)
    build_id = argv[1]
    token = os.environ.pop("CODE0_BUILD_TOKEN", "")
    if not token and os.environ.pop(TOKEN_SOURCE_ENV, "") == "mint":
        token = mint_build_token(build_id)
        if not token:
            # Not ours (another execution holds the build) or not active: leave the build untouched.
            print(f"refusing to run build {build_id}: not active or held by another execution",
                  file=sys.stderr)
            return 1
    status = BuildWorker(build_id, token).run()
    signal.signal(signal.SIGTERM, signal.SIG_DFL)  # the outcome is recorded; a late stop just exits
    notify_finished(build_id, token, status)
    return 0 if status != "missing" else 1


if __name__ == "__main__":
    sys.exit(main())
