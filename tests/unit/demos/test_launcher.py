"""Launcher pure helpers: ids, paths, argv, scrubbed env, link check, tree check."""

from __future__ import annotations

import os

import pytest

from code0.demos import launcher
from code0.demos.manifest import Manifest

BID = "b_abcdefghij"


@pytest.mark.parametrize("value,ok", [
    (BID, True), ("b_2345672345", True), ("b_ABCDEFGHIJ", False), ("b_abcdefghi", False),
    ("b_abcdefghijk", False), ("../etc", False), ("b_abcdefghi1", False), ("", False),
    ("b_abcdefghij/..", False), ("b_abcdefghij\n", False),
])
def test_valid_build_id(value, ok):
    assert launcher.valid_build_id(value) is ok


def test_upstream_path_strips_prefix_for_asgi_only():
    assert launcher.upstream_path("asgi", BID, "/static/a.css") == "/static/a.css"
    assert launcher.upstream_path("wsgi", BID, "/static/a.css") == f"/apps/{BID}/static/a.css"
    assert launcher.upstream_path("asgi", BID, "x") == "/x"


def test_launch_argv(monkeypatch):
    from code0.config import reset_settings

    monkeypatch.setenv("CODE0_UV_BIN", "/opt/uv --quiet")
    reset_settings()
    asgi = launcher.launch_argv(BID, Manifest(version=1, kind="asgi", app="app.main:app"), 4321)
    # Phase 5 (M6): the server comes from the MVP's lock (--no-sync, no --with); legacy cases in
    # tests/unit/demos/test_launch_argv.py
    assert asgi == ["/opt/uv", "--quiet", "run", "--frozen", "--no-sync", "uvicorn",
                    "app.main:app", "--host", "127.0.0.1", "--port", "4321", "--root-path", f"/apps/{BID}"]
    wsgi = launcher.launch_argv(BID, Manifest(version=1, kind="wsgi", app="wsgi:app"), 4321)
    assert wsgi[:6] == ["/opt/uv", "--quiet", "run", "--frozen", "--no-sync", "gunicorn"]
    assert "--bind" in wsgi and "127.0.0.1:4321" in wsgi


def test_demo_env_is_scrubbed(monkeypatch, tmp_path):
    for k in ("CODE0_SESSION_SECRET", "CODE0_DATABASE_URL", "CLAUDE_CODE_OAUTH_TOKEN",
              "ANTHROPIC_API_KEY", "AWS_SECRET_ACCESS_KEY", "VIRTUAL_ENV"):
        monkeypatch.setenv(k, "leak")
    monkeypatch.setenv("UV_CACHE_DIR", "/cache/uv")
    env = launcher.demo_env(BID, tmp_path, 4321, "wsgi")
    assert "leak" not in env.values()
    assert set(env) <= {"PATH", "HOME", "LANG", "UV_CACHE_DIR", "ROOT_PATH", "BASE_PATH", "DATA_DIR",
                        "PORT", "PYTHONUNBUFFERED", "SCRIPT_NAME"}
    assert env["SCRIPT_NAME"] == env["ROOT_PATH"] == env["BASE_PATH"] == f"/apps/{BID}"
    assert env["DATA_DIR"] == str(tmp_path / "data") and env["PORT"] == "4321"
    assert env["UV_CACHE_DIR"] == "/cache/uv"
    assert "SCRIPT_NAME" not in launcher.demo_env(BID, tmp_path, 1, "asgi")


@pytest.mark.parametrize("html,bad", [
    ('<a href="api/items">x</a><img src="static/a.png">', None),
    (f'<link href="/apps/{BID}/static/a.css"><form action="/apps/{BID}/add">', None),
    ('<a href="https://example.com/x">ext</a><a href="//cdn.example.com/x.js">', None),
    ('<link rel="stylesheet" href="/static/a.css">', "/static/a.css"),
    ("<form action='/add'>", "/add"),
    ('<a href="/">home</a>', "/"),
])
def test_absolute_link_problem(html, bad):
    problem = launcher.absolute_link_problem(BID, html)
    if bad is None:
        assert problem is None
    else:
        assert f'"{bad}"' in problem


def test_check_tree(tmp_path):
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "f.txt").write_text("x")
    os.symlink("f.txt", tmp_path / "a" / "ok")
    os.symlink("../a", tmp_path / "a" / "dir_ok")
    assert launcher.check_tree(tmp_path) is None
    os.symlink("../../..", tmp_path / "a" / "up")
    assert "a/up" in launcher.check_tree(tmp_path)


