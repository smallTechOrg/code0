"""R3-E required tests 4 and 7 — ``worker/screens.py``: the plan's mock picture (no network, no script, cut at
4000 px, no browser → a plain reason) and ``capture`` (before/after of the fixture app at two commits).
Real headless Chromium through Playwright; nothing leaves the machine except 127.0.0.1."""

from __future__ import annotations

import http.server
import os
import secrets
import shutil
import struct
import subprocess
import threading
from pathlib import Path

import pytest

from code0.repo.schema import PlanPage
from code0.worker import screens

FIXTURE = Path(__file__).resolve().parents[2] / "fixtures" / "repo_pyapp"
GIT_ENV = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@x", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}


def png_size(path: Path) -> tuple[int, int]:
    data = path.read_bytes()
    assert data.startswith(screens.PNG_SIGNATURE)
    return struct.unpack(">II", data[16:24])


def git(cwd, *args) -> str:
    return subprocess.run(["git", *args], cwd=cwd, env=GIT_ENV, check=True, capture_output=True,
                          text=True).stdout.strip()


class Spy(http.server.ThreadingHTTPServer):
    def __init__(self):
        self.hits: list[str] = []
        spy = self

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                spy.hits.append(self.path)
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.end_headers()
                self.wfile.write(screens.PNG_SIGNATURE)

        super().__init__(("127.0.0.1", 0), H)
        self.thread = threading.Thread(target=self.serve_forever, daemon=True)
        self.thread.start()

    @property
    def port(self) -> int:
        return self.server_address[1]

    def close(self) -> None:
        self.shutdown()
        self.server_close()


@pytest.fixture
def spy():
    s = Spy()
    yield s
    s.close()


PAGE = "<!doctype html><html><head><meta charset=utf-8><title>mock</title></head><body>{}</body></html>"


def test_render_mock_draws_a_png_1280_wide(tmp_path):
    out = tmp_path / "mock.png"
    assert screens.render_mock(PAGE.format("<h1 style='color:#1d4ed8'>Hello there</h1>"), out) is None
    w, h = png_size(out)
    assert w == 1280 and 600 <= h <= 4000 and out.stat().st_size <= 5 * 1024 * 1024


def test_render_mock_cuts_a_tall_page_at_4000_px(tmp_path):
    out = tmp_path / "tall.png"
    assert screens.render_mock(PAGE.format("<div style='height:9000px;background:#ccd'>tall</div>"), out) is None
    assert png_size(out) == (1280, 4000)


def test_render_mock_blocks_every_network_request(tmp_path, spy):
    out = tmp_path / "mock.png"
    html = PAGE.format(f"<h1>x</h1><img src='http://127.0.0.1:{spy.port}/x.png'>"
                       f"<link rel=stylesheet href='http://127.0.0.1:{spy.port}/s.css'>"
                       f"<div style=\"background:url('http://127.0.0.1:{spy.port}/bg.png');height:50px\"></div>"
                       "<img src='data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=='>")
    assert screens.render_mock(html, out) is None
    assert out.is_file() and spy.hits == []


def test_render_mock_runs_no_script(tmp_path, monkeypatch):
    titles: list[str] = []
    real = screens._shot

    def watching(page, path):
        titles.append(page.title())
        return real(page, path)

    monkeypatch.setattr(screens, "_shot", watching)
    html = PAGE.format("<h1>x</h1><script>document.title = 'HACKED'; document.body.innerHTML = 'gone'</script>"
                       "<img src='x' onerror=\"document.title='HACKED2'\">")
    assert screens.render_mock(html, tmp_path / "m.png") is None
    assert titles == ["mock"]


def test_render_mock_without_a_browser_says_so(tmp_path, monkeypatch):
    def broken(p):
        raise RuntimeError("Executable doesn't exist")

    monkeypatch.setattr(screens, "launch_browser", broken)
    out = tmp_path / "mock.png"
    assert screens.render_mock(PAGE.format("x"), out) == "No browser on the build machine."
    assert not out.exists()


def test_render_mock_never_raises_on_a_bad_page_or_path(tmp_path):
    out = tmp_path / "no" / "such" / "dir" / "m.png"
    assert screens.render_mock(PAGE.format("<h1>fine</h1>"), out) is None       # the directory is created
    assert screens.render_mock("\x00\x00 not html <<<", tmp_path / "b.png") in (None, screens.MOCK_FAILED)


