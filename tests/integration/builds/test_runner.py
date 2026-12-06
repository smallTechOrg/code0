"""LocalRunner against real subprocesses (the stub worker)."""

from __future__ import annotations

import os
import shlex
import sys

import pytest

from code0.builds.runner import LocalRunner, get_runner, parse_ref, worker_argv, worker_log_path
from code0.config import get_settings, reset_settings


def test_default_worker_cmd_is_python_m_code0_worker(monkeypatch):
    monkeypatch.delenv("CODE0_WORKER_CMD", raising=False)
    reset_settings()
    assert worker_argv("b_abcdefghij") == [sys.executable, "-m", "code0.worker", "run", "b_abcdefghij"]


def test_start_spawns_exact_command_in_own_group_with_claim_and_log(stub_worker, h, monkeypatch):
    # B3 (slice 4B): the worker gets the claim + CODE0_STORAGE=service, never a DB URL or a secret
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sentinel-oauth")
    monkeypatch.setenv("CODE0_GITHUB_TOKEN", "sentinel-gh")
    runner = LocalRunner()
    ref = runner.start("b_aaaaaaaaaa", {"CODE0_BUILD_CLAIM": "", "CODE0_STORAGE": "service",
                                        "CODE0_BUILD_TOKEN": "tok-123"})
    try:
        pid = parse_ref(ref)
        rec = h.wait_for(lambda: stub_worker.record("b_aaaaaaaaaa").get("pid") and
                         stub_worker.record("b_aaaaaaaaaa"))
        expected = shlex.split(get_settings().worker_cmd) + ["run", "b_aaaaaaaaaa"]
        assert rec["argv"] == expected[1:]  # sys.argv of the script = argv minus the interpreter
        assert rec["pid"] == pid and rec["pgid"] == pid  # its own process group
        assert rec["env_db"] == [] and rec["env_storage"] == "service"   # no DB URL reaches a worker
        assert rec["env_secrets"] == []                                   # …and no secret
        assert "token_sha256" not in rec                                  # a legacy token is dropped
        assert rec["cwd"] == os.getcwd()
        assert worker_log_path("b_aaaaaaaaaa").exists()
        assert runner.is_alive(ref)
    finally:
        runner.stop(ref)
    assert not runner.is_alive(ref)


def test_stop_kills_sigterm_ignoring_worker_and_its_grandchild(stub_worker, h):
    stub_worker.mode("ignore_term")
    runner = LocalRunner()
    ref = runner.start("b_bbbbbbbbbb", {})
    rec = h.wait_for(lambda: stub_worker.record("b_bbbbbbbbbb").get("grandchild_pid") and
                     stub_worker.record("b_bbbbbbbbbb"))
    runner.stop(ref)
    assert not h.pid_alive(rec["pid"])
    assert not h.pid_alive(rec["grandchild_pid"])


def test_foreign_pid_after_restart_is_probed_and_stopped(stub_worker, h):
    first = LocalRunner()
    ref = first.start("b_cccccccccc", {})
    h.wait_for(lambda: stub_worker.record("b_cccccccccc").get("pid"))
    restarted = LocalRunner()  # a new server process knows the worker only by its ref
    assert restarted.is_alive(ref)
    restarted.stop(ref)
    first.is_alive(ref)  # reap our own zombie
    assert not h.pid_alive(parse_ref(ref))


def test_bad_refs_and_missing_command(monkeypatch, tmp_path):
    runner = LocalRunner()
    assert runner.is_alive("cloudrun:exec-1") is False
    assert runner.is_alive("local:notapid") is False
    runner.stop("garbage")  # no-op, no exception
    monkeypatch.setenv("CODE0_WORKER_CMD", str(tmp_path / "does-not-exist"))
    reset_settings()
    from code0.builds.runner import RunnerError

    with pytest.raises(RunnerError):
        LocalRunner().start("b_dddddddddd", {})


def test_get_runner_selects_by_code0_runner(monkeypatch):
    from code0.builds.runner_cloudrun import CloudRunJobRunner

    monkeypatch.setenv("CODE0_RUNNER", "cloudrun")
    monkeypatch.setenv("CODE0_GCP_PROJECT", "proj-x")
    reset_settings()
    assert isinstance(get_runner(), CloudRunJobRunner)  # constructing it makes no API call
    monkeypatch.setenv("CODE0_RUNNER", "local")
    reset_settings()
    assert isinstance(get_runner(), LocalRunner)


def test_reused_pid_that_is_not_a_group_leader_is_never_killed(h):
    """After a restart a stale ref's pid may belong to someone else: not ours → not alive, not killed."""
    import subprocess
    import sys

    stranger = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])  # our group
    try:
        assert os.getpgid(stranger.pid) != stranger.pid
        ref = f"local:{stranger.pid}"
        fresh = LocalRunner()
        assert fresh.is_alive(ref) is False
        fresh.stop(ref)
        assert stranger.poll() is None and h.pid_alive(stranger.pid)
    finally:
        stranger.kill()
        stranger.wait(timeout=5)


def test_worker_env_strips_every_secret_and_database_url():
    from code0.builds.runner import WORKER_ENV_STRIPPED, worker_env

    base = {k: "secret" for k in WORKER_ENV_STRIPPED} | {"PATH": "/bin", "CODE0_DATA_DIR": "/d"}
    env = worker_env(base, {"CODE0_BUILD_CLAIM": "c", "CODE0_DATABASE_URL": "postgresql://x"})
    assert env == {"PATH": "/bin", "CODE0_DATA_DIR": "/d", "CODE0_BUILD_CLAIM": "c"}
    for k in ("CODE0_DATABASE_URL", "CODE0_TEST_DATABASE_URL", "CODE0_SESSION_SECRET",
              "CODE0_ZER0_CLIENT_SECRET", "CODE0_GITHUB_TOKEN", "CODE0_MCP_TOKEN",
              "CODE0_CREDENTIALS_KEY", "CLAUDE_CODE_OAUTH_TOKEN"):
        assert k in WORKER_ENV_STRIPPED
