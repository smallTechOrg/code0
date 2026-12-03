"""``python -m code0.worker run <build_id>`` — drives one build (spec/agent.md §4.5).

Started by the runner (``LocalRunner``: own process group, stdout/stderr → the worker log) with the
raw per-build bridge token in ``CODE0_BUILD_TOKEN``. SIGTERM/SIGINT raise ``WorkerTerminated`` so the
Claude CLI's process group is terminated before the worker exits.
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
    from code0.config import ConfigError, get_settings
    from code0.logging import setup_logging

    try:
        settings = get_settings()
    except (ConfigError, ValueError) as e:
        msg = str(e).splitlines()[0] if str(e) else e.__class__.__name__
        print(f"refusing to start: {msg}", file=sys.stderr)
        return 2
    setup_logging(settings.log_level)

    from code0.worker.session import BuildWorker, WorkerTerminated

    def _terminate(signum, _frame):
        raise WorkerTerminated(signum)

    signal.signal(signal.SIGTERM, _terminate)
    signal.signal(signal.SIGINT, _terminate)
    token = os.environ.pop("CODE0_BUILD_TOKEN", "")
    status = BuildWorker(argv[1], token).run()
    return 0 if status != "missing" else 1


if __name__ == "__main__":
    sys.exit(main())
