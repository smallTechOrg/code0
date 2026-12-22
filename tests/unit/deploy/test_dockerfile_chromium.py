"""R3-H: the image carries Chromium for the worker's screenshots (``worker/screens.py``).

Checked as text (Docker is not available in every dev environment): the system libraries are installed
as root (``playwright install-deps chromium``) before ``USER code0``, the browser itself after it (so it
lands in the code0 user's ``~/.cache/ms-playwright``), and ``playwright`` is a runtime dependency (the
image installs ``--no-dev``)."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
DOCKERFILE = (ROOT / "deploy" / "Dockerfile").read_text()


def _at(pattern: str) -> int:
    m = re.search(pattern, DOCKERFILE, re.M)
    assert m, f"{pattern!r} not in the Dockerfile"
    return m.start()


def test_install_deps_runs_as_root_before_the_user_switch():
    user = _at(r"^USER code0$")
    deps = _at(r"playwright install-deps chromium")
    assert deps < user
    assert _at(r"^RUN uv sync --frozen --no-dev --no-install-project") < deps     # playwright is installed


def test_browser_install_runs_as_code0_after_the_user_switch():
    user = _at(r"^USER code0$")
    browser = _at(r"^RUN playwright install chromium")
    assert browser > user and browser > _at(r"^ENV HOME=/home/code0")
    assert "from playwright.sync_api import sync_playwright" in DOCKERFILE
    assert "install-deps chromium" not in DOCKERFILE[user:]      # no root-only step after dropping root


def test_playwright_is_a_runtime_dependency():
    deps = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["dependencies"]
    assert any(re.match(r"playwright\b", d) for d in deps)


def test_header_comment_names_chromium():
    assert "Chromium" in DOCKERFILE.split("FROM ", 1)[0]


def test_playwright_driver_runtime_lib_is_installed_before_install_deps():
    # Cloud Build (2026-12-22): playwright's bundled node failed with "libatomic.so.1: cannot open shared object".
    assert "libatomic1" in DOCKERFILE[:DOCKERFILE.index("playwright install-deps chromium")]
