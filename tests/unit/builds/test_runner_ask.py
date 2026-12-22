"""The runners' ``ask`` command (R4-D, spec/architecture.md → "Cloud Run"): ``worker ask <id>`` with a 900 s
execution timeout on Cloud Run, ``…/worker ask <id>`` and ``logs/ask-<id>.log`` locally; ``run`` is unchanged."""

from __future__ import annotations

import sys

from code0.builds import runner as runner_mod
from code0.builds.runner import LocalRunner, worker_argv, worker_log_path
from code0.builds.runner_cloudrun import CloudRunJobRunner
from code0.config import Settings

ASK = "a_aaaaaaaaaa"


def settings(**kw) -> Settings:
    base = dict(_env_file=None, runner="cloudrun", gcp_project="proj-x", gcp_region="us-central1",
                job_name="code0-worker", job_timeout_s=7200)
    return Settings(**{**base, **kw})


def test_cloud_run_ask_request():
    r = CloudRunJobRunner(settings())
    req = r.build_request(ASK, {"CODE0_ASK_CLAIM": "one-time", "CODE0_STORAGE": "service",
                                "CODE0_INTERNAL_URL": "https://code0.example", "CODE0_DATABASE_URL": "pg://x"},
                          command="ask")
    [co] = req.overrides.container_overrides
    assert list(co.args) == ["worker", "ask", ASK]
    env = {e.name: e.value for e in co.env}
    assert env == {"CODE0_ASK_CLAIM": "one-time", "CODE0_STORAGE": "service",
                   "CODE0_INTERNAL_URL": "https://code0.example"}
    assert req.overrides.timeout.total_seconds() == 900
    assert req.overrides.task_count == 1


def test_cloud_run_run_request_is_unchanged():
    r = CloudRunJobRunner(settings())
    plain = r.build_request("b_abcdefghij", {"CODE0_BUILD_CLAIM": "c"})
    explicit = r.build_request("b_abcdefghij", {"CODE0_BUILD_CLAIM": "c"}, command="run")
    assert type(plain).serialize(plain) == type(explicit).serialize(explicit)
    [co] = plain.overrides.container_overrides
    assert list(co.args) == ["worker", "run", "b_abcdefghij"]
    assert plain.overrides.timeout.total_seconds() == 7200


def test_local_ask_argv_and_log_path(tmp_path):
    s = Settings(_env_file=None, worker_cmd="python3 -m code0.worker", data_dir=tmp_path)
    assert worker_argv(ASK, s, command="ask") == ["python3", "-m", "code0.worker", "ask", ASK]
    assert worker_argv("b_abcdefghij", s) == ["python3", "-m", "code0.worker", "run", "b_abcdefghij"]
    assert worker_log_path(ASK, s, command="ask") == tmp_path / "logs" / f"ask-{ASK}.log"
    assert worker_log_path("b_abcdefghij", s) == tmp_path / "logs" / "worker-b_abcdefghij.log"


def test_local_runner_starts_the_ask_worker_with_the_claim_and_logs_to_ask_log(tmp_path, monkeypatch):
    probe = tmp_path / "probe.py"
    probe.write_text("import os, sys, json\n"
                     "print(json.dumps({'argv': sys.argv[1:], 'claim': os.environ.get('CODE0_ASK_CLAIM'),"
                     " 'db': os.environ.get('CODE0_DATABASE_URL')}))\n")
    monkeypatch.setenv("CODE0_WORKER_CMD", f"{sys.executable} {probe}")
    monkeypatch.setenv("CODE0_DATA_DIR", str(tmp_path / "data"))
    from code0.config import reset_settings

    reset_settings()
    runner = LocalRunner()
    ref = runner.start(ASK, {"CODE0_ASK_CLAIM": "one-time", "CODE0_STORAGE": "service"}, command="ask")
    pid = runner_mod.parse_ref(ref)
    import os
    import time

    log = tmp_path / "data" / "logs" / f"ask-{ASK}.log"
    deadline = time.time() + 15
    while time.time() < deadline and not (log.exists() and log.read_text().strip()):
        time.sleep(0.05)
    import json

    rec = json.loads(log.read_text().strip().splitlines()[-1])
    assert rec["argv"] == ["ask", ASK] and rec["claim"] == "one-time" and rec["db"] is None
    assert not (tmp_path / "data" / "logs" / f"worker-{ASK}.log").exists()
    assert pid > 0 and os is not None
