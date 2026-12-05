"""Slice 5B (B2) — the demos app never imports the database engine or a driver (spec/architecture.md →
"Demos on their own origin"), like the worker (tests/unit/worker/test_no_db_imports.py).

Run in a fresh interpreter with ``code0.db.engine`` (and everything that needs it) made unimportable:
``code0.demos.app`` must import and ``create_demos_app()`` must build, and no DB driver / SQLAlchemy /
``code0.db`` module may be loaded afterwards.
"""

from __future__ import annotations

import os
import subprocess
import sys

DEMOS_MODULES = ("code0.demos.app", "code0.demos.manager", "code0.demos.source", "code0.demos.proxy",
                 "code0.demos.launcher", "code0.demos.urls")


def _run(code: str) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items()
           if k not in ("CODE0_DATABASE_URL", "CODE0_TEST_DATABASE_URL")}
    env["CODE0_ENV_FILE"] = ""
    return subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env,
                          timeout=120)


def test_demos_app_imports_and_builds_without_the_database():
    r = _run("import sys\n"
             "for m in ('code0.db.engine', 'code0.db.models', 'code0.builds.queue', "
             "'code0.demos.partial'):\n"
             "    sys.modules[m] = None\n"
             f"import {', '.join(DEMOS_MODULES)}\n"
             "from code0.demos.app import create_demos_app\n"
             "app = create_demos_app()\n"
             "bad = sorted(m for m, mod in sys.modules.items() if mod is not None and ("
             "m.split('.')[0] in ('psycopg', 'psycopg2', 'asyncpg', 'sqlalchemy') "
             "or m.startswith('code0.db')))\n"
             "print(bad); sys.exit(1 if bad else 0)")
    assert r.returncode == 0, r.stdout + r.stderr


def test_demos_app_serves_health_without_the_database():
    """``/health`` answers from memory (no DB ping)."""
    r = _run("import sys, asyncio\n"
             "sys.modules['code0.db.engine'] = None\n"
             "import httpx\n"
             "from code0.demos.app import create_demos_app\n"
             "app = create_demos_app()\n"
             "async def go():\n"
             "    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),"
             " base_url='http://d') as c:\n"
             "        r = await c.get('/health')\n"
             "        assert r.status_code == 200, r.text\n"
             "        assert r.json() == {'ok': True, 'running': 0, 'starting': 0}, r.text\n"
             "        assert 'sandbox' in r.headers['content-security-policy']\n"
             "asyncio.run(go())\n")
    assert r.returncode == 0, r.stdout + r.stderr
