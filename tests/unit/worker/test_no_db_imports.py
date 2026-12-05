"""Slice 4B gate item (1): the worker side never imports the database engine (spec/agent.md §4.9).

Run in a fresh interpreter with ``code0.db.engine`` made unimportable: the worker entrypoint, the
session driver, the ask bridge and the demo launcher (the worker's demo check) must all import.
"""

from __future__ import annotations

import os
import subprocess
import sys

WORKER_MODULES = ("code0.worker.__main__", "code0.worker.session", "code0.askbridge.__main__",
                  "code0.demos.launcher")


def _run(code: str) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items()
           if k not in ("CODE0_DATABASE_URL", "CODE0_TEST_DATABASE_URL")}
    return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env,
                          timeout=120)


def test_worker_modules_import_without_the_database_engine():
    """The roadmap's exact check."""
    r = _run("import sys; sys.modules['code0.db.engine'] = None; "
             "import code0.worker.__main__, code0.worker.session, code0.askbridge.__main__, "
             "code0.demos.launcher")
    assert r.returncode == 0, r.stderr


def test_worker_side_never_loads_engine_queue_or_a_db_driver():
    """Stricter: none of the worker-side modules (incl. the internal-API client and ServiceBucket)
    pulls in the engine, the queue (which imports it), or a database driver."""
    mods = ", ".join(WORKER_MODULES + ("code0.worker.api", "code0.storage.service",
                                       "code0.worker.checkpoint", "code0.worker.workspace",
                                       "code0.worker.token", "code0.worker.iterate"))
    r = _run("import sys\n"
             "for m in ('code0.db.engine', 'code0.builds.queue', 'code0.builds.worker_ops'):\n"
             "    sys.modules[m] = None\n"
             f"import {mods}\n"
             "bad = sorted(m for m in sys.modules if m.split('.')[0] in ('psycopg', 'psycopg2', "
             "'asyncpg') or m == 'code0.db.migrations')\n"
             "print(bad); sys.exit(1 if bad else 0)")
    assert r.returncode == 0, r.stdout + r.stderr


def test_worker_main_seals_the_engine_in_a_fresh_process():
    """``python -m code0.worker`` makes a later engine import fail (defense in depth)."""
    r = _run("import sys\n"
             "import code0.worker.__main__ as m\n"
             "m.seal_database()\n"
             "try:\n"
             "    import code0.db.engine\n"
             "except ImportError:\n"
             "    sys.exit(0)\n"
             "sys.exit(3)")
    assert r.returncode == 0, r.stderr
