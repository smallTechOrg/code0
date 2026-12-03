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
    assert s.claude_bin == "claude" and s.intake_model == "sonnet" and s.build_model == ""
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
