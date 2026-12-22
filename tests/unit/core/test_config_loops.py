"""R1-S: ``Settings.in_process_loops`` is derived from ``CODE0_ENV`` and nothing else."""

from __future__ import annotations

import pytest

from code0.config import Settings

SECRET = "s" * 40
PUBLIC = "https://code0-123.us-central1.run.app"
DEMOS = "https://code0-demos-123.us-central1.run.app"


def test_production_has_no_in_process_loops_and_local_has():
    prod = Settings(_env_file=None, env="production", session_secret=SECRET, public_url=PUBLIC,
                    demos_url=DEMOS, scheduler_sa_email="s@x.iam.gserviceaccount.com",
                    demos_sa_email="d@x.iam.gserviceaccount.com")
    assert prod.in_process_loops is False
    assert Settings(_env_file=None, env="local").in_process_loops is True


def test_no_setting_or_env_var_changes_it(monkeypatch):
    assert not any("loop" in name.lower() for name in Settings.model_fields)
    monkeypatch.setenv("CODE0_IN_PROCESS_LOOPS", "1")
    monkeypatch.setenv("CODE0_LOOPS", "1")
    s = Settings(_env_file=None, env="production", session_secret=SECRET, public_url=PUBLIC,
                 demos_url=DEMOS, scheduler_sa_email="s@x.iam.gserviceaccount.com",
                 demos_sa_email="d@x.iam.gserviceaccount.com")
    assert s.in_process_loops is False
    with pytest.raises((AttributeError, ValueError)):
        s.in_process_loops = True    # read-only