# ---- capture ----------------------------------------------------------------------------------------------


@pytest.fixture
def two_commits(tmp_path):
    repo = tmp_path / "app"
    shutil.copytree(FIXTURE, repo, ignore=shutil.ignore_patterns(".git", "__pycache__", ".venv"))
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "one")
    base = git(repo, "rev-parse", "HEAD")
    app = repo / "greet" / "app.py"
    app.write_text(app.read_text().replace('HEADING = "Hello, world"', 'HEADING = "Hello there, friend"'))
    git(repo, "commit", "-qam", "two")
    return repo, base


APP_COMMAND = "python3 -m greet.app --port $PORT"


def test_capture_takes_before_and_after_pictures_of_every_page(tmp_path, two_commits):
    repo, base = two_commits
    out = tmp_path / "shots"
    pairs, note = screens.capture(repo, base, [PlanPage(path="/", label="Home"),
                                               PlanPage(path="/api/greet?name=Ana", label="API")],
                                  APP_COMMAND, out)
    assert note is None
    assert [n for n, _, _ in pairs] == [1, 2]
    for n, before, after in pairs:
        assert before == out / f"before-{n}.png" and after == out / f"after-{n}.png"
        assert png_size(before)[0] == 1280 and png_size(after)[0] == 1280
    _, b1, a1 = pairs[0]
    assert b1.read_bytes() != a1.read_bytes()                      # the heading changed
    # the base version was checked out in a throw-away worktree that is gone, the workspace is untouched
    assert git(repo, "worktree", "list").count("\n") == 0
    assert git(repo, "status", "--porcelain") == ""


def test_capture_an_app_that_never_listens_says_so_and_leaves_nothing_running(tmp_path, two_commits, monkeypatch):
    repo, base = two_commits
    monkeypatch.setattr(screens, "APP_START_WAIT_S", 2.0)          # the test seam: 2 s instead of 5 minutes
    number = f"9{secrets.randbelow(10**6):06d}.25"                 # unique: nothing else on the machine has it
    pairs, note = screens.capture(repo, base, [PlanPage(path="/", label="Home")],
                                  f"sleep {number}", tmp_path / "shots")
    assert (pairs, note) == ([], "The app didn't start within 5 minutes on the base version.")
    ps = subprocess.run(["ps", "-axo", "command="], capture_output=True, text=True).stdout
    assert number not in ps
    assert git(repo, "worktree", "list").count("\n") == 0


def test_capture_the_changed_version_failing_keeps_no_half_pair(tmp_path, two_commits, monkeypatch):
    repo, base = two_commits
    monkeypatch.setattr(screens, "APP_START_WAIT_S", 3.0)
    # serves on the base commit only: the file below exists in the base tree but not in the changed one
    app = repo / "greet" / "app.py"
    git(repo, "rm", "-q", "greet/app.py")
    git(repo, "commit", "-qm", "three: remove the app")
    assert not app.exists()
    pairs, note = screens.capture(repo, base, [PlanPage(path="/", label="Home")], APP_COMMAND, tmp_path / "s")
    assert pairs == [] and note == "The app didn't start within 5 minutes on the changed version."
    assert not list((tmp_path / "s").glob("*.png"))


def test_capture_without_a_browser_or_pages(tmp_path, two_commits, monkeypatch):
    repo, base = two_commits
    assert screens.capture(repo, base, [], APP_COMMAND, tmp_path / "s") == ([], None)

    def broken(p):
        raise RuntimeError("no chromium")

    monkeypatch.setattr(screens, "launch_browser", broken)
    assert screens.capture(repo, base, [PlanPage(path="/", label="Home")], APP_COMMAND, tmp_path / "s") == (
        [], "No browser on the build machine.")


def test_the_apps_env_carries_no_code0_secrets(monkeypatch):
    monkeypatch.setenv("CODE0_GITHUB_TOKEN", "ghp_x")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-x")
    monkeypatch.setenv("CODE0_SESSION_SECRET", "s" * 40)
    env = screens._app_env({"EXTRA": "1"})
    assert "PATH" in env and env["CI"] == "1" and env["EXTRA"] == "1"
    assert not [k for k in env if k.startswith(("CODE0_", "CLAUDE", "ANTHROPIC", "GITHUB"))]
