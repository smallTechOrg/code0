import pytest

from code0.config import ConfigError, Settings


def make(**env):
    return Settings(_env_file=None, **env)


def test_defaults_match_architecture_table(monkeypatch):
    for var in ("CODE0_DATABASE_URL", "CODE0_CLAUDE_BIN", "CODE0_SESSION_SECRET", "CODE0_DATA_DIR",
                "CODE0_TEST_DATABASE_URL"):
        monkeypatch.delenv(var, raising=False)
    s = make()
    assert (s.env, s.host, s.port) == ("local", "127.0.0.1", 8001)
    assert s.public_url == "http://localhost:8001"
    assert s.effective_internal_url == "http://127.0.0.1:8001"
    assert s.database_url == "postgresql+psycopg://sai@/code0?host=/tmp"
    assert s.claude_bin == "claude" and s.intake_model == "claude-sonnet-5-5" and s.build_model == "claude-sonnet-5-5"
    assert s.intake_effort == "low" and s.build_effort == "low"
    assert (s.harness_mode, s.harness_dir) == ("slash", None)
    assert (s.intake_min_rounds, s.intake_max_rounds, s.answer_timeout_min) == (3, 6, 30.0)
    assert (s.demo_max_running, s.demo_idle_min, s.build_max_hours) == (3, 15.0, 6.0)
    assert s.worker_cmd.endswith("-m code0.worker")
    assert s.dev_login is False and s.session_secret_ephemeral is True


def test_internal_url_follows_port():
    assert make(port=9123).effective_internal_url == "http://127.0.0.1:9123"


def test_dev_login_refused_outside_local():
    with pytest.raises(ValueError, match="DEV_LOGIN"):
        make(env="production", dev_login=True, session_secret="s" * 40)


def test_session_secret_required_in_production(monkeypatch):
    monkeypatch.delenv("CODE0_SESSION_SECRET", raising=False)
    with pytest.raises(ValueError, match="SESSION_SECRET"):
        make(env="production")


def test_short_session_secret_rejected():
    with pytest.raises(ValueError, match="32"):
        make(session_secret="short")


def test_min_rounds_above_max_rejected():
    with pytest.raises(ValueError):
        make(intake_min_rounds=5, intake_max_rounds=2)


def test_oauth_token_read_without_prefix(monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "tok-123")
    assert make().claude_code_oauth_token.get_secret_value() == "tok-123"


def test_config_error_is_value_error():
    assert issubclass(ConfigError, ValueError)


FAKE_OAUTH = "fake-oauth-token-QQQQQQQQQQQQQQQQQQQQ"
FAKE_CLIENT_SECRET = "fake-zer0-client-secret-WWWWWWWWWWWW"
FAKE_DB_PASSWORD = "fake-db-password-ZZZZZZZZ"


def _assert_no_secret_in(text: str) -> None:
    for secret in (FAKE_OAUTH, FAKE_CLIENT_SECRET, FAKE_DB_PASSWORD):
        assert secret not in text
        assert secret[:12] not in text  # not even the truncated prefix pydantic used to print
    assert "input_value" not in text


