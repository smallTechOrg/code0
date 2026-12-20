"""Fixtures for slice 1E integration tests: real fixture MVP snapshots, a lifespan-running app.

Phase 5 (5B): demos are served by the demos app (``code0.demos.app``), never the service. ``live``
runs it through the shared ``demos_stack`` fixture (tests/conftest.py).
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import time
from pathlib import Path

import httpx
import pytest

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"
GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@example.com", "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_CONFIG_NOSYSTEM": "1"}


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                   env={**os.environ, **GIT_ENV})


@pytest.fixture
def make_snapshot(tmp_path):
    """``make_snapshot("mvp_fastapi", build_id, mutate=fn)`` → bundle stored at builds/<id>/repo.bundle.

    Same format the build worker writes: ``git bundle create <file> --all`` of a repo on ``main``.
    """
    from code0.storage import bundle_key, get_storage

    def _make(fixture: str, build_id: str, mutate=None) -> Path:
        repo = tmp_path / "src" / build_id
        shutil.copytree(FIXTURES / fixture, repo, ignore=shutil.ignore_patterns(
            ".venv", "data", "__pycache__"))
        if mutate:
            mutate(repo)
        _git(repo, "init", "-q", "-b", "main")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "mvp")
        bundle = tmp_path / f"{build_id}.bundle"
        _git(repo, "bundle", "create", str(bundle), "--all")
        get_storage().put_file(bundle_key(build_id), bundle)
        return repo

    return _make


@pytest.fixture
def ready_build(make_build):
    def _make():
        return make_build(status="succeeded", demo_status="ready")

    return _make


@pytest.fixture
async def live(app, demos_stack):
    """(demos client, manager) with the demos app's lifespan running (reaper on); all demos stopped
    after. ``app`` is the service the demos app asks (``/internal/demos``, bundle grants)."""
    async with demos_stack(app) as (c, manager, _demos):
        yield c, manager


async def wait_served(client: httpx.AsyncClient, url: str, timeout: float = 30.0,
                      headers: dict | None = None) -> httpx.Response:
    """GET until the response is no longer the starting page / 503 demo_starting."""
    deadline = time.monotonic() + timeout
    while True:
        r = await client.get(url, headers=headers or {"Accept": "text/html"})
        starting = (r.status_code == 200 and "Starting demo" in r.text and "refresh" in
                    {k.lower() for k in r.headers}) or (r.status_code == 503 and "demo_starting" in r.text)
        if not starting:
            return r
        if time.monotonic() >= deadline:
            raise AssertionError(f"{url} still starting after {timeout}s")
        await asyncio.sleep(0.3)


def group_alive(pid: int) -> bool:
    try:
        os.killpg(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


@pytest.fixture
def h():
    """Helpers (conftest modules can't be imported under --import-mode=importlib)."""
    from types import SimpleNamespace

    return SimpleNamespace(wait_served=wait_served, group_alive=group_alive)
