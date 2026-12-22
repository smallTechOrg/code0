"""Headless Chromium for repo changes (spec/agent.md §4.11; R3-E): the plan's mock picture and the
before/after page screenshots (R3-F calls ``capture``).

``render_mock(html, out)`` draws the plan's self-contained ``mock_html``: JavaScript off, **every network
request aborted** (only ``data:`` URLs load — a mock can't call out or pull a font), 1280×800, full page
cut at 4000 px, PNG ≤ 5 MB else a viewport-only shot. It returns ``None`` on success or a plain reason
(shown next to the plan); it never raises.

``capture(ws, base_sha, pages, app_command, out_dir)`` starts the repository's app twice — the base
version (a ``git worktree`` at ``base_sha``) and the changed workspace — each as ``bash -lc
<app_command>`` in its own process group with ``PORT`` / ``HOST=127.0.0.1``, waits until
``http://127.0.0.1:$PORT/`` answers any HTTP status, takes a full-page PNG per page, and kills the group.
A page is kept only when both sides worked. Any failure is a plain sentence, never an exception.

Runs in the worker process: no database imports.
"""

from __future__ import annotations

import os
import shutil
import signal
import socket
import struct
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from code0.logging import get_logger

log = get_logger("code0.worker.screens")

VIEWPORT = {"width": 1280, "height": 800}
MAX_HEIGHT = 4000
MAX_PNG_BYTES = 5 * 1024 * 1024
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
APP_START_WAIT_S = 300.0          # test seam: a test shortens it
PAGE_TIMEOUT_MS = 30_000
KILL_GRACE_S = 3.0

NO_BROWSER = "No browser on the build machine."
MOCK_FAILED = "The mock picture couldn't be drawn."

_APP_ENV_KEEP = ("PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "TERM", "USER", "SHELL", "UV_CACHE_DIR",
                 "PLAYWRIGHT_BROWSERS_PATH", "XDG_CACHE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME")


def launch_browser(p: Any):
    """Start headless Chromium (a seam: tests make it fail). Raises when there is none."""
    return p.chromium.launch()


def _png_height(data: bytes) -> int:
    if len(data) < 24 or not data.startswith(PNG_SIGNATURE):
        return 0
    return struct.unpack(">I", data[20:24])[0]


def _shot(page: Any, path: Path) -> bool:
    """A full-page PNG, 1280 wide, cut at 4000 px; > 5 MB → a viewport-only shot. False if unusable."""
    data = page.screenshot(full_page=True)
    if _png_height(data) > MAX_HEIGHT:
        data = page.screenshot(full_page=True, clip={"x": 0, "y": 0, "width": VIEWPORT["width"],
                                                     "height": MAX_HEIGHT})
    if len(data) > MAX_PNG_BYTES:
        data = page.screenshot(full_page=False)
    if not data.startswith(PNG_SIGNATURE) or len(data) > MAX_PNG_BYTES:
        return False
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_bytes(data)
    return True


def render_mock(html: str, out: Path) -> str | None:
    """Draw ``html`` to ``out`` (PNG). ``None`` = done; otherwise the plain reason."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return NO_BROWSER
    try:
        with sync_playwright() as p:
            try:
                browser = launch_browser(p)
            except Exception:  # noqa: BLE001 — no Chromium installed / not launchable
                log.warning("mock_browser_missing", exc_info=True)
                return NO_BROWSER
            try:
                ctx = browser.new_context(viewport=dict(VIEWPORT), java_script_enabled=False)

                def only_data(route) -> None:
                    if route.request.url.startswith("data:"):
                        route.continue_()
                    else:
                        route.abort()

                ctx.route("**/*", only_data)
                page = ctx.new_page()
                page.set_content(html, wait_until="load", timeout=PAGE_TIMEOUT_MS)
                if not _shot(page, Path(out)):
                    return MOCK_FAILED
            finally:
                browser.close()
    except Exception:  # noqa: BLE001 — a mock that can't be drawn never fails the plan
        log.warning("mock_render_failed", exc_info=True)
        return MOCK_FAILED
    return None


# ---- before / after screenshots ---------------------------------------------------------------------------


def _app_env(extra: dict[str, str] | None) -> dict[str, str]:
    env = {k: os.environ[k] for k in _APP_ENV_KEEP if k in os.environ}
    env.setdefault("CI", "1")
    env.update(extra or {})
    return env


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _answers(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=2):
            return True
    except urllib.error.HTTPError:
        return True       # any HTTP status counts
    except (urllib.error.URLError, OSError, ValueError):
        return False


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _kill_group(proc: subprocess.Popen | None) -> None:
    """SIGTERM, then SIGKILL, the app's whole process group (``proc`` leads it); reap the leader."""
    if proc is None:
        return
    pgid = proc.pid
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.killpg(pgid, sig)
        except (ProcessLookupError, PermissionError):
            pass
        deadline = time.monotonic() + KILL_GRACE_S
        while time.monotonic() < deadline:
            proc.poll()                       # reap the leader: a zombie still counts as a member
            if not _group_alive(pgid):
                return
            time.sleep(0.05)