@pytest.fixture
def production_secrets(monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", FAKE_OAUTH)
    monkeypatch.setenv("CODE0_ZER0_CLIENT_SECRET", FAKE_CLIENT_SECRET)
    monkeypatch.setenv("CODE0_DATABASE_URL", f"postgresql+psycopg://code0:{FAKE_DB_PASSWORD}@db/code0")
    monkeypatch.delenv("CODE0_SESSION_SECRET", raising=False)


def test_production_without_session_secret_explains_without_leaking_secrets(production_secrets):
    """Regression (QA B3): the ConfigError wrapped in pydantic's ValidationError printed the raw
    env input (secret fragments) — the message must explain the problem and nothing else."""
    with pytest.raises(ValueError) as err:
        make(env="production")
    text = str(err.value)
    assert "CODE0_SESSION_SECRET is required outside CODE0_ENV=local" in text
    _assert_no_secret_in(text)


def test_short_session_secret_error_does_not_echo_it(production_secrets):
    short = "short-but-secret-value"
    with pytest.raises(ValueError) as err:
        make(env="production", session_secret=short)
    text = str(err.value)
    assert "at least 32 characters" in text and short not in text
    _assert_no_secret_in(text)


def test_type_error_names_the_field_without_echoing_the_value(production_secrets, monkeypatch):
    monkeypatch.setenv("CODE0_PORT", f"not-a-port-{FAKE_OAUTH}")
    with pytest.raises(ValueError) as err:
        make(session_secret="s" * 40)
    text = str(err.value)
    assert "port" in text
    _assert_no_secret_in(text)


def test_session_secret_ephemeral_cannot_be_set_from_env(monkeypatch):
    monkeypatch.setenv("CODE0_SESSION_SECRET_EPHEMERAL", "1")
    assert make(session_secret="s" * 40).session_secret_ephemeral is False
    monkeypatch.delenv("CODE0_SESSION_SECRET", raising=False)
    assert make().session_secret_ephemeral is True  # only code0 decides: local + unset secret


# ---- process role: only the web service needs CODE0_SESSION_SECRET --------------------------------

@pytest.mark.parametrize("role", ["worker", "migrate"])
def test_worker_and_migrate_run_in_production_without_session_secret(monkeypatch, role):
    from code0.config import as_process_role, process_role

    monkeypatch.delenv("CODE0_SESSION_SECRET", raising=False)
    with as_process_role(role):
        s = make(env="production")
        assert s.session_secret is None and s.session_secret_ephemeral is False
    assert process_role() == "service"
    with pytest.raises(ValueError, match="SESSION_SECRET"):  # the service still refuses
        make(env="production")


def test_worker_role_still_validates_a_given_session_secret():
    from code0.config import as_process_role

    with as_process_role("worker"), pytest.raises(ValueError, match="32"):
        make(env="production", session_secret="short")


def test_process_role_is_code_only(monkeypatch):
    from code0.config import process_role, set_process_role

    monkeypatch.setenv("CODE0_PROCESS_ROLE", "worker")
    monkeypatch.setenv("CODE0_ROLE", "worker")
    monkeypatch.delenv("CODE0_SESSION_SECRET", raising=False)
    assert process_role() == "service"
    with pytest.raises(ValueError, match="SESSION_SECRET"):
        make(env="production")
    with pytest.raises(ValueError, match="unknown process role"):
        set_process_role("admin")  # type: ignore[arg-type]


def test_worker_entrypoint_starts_in_production_without_session_secret(tmp_path):
    """`python -m code0 worker run <id>` gets past config with no CODE0_SESSION_SECRET in
    production (it then exits 1 at the token mint: no such build), while the server refuses."""
    import os
    import subprocess
    import sys

    env = {k: v for k, v in os.environ.items() if k != "CODE0_SESSION_SECRET"}
    # An unused high port: should a regression let the server start, it can never bind the
    # developer's live code0 on 8001 (audit R4).
    env.update({"CODE0_ENV": "production", "CODE0_ENV_FILE": "", "CODE0_BUILD_TOKEN": "",
                "CODE0_BUILD_TOKEN_SOURCE": "", "CODE0_DATA_DIR": str(tmp_path),
                "CODE0_PORT": str(unused_high_port())})
    assert env["CODE0_PORT"] != "8001"
    worker = subprocess.run([sys.executable, "-m", "code0", "worker", "run", "b_doesnotexist"],
                            env=env, capture_output=True, text=True, timeout=60)
    assert "SESSION_SECRET" not in worker.stderr, worker.stderr
    assert "refusing to start" not in worker.stderr, worker.stderr
    server = subprocess.run([sys.executable, "-m", "code0"], env=env, capture_output=True,
                            text=True, timeout=60)
    assert server.returncode == 2 and "CODE0_SESSION_SECRET" in server.stderr


def unused_high_port() -> int:
    """A free ephemeral port (never 8001) for subprocesses that might start the service."""
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_alembic_env_runs_in_production_without_session_secret():
    """The migrate job's `alembic …` (env.py → settings as role "migrate") needs no session secret.
    `alembic current` is read-only against the test database."""
    import os
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parents[3]
    env = {k: v for k, v in os.environ.items() if k != "CODE0_SESSION_SECRET"}
    env.update({"CODE0_ENV": "production", "CODE0_ENV_FILE": ""})
    res = subprocess.run([sys.executable, "-m", "alembic", "current"], cwd=root, env=env,
                         capture_output=True, text=True, timeout=60)
    assert res.returncode == 0, res.stderr
    assert "SESSION_SECRET" not in res.stderr
