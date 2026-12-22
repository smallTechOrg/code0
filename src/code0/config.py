"""Typed settings (env prefix ``CODE0_``, optional ``.env``) — spec/architecture.md → Configuration.

``get_settings()`` is a cached singleton; ``reset_settings()`` is the test seam. The ``.env`` file
is read only if present (config works without it). ``CODE0_ENV_FILE`` (internal, used by tests)
overrides the env-file path; an empty value disables it.

Validation errors never echo input values (``hide_input_in_errors``): the env carries secrets, and
a refused start prints the error. Messages name the variable and the rule instead.
"""

from __future__ import annotations

import os
import secrets
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

from pydantic import Field, PrivateAttr, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from code0.tenancy import valid_slug


class ConfigError(ValueError):
    """Raised when the configuration is invalid; the app refuses to start."""


ProcessRole = Literal["service", "worker", "migrate", "demos"]
_PROCESS_ROLES = ("service", "worker", "migrate", "demos")
# Which code0 process this is. Set in code (never from the environment), so a deployment can't talk
# the web service out of requiring CODE0_SESSION_SECRET. Only the service signs session cookies /
# OIDC state; the build worker (`python -m code0 worker …`), the migrate job (`alembic upgrade`) and
# the cloud demos service (`python -m code0 demos`, Phase 5) never need the secret, so in production it
# is withheld from them (deploy/deploy.sh). The `demos` role is cloud-only: locally the demos app runs
# inside the service process (it needs the in-memory local token), so it refuses CODE0_ENV=local.
_process_role: ProcessRole = "service"


def process_role() -> ProcessRole:
    return _process_role


def set_process_role(role: ProcessRole) -> None:
    """Declare this process's role (worker / migrate entrypoints) and drop cached settings."""
    global _process_role
    if role not in _PROCESS_ROLES:
        raise ValueError(f"unknown process role: {role!r}")
    _process_role = role
    get_settings.cache_clear()


@contextmanager
def as_process_role(role: ProcessRole) -> Iterator[None]:
    """Temporarily run as ``role`` (in-process alembic runs under tests restore the caller's role)."""
    previous = _process_role
    set_process_role(role)
    try:
        yield
    finally:
        set_process_role(previous)


# Phase 3: the per-build "If I'm away, decide for me after" choices (minutes, spec/api.md).
ANSWER_TIMEOUT_CHOICES: tuple[int, ...] = (5, 15, 30, 60, 120, 240, 480)
MAX_ANSWER_TIMEOUT_MIN = max(ANSWER_TIMEOUT_CHOICES)
NotifierName = Literal["none", "log", "zer0"]
# Phase 4: where tenant Claude logins live (spec/architecture.md → "Tenant Claude logins").
CredentialsStoreName = Literal["env", "db", "secretmanager"]


# Phase 5 (H3): one execution spends only active time (pauses checkpoint and exit) — the active-time cap
# plus a 30-min margin for the final checkpoint, demo verify and repairs. Cloud Run's task timeout range.
JOB_TIMEOUT_MARGIN_S = 1800
JOB_TIMEOUT_MIN_S = 600
JOB_TIMEOUT_MAX_S = 7 * 86400
DEFAULT_GOOGLE_CERTS_URL = "https://www.googleapis.com/oauth2/v3/certs"
DEFAULT_GOOGLE_ISSUERS = "https://accounts.google.com,accounts.google.com"
_DEFAULT_PORTS = {"http": 80, "https": 443}


def url_origin(url: str) -> str | None:
    """``scheme://host[:port]`` of an http(s) URL, normalised (lower case, default port dropped);
    None when ``url`` is not an absolute http(s) URL with a host."""
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in _DEFAULT_PORTS or not parts.hostname:
        return None
    host = parts.hostname.lower()
    if ":" in host:  # IPv6 literal
        host = f"[{host}]"
    if port is None or port == _DEFAULT_PORTS[scheme]:
        return f"{scheme}://{host}"
    return f"{scheme}://{host}:{port}"