class _Side:
    """One running copy of the app."""

    def __init__(self, root: Path, app_command: str, env: dict[str, str]):
        self.port = _free_port()
        self.proc: subprocess.Popen | None = subprocess.Popen(
            ["bash", "-lc", app_command], cwd=root, env={**env, "PORT": str(self.port),
                                                           "HOST": "127.0.0.1"},
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True)

    def wait_ready(self, wait_s: float) -> bool:
        deadline = time.monotonic() + wait_s
        while time.monotonic() < deadline:
            if self.proc is not None and self.proc.poll() is not None and not _answers(self.port):
                return False       # the command ended without serving
            if _answers(self.port):
                return True
            time.sleep(0.2)
        return False

    def stop(self) -> None:
        _kill_group(self.proc)
        self.proc = None


def _grab(side: _Side, browser: Any, pages: list[Any], out_dir: Path, name: str) -> dict[int, Path]:
    """Screenshots of the pages of one running app: ``{n: path}`` for the pages that worked."""
    got: dict[int, Path] = {}
    ctx = browser.new_context(viewport=dict(VIEWPORT))
    try:
        for n, page_spec in enumerate(pages, start=1):
            page = ctx.new_page()
            try:
                page.goto(f"http://127.0.0.1:{side.port}{page_spec.path}", wait_until="networkidle",
                          timeout=PAGE_TIMEOUT_MS)
                path = out_dir / f"{name}-{n}.png"
                if _shot(page, path):
                    got[n] = path
            except Exception:  # noqa: BLE001 — one page failing leaves the others
                log.warning("page_screenshot_failed", extra={"side": name, "n": n}, exc_info=True)
            finally:
                page.close()
    finally:
        ctx.close()
    return got


def capture(ws: Path, base_sha: str, pages: list[Any], app_command: str, out_dir: Path, *,
            env: dict[str, str] | None = None) -> tuple[list[tuple[int, Path, Path]], str | None]:
    """``([(n, before_png, after_png), …], note)``; ``note`` is a plain sentence when something failed
    (the pairs that worked are still returned). Never raises."""
    ws, out_dir = Path(ws), Path(out_dir)
    if not pages or not app_command:
        return [], None
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return [], NO_BROWSER
    out_dir.mkdir(parents=True, exist_ok=True)
    app_env = _app_env(env)
    worktree = Path(tempfile.mkdtemp(prefix="code0-before-"))
    shutil.rmtree(worktree)                 # `git worktree add` wants to create it
    added = False
    sides: list[_Side] = []
    note: str | None = None
    shots: dict[str, dict[int, Path]] = {"before": {}, "after": {}}
    try:
        with sync_playwright() as p:
            try:
                browser = launch_browser(p)
            except Exception:  # noqa: BLE001
                log.warning("capture_browser_missing", exc_info=True)
                return [], NO_BROWSER
            try:
                add = subprocess.run(["git", "worktree", "add", "--detach", str(worktree), base_sha],
                                     cwd=ws, capture_output=True, text=True, timeout=120, check=False)
                if add.returncode != 0:
                    return [], "code0 couldn't check out the base version to take screenshots."
                added = True
                for name, root, label in (("before", worktree, "base"), ("after", ws, "changed")):
                    side = _Side(root, app_command, app_env)
                    sides.append(side)
                    if not side.wait_ready(APP_START_WAIT_S):
                        note = f"The app didn't start within 5 minutes on the {label} version."
                        side.stop()
                        break
                    shots[name] = _grab(side, browser, pages, out_dir, name)
                    side.stop()
            finally:
                browser.close()
    except Exception:  # noqa: BLE001 — screenshots never fail a build
        log.warning("capture_failed", exc_info=True)
        note = note or "code0 couldn't take screenshots."
    finally:
        for side in sides:
            side.stop()
        shutil.rmtree(worktree, ignore_errors=True)
        if added:      # forget the removed worktree (no forced option anywhere in code0: tests/unit/repo/test_no_merge.py)
            subprocess.run(["git", "worktree", "prune"], cwd=ws, capture_output=True, text=True, timeout=120,
                           check=False)
    pairs = [(n, shots["before"][n], shots["after"][n]) for n in sorted(shots["before"])
             if n in shots["after"]]
    for n in range(1, len(pages) + 1):         # a half pair is not kept
        if (n in shots["before"]) != (n in shots["after"]):
            for stray in (shots["before"].get(n), shots["after"].get(n)):
                if stray is not None:
                    stray.unlink(missing_ok=True)
    if note is None and len(pairs) < len(pages):
        note = "Some pages couldn't be captured."
    return pairs, note


__all__ = ["render_mock", "capture", "launch_browser", "NO_BROWSER", "PNG_SIGNATURE"]