def test_extract_rejects_bad_id_and_missing_bundle(tmp_path):
    from code0.storage import get_storage

    with pytest.raises(launcher.PrepareError) as bad:
        launcher.extract("../x", get_storage(), tmp_path / "d")
    assert bad.value.status == 404
    with pytest.raises(launcher.SnapshotMissing) as missing:
        launcher.extract(BID, get_storage(), tmp_path / "d")
    assert missing.value.status == 404 and not (tmp_path / "d").exists()


def test_extract_rejects_garbage_bundle(tmp_path):
    from code0.storage import bundle_key, get_storage

    get_storage().put_bytes(bundle_key(BID), b"not a git bundle")
    with pytest.raises(launcher.PrepareError) as exc:
        launcher.extract(BID, get_storage(), tmp_path / "d")
    assert "could not be unpacked" in exc.value.reason


# ---- process groups: stop + startup sweep ---------------------------------------------------------


def _group_alive(pgid: int) -> bool:
    """A non-zombie process is in the group (macOS answers killpg(…, 0) with EPERM for a group of
    zombies, so ask ps)."""
    import subprocess

    out = subprocess.run(["ps", "-A", "-o", "pgid=,stat="], capture_output=True, text=True).stdout
    return any(line.split()[0] == str(pgid) and not line.split()[1].startswith("Z")
               for line in out.splitlines() if line.strip())


def _wait_gone(pgid: int, timeout: float = 5.0) -> bool:
    import time as _t

    end = _t.monotonic() + timeout
    while _t.monotonic() < end:
        if not _group_alive(pgid):
            return True
        _t.sleep(0.05)
    return False


def test_stop_kills_group_after_leader_exited(tmp_path):
    """uv (the group leader) can exit while the server it ran is still in the group; the old
    os.getpgid(popen.pid) raised then and the server was never killed."""
    import subprocess
    import sys

    popen = subprocess.Popen(["/bin/sh", "-c", f"{sys.executable} -c 'import time; time.sleep(60)' &"
                              " exit 0"], start_new_session=True)
    popen.wait(timeout=5)  # leader gone (and reaped); its child still holds the group
    assert _group_alive(popen.pid)
    proc = launcher.DemoProcess(build_id="b_aaaaaaaaaa", port=1, popen=popen, dir=tmp_path)
    launcher.stop(proc, grace_s=0.5)
    assert _wait_gone(popen.pid)
    launcher.stop(proc, grace_s=0.1)  # safe twice


def _sleeper(port: int):
    import subprocess
    import sys

    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)", "--port", str(port)],
                            start_new_session=True)


def test_startup_sweep_kills_recorded_demo_and_removes_leftovers(tmp_path):
    from code0.demos.manager import DemoManager

    demos = tmp_path / "demos"
    stale, unrelated = demos / "b_aaaaaaaaaa", demos / "b_bbbbbbbbbb"
    for d in (stale, unrelated):
        (d / "data").mkdir(parents=True)
        launcher.log_path(d).write_text("old log\n")
    live = _sleeper(48123)
    other = _sleeper(48999)  # pid recorded with a port it doesn't have: a recycled pid, never killed
    try:
        launcher.pid_path(stale).write_text(f"{live.pid} 48123\n")
        launcher.pid_path(unrelated).write_text(f"{other.pid} 48124\n")
        (demos / "b_cccccccccc.log").write_text("orphan log\n")
        m = DemoManager(demos_dir=demos, storage=None, max_running=2, idle_s=60,
                        is_ready=lambda _b: True)
        assert m.sweep_stale() == ["b_aaaaaaaaaa", "b_bbbbbbbbbb", "b_cccccccccc"]
        assert live.wait(timeout=5) is not None
        assert other.poll() is None
        assert list(demos.iterdir()) == []
    finally:
        for p in (live, other):
            if p.poll() is None:
                p.kill()
                p.wait()


def test_start_records_pid_file(tmp_path, monkeypatch):
    from code0.demos.manifest import Manifest

    monkeypatch.setattr(launcher, "launch_argv", lambda *_a: [
        "/bin/sh", "-c", "sleep 30"])
    d = tmp_path / "b_aaaaaaaaaa"
    proc = launcher.start("b_aaaaaaaaaa", d, Manifest(version=1, kind="asgi", app="a:b"), 40001)
    try:
        assert launcher.pid_path(d).read_text().split() == [str(proc.popen.pid), "40001"]
    finally:
        launcher.stop(proc, grace_s=0.5)