def _default_worker_cmd() -> str:
    return f"{sys.executable} -m code0.worker"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="CODE0_", env_file=".env", env_file_encoding="utf-8", extra="ignore",
        hide_input_in_errors=True,
    )

    env: Literal["local", "production"] = "local"
    host: str = "127.0.0.1"
    port: int = 8001
    public_url: str = "http://localhost:8001"
    internal_url: str | None = None  # default http://127.0.0.1:<port>

    database_url: str = "postgresql+psycopg://sai@/code0?host=/tmp"
    test_database_url: str = "postgresql+psycopg://sai@/code0_test?host=/tmp"

    session_secret: SecretStr | None = None

    zer0_issuer: str | None = None
    zer0_client_id: str = "code0"
    zer0_client_secret: SecretStr | None = None
    zer0_tenant: str = "smalltech"
    dev_login: bool = False

    claude_bin: str = "claude"
    claude_code_oauth_token: SecretStr | None = Field(
        default=None, validation_alias="CLAUDE_CODE_OAUTH_TOKEN"
    )
    # Usage policy (owner, 2026-12-06): every Claude call runs on Sonnet 5.5 at low effort to stretch the
    # subscription's limits. The harness sub-agents use `model: inherit`, so the session model covers them.
    intake_model: str = "claude-sonnet-5-5"
    intake_effort: Literal["", "low", "medium", "high", "xhigh", "max"] = "low"
    ask_model: str = "claude-sonnet-5-5"          # Round 2 R4: an ``ask_code`` session (spec/agent.md §4.12)
    ask_effort: Literal["", "low", "medium", "high", "xhigh", "max"] = "low"
    build_model: str = "claude-sonnet-5-5"
    build_effort: Literal["", "low", "medium", "high", "xhigh", "max"] = "low"
    harness_mode: Literal["slash", "skillfile"] = "slash"
    harness_dir: Path | None = None

    intake_min_rounds: int = Field(default=3, ge=1)
    intake_max_rounds: int = Field(default=6, ge=1)
    answer_timeout_min: float = Field(default=30.0, gt=0)
    build_max_hours: float = Field(default=6.0, gt=0)
    tz: str | None = None

    data_dir: Path = Path("./data")
    # Phase 4 adds "service": the worker's ServiceBucket (service-issued grants; the runner sets it)
    storage: Literal["local", "gcs", "service"] = "local"
    gcs_bucket: str | None = None
    runner: Literal["local", "cloudrun"] = "local"
    worker_cmd: str = Field(default_factory=_default_worker_cmd)
    # CODE0_RUNNER=cloudrun → CloudRunJobRunner (builds/runner_cloudrun.py)
    gcp_project: str | None = None
    gcp_region: str = "us-central1"
    job_name: str = "code0-worker"
    # unset → effective_job_timeout_s = build_max_hours × 3600 + 1800 (Phase 5, H3)
    job_timeout_s: int | None = Field(default=None, ge=JOB_TIMEOUT_MIN_S, le=JOB_TIMEOUT_MAX_S)
    uv_bin: str = "uv"
    demo_max_running: int = Field(default=3, ge=1)
    demo_idle_min: float = Field(default=15.0, gt=0)
    log_level: str = "INFO"

    real_claude: bool = False
    real_e2e: bool = False

    # Phase 3 (spec/architecture.md → Configuration, "Notifications")
    notifier: NotifierName = "none"
    zer0_notify_url: str | None = None  # default {CODE0_ZER0_ISSUER}/api/agents/notify
    max_retries: int = Field(default=3, ge=0)

    # Phase 4 (spec/architecture.md → Configuration; "Worker isolation", "Tenant Claude logins",
    # "GitHub export", "Zer0 MCP surface"). CODE0_BUILD_CLAIM is runtime-only (popped from the
    # worker's env at start), deliberately not a setting.
    signed_url_ttl_s: int = Field(default=900, ge=60, le=7 * 86400)
    service_account_email: str | None = None  # unset → from the metadata server on Cloud Run
    credentials_store: CredentialsStoreName = "env"
    credentials_key: SecretStr | None = None  # Fernet key; local default {data_dir}/credentials.key
    github_token: SecretStr | None = None     # unset → GitHub export disabled
    github_org: str = "smallTechOrg"
    github_api_url: str = "https://api.github.com"
    github_private: bool = True
    # Round 2 R3 (spec/architecture.md → "GitHub via Zer0"): where GitHub tokens come from, and the
    # largest repository a repo change accepts (MB)
    github_source: Literal["zer0", "pat"] = "zer0"
    repo_max_mb: int = Field(default=500, ge=1, le=5000)
    mcp_token: SecretStr | None = None        # unset → /mcp answers 404
    version: str = "dev"                      # CODE0_VERSION: set by a deploy; shown on /health (blank → "dev")

    # Phase 5 (spec/architecture.md → Configuration, "Hardening (Phase 5)")
    demos_url: str | None = None              # unset → local in-process demos on demos_port
    demos_port: int = Field(default=8002, ge=0, le=65535)  # 0 = no local demos server
    demos_sa_email: str | None = None         # Google-token caller allowed on /internal/demos/*
    scheduler_sa_email: str | None = None     # Google-token caller allowed on /internal/tick
    google_certs_url: str = DEFAULT_GOOGLE_CERTS_URL
    google_issuers: str = DEFAULT_GOOGLE_ISSUERS   # comma-separated
    demo_first_hits_per_min: int = Field(default=6, ge=1)
    demo_max_queued: int = Field(default=12, ge=0)
    demo_lookups_per_min: int = Field(default=30, ge=1)
    intake_idle_days: float = Field(default=7.0, gt=0)
    db_pool_size: int = Field(default=10, ge=1)
    db_max_overflow: int = Field(default=10, ge=0)
    db_pool_timeout_s: float = Field(default=10.0, gt=0)
    sse_per_user: int = Field(default=4, ge=1)
    sse_max: int = Field(default=150, ge=1)

    @field_validator("harness_dir", "tz", "zer0_issuer", "gcs_bucket", "internal_url",
                     "gcp_project", "zer0_notify_url", "service_account_email", "demos_url",
                     "demos_sa_email", "scheduler_sa_email", "job_timeout_s", mode="before")
    @classmethod
    def _empty_is_none(cls, v):
        return None if isinstance(v, str) and v.strip() == "" else v

    @field_validator("worker_cmd", mode="before")
    @classmethod
    def _empty_worker_cmd(cls, v):
        return _default_worker_cmd() if isinstance(v, str) and v.strip() == "" else v

    @field_validator("github_org", "github_api_url", "google_certs_url", "google_issuers",
                     "version", mode="before")
    @classmethod
    def _empty_is_default(cls, v, info):
        if isinstance(v, str) and v.strip() == "":
            return cls.model_fields[info.field_name].default
        return v

    @field_validator("session_secret", "zer0_client_secret", "claude_code_oauth_token",
                     "credentials_key", "github_token", "mcp_token", mode="before")
    @classmethod
    def _empty_secret_is_none(cls, v):
        return None if isinstance(v, str) and v.strip() == "" else v

    @model_validator(mode="after")
    def _check(self) -> "Settings":
        if not valid_slug(self.zer0_tenant):
            raise ConfigError("CODE0_ZER0_TENANT must be a Zer0 tenant id: 2–31 lowercase letters, "
                              "digits or dashes, starting with a letter or digit")
        if _process_role == "demos" and self.env == "local":
            raise ConfigError("the demos service (python -m code0 demos) refuses CODE0_ENV=local: "
                              "locally python -m code0 serves the demos app itself")
        self._check_demos_url()
        if self.github_source == "pat" and self.env != "local":
            raise ConfigError("CODE0_GITHUB_SOURCE=pat is only allowed with CODE0_ENV=local")
        if self.dev_login and self.env != "local":
            raise ConfigError("CODE0_DEV_LOGIN=1 is only allowed with CODE0_ENV=local")
        if self.runner == "cloudrun" and not (self.gcp_project and self.gcp_region and self.job_name):
            raise ConfigError("CODE0_RUNNER=cloudrun needs CODE0_GCP_PROJECT, CODE0_GCP_REGION and "
                              "CODE0_JOB_NAME")
        if self.intake_min_rounds > self.intake_max_rounds:
            raise ConfigError("CODE0_INTAKE_MIN_ROUNDS must be <= CODE0_INTAKE_MAX_ROUNDS")
        if self.notifier == "zer0" and _process_role == "service":
            # Only the web service sends notifications; the worker / migrate job never need them.
            if self.zer0_client_secret is None or not self.effective_zer0_notify_url:
                raise ConfigError("CODE0_NOTIFIER=zer0 needs CODE0_ZER0_CLIENT_SECRET and a notify URL "
                                  "(CODE0_ZER0_NOTIFY_URL, or CODE0_ZER0_ISSUER to derive it)")
        if (self.credentials_store == "db" and self.credentials_key is None and self.env != "local"
                and _process_role == "service"):
            # Locally a missing key is generated into {data_dir}/credentials.key (tenants/store.py).
            raise ConfigError("CODE0_CREDENTIALS_STORE=db needs CODE0_CREDENTIALS_KEY outside "
                              "CODE0_ENV=local")
        if self.session_secret is not None and len(self.session_secret.get_secret_value()) < 32:
            raise ConfigError("CODE0_SESSION_SECRET must be at least 32 characters")
        if self.session_secret is None:
            if self.env != "local":
                if _process_role != "service":
                    return self  # worker / migrate / demos: no cookies to sign → no secret
                raise ConfigError("CODE0_SESSION_SECRET is required outside CODE0_ENV=local")
            # Assumed: locally an unset secret gets a random per-process value (login cookies
            # simply don't survive a restart). Production must set it.
            object.__setattr__(self, "session_secret", SecretStr(secrets.token_urlsafe(48)))
            self._session_secret_ephemeral = True
        if self.env != "local" and _process_role == "service" and self.demos_url is None:
            # Checked last so the older, more basic refusals keep their messages. The production
            # service never serves a demo itself (B1/B2): every demo link points at the demos origin.
            raise ConfigError("CODE0_DEMOS_URL is required with CODE0_ENV=production (the demos "
                              "origin, e.g. https://code0-demos-<project number>.<region>.run.app)")
        return self

    def _check_demos_url(self) -> None:
        if self.demos_url is None:
            return
        demos = url_origin(self.demos_url)
        if demos is None:
            raise ConfigError("CODE0_DEMOS_URL must be an absolute http(s) URL (the demos origin)")
        if demos == url_origin(self.public_url):
            raise ConfigError("CODE0_DEMOS_URL must not share an origin with CODE0_PUBLIC_URL "
                              "(a demo page must never run on code0's origin)")

    # Set only by the validator above — a private attribute, so no env var can claim it.
    _session_secret_ephemeral: bool = PrivateAttr(default=False)

    # ---- derived -------------------------------------------------------------------
    @property
    def session_secret_ephemeral(self) -> bool:
        return self._session_secret_ephemeral

    @property
    def owner_tenant(self) -> str:
        """The owner tenant (``CODE0_ZER0_TENANT``): its Claude login is the owner login."""
        return self.zer0_tenant

    @property
    def is_local(self) -> bool:
        return self.env == "local"

    @property
    def in_process_loops(self) -> bool:
        """R1-S: autonomous in-process loops (dispatcher, intake, outbox) run only locally; in
        production all claiming work is request-driven, so only a serving revision does it. Derived
        from ``CODE0_ENV`` — no setting can turn it on."""
        return self.env == "local"

    @property
    def dev_login_enabled(self) -> bool:
        return self.dev_login and self.is_local

    @property
    def effective_internal_url(self) -> str:
        return self.internal_url or f"http://127.0.0.1:{self.port}"

    @property
    def effective_demos_url(self) -> str:
        """Base URL of the demos origin (no trailing slash): ``CODE0_DEMOS_URL``, else the local
        in-process demos server ``http://127.0.0.1:<CODE0_DEMOS_PORT>``."""
        if self.demos_url:
            return self.demos_url.strip().rstrip("/")
        return f"http://127.0.0.1:{self.demos_port}"

    @property
    def effective_job_timeout_s(self) -> int:
        """Per-execution Cloud Run task timeout: ``CODE0_JOB_TIMEOUT_S``, else
        ``build_max_hours × 3600 + 1800`` (23 400 s by default), within Cloud Run's 600 s – 7 d."""
        if self.job_timeout_s is not None:
            return int(self.job_timeout_s)
        derived = int(self.build_max_hours * 3600) + JOB_TIMEOUT_MARGIN_S
        return max(JOB_TIMEOUT_MIN_S, min(JOB_TIMEOUT_MAX_S, derived))

    @property
    def google_issuer_list(self) -> tuple[str, ...]:
        """``CODE0_GOOGLE_ISSUERS`` split on commas (blanks dropped)."""
        return tuple(p.strip() for p in self.google_issuers.split(",") if p.strip())

    @property
    def data_path(self) -> Path:
        return self.data_dir.expanduser().resolve()

    @property
    def effective_zer0_notify_url(self) -> str | None:
        """``CODE0_ZER0_NOTIFY_URL``, else ``{CODE0_ZER0_ISSUER}/api/agents/notify``, else None."""
        if self.zer0_notify_url:
            return self.zer0_notify_url
        if self.zer0_issuer:
            return self.zer0_issuer.rstrip("/") + "/api/agents/notify"
        return None

    @property
    def mcp_enabled(self) -> bool:
        """The Zer0 MCP surface is mounted only with ``CODE0_MCP_TOKEN`` set."""
        return self.mcp_token is not None

    @property
    def max_answer_timeout_min(self) -> float:
        """The longest needs-you wait any build can have: ``max(480, CODE0_ANSWER_TIMEOUT_MIN)``."""
        return max(float(MAX_ANSWER_TIMEOUT_MIN), self.answer_timeout_min)


def effective_answer_timeout_min(build_timeout_min: float | None,
                                 settings: Settings | None = None) -> float:
    """A build's needs-you timeout: its own ``answer_timeout_min``, else ``CODE0_ANSWER_TIMEOUT_MIN``."""
    if build_timeout_min is not None:
        return float(build_timeout_min)
    return (settings or get_settings()).answer_timeout_min


def _env_file() -> str | None:
    value = os.environ.get("CODE0_ENV_FILE")
    if value is None:
        return ".env"
    return value or None


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings(_env_file=_env_file())  # type: ignore[call-arg]


def reset_settings() -> None:
    get_settings.cache_clear()
