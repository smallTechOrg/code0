"""Phase 5 settings (slice 5A, spec/architecture.md → Configuration): the demos origin and its refusals,
the ``demos`` process role, internal-caller and limit settings, and the job timeout derived from the
active-time cap (H3) — which the Cloud Run runner passes to ``jobs.run``."""

from __future__ import annotations

import os
import subprocess
import sys
from types import SimpleNamespace

import pytest

from code0.config import ConfigError, Settings, as_process_role, process_role

DEMOS = "https://code0-demos-123.us-central1.run.app"
PUBLIC = "https://code0-123.us-central1.run.app"
SECRET = "s" * 40


def make(**env):
    return Settings(_env_file=None, **env)


def prod(**env):
    return make(**{"env": "production", "session_secret": SECRET, "public_url": PUBLIC, **env})


@pytest.fixture(autouse=True)
def _clean_phase5_env(monkeypatch):
    for name in list(os.environ):
        if name.startswith(("CODE0_DEMO", "CODE0_JOB_TIMEOUT", "CODE0_GOOGLE", "CODE0_SSE",
                            "CODE0_DB_POOL", "CODE0_DB_MAX", "CODE0_INTAKE_IDLE",
                            "CODE0_SCHEDULER")):
            monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("CODE0_BUILD_MAX_HOURS", raising=False)
    monkeypatch.delenv("CODE0_SESSION_SECRET", raising=False)


# ---- defaults ------------------------------------------------------------------------------------


def test_phase5_defaults_match_the_configuration_table():
    s = make()
    assert s.demos_url is None and s.demos_port == 8002
    assert s.effective_demos_url == "http://127.0.0.1:8002"
    assert (s.demos_sa_email, s.scheduler_sa_email) == (None, None)
    assert s.google_certs_url == "https://www.googleapis.com/oauth2/v3/certs"
    assert s.google_issuer_list == ("https://accounts.google.com", "accounts.google.com")
    assert (s.demo_first_hits_per_min, s.demo_max_queued, s.demo_lookups_per_min) == (6, 12, 30)
    assert s.intake_idle_days == 7
    assert (s.db_pool_size, s.db_max_overflow, s.db_pool_timeout_s) == (10, 10, 10)
    assert (s.sse_per_user, s.sse_max) == (4, 150)
    assert s.job_timeout_s is None


def test_env_vars_are_read(monkeypatch):
    monkeypatch.setenv("CODE0_DEMOS_URL", DEMOS + "/")
    monkeypatch.setenv("CODE0_DEMOS_SA_EMAIL", "code0-demos@p.iam.gserviceaccount.com")
    monkeypatch.setenv("CODE0_SCHEDULER_SA_EMAIL", "code0-scheduler@p.iam.gserviceaccount.com")
    monkeypatch.setenv("CODE0_GOOGLE_ISSUERS", " https://issuer.test , ,other ")
    monkeypatch.setenv("CODE0_DEMO_FIRST_HITS_PER_MIN", "2")
    monkeypatch.setenv("CODE0_SSE_MAX", "7")
    monkeypatch.setenv("CODE0_DEMO_LOOKUPS_PER_MIN", "5")
    s = make()
    assert s.effective_demos_url == DEMOS           # trailing slash dropped
    assert s.demos_sa_email.startswith("code0-demos@") and s.scheduler_sa_email.startswith("code0-sch")
    assert s.google_issuer_list == ("https://issuer.test", "other")
    assert (s.demo_first_hits_per_min, s.sse_max, s.demo_lookups_per_min) == (2, 7, 5)


@pytest.mark.parametrize("name", ["CODE0_DEMOS_URL", "CODE0_DEMOS_SA_EMAIL", "CODE0_SCHEDULER_SA_EMAIL",
                                  "CODE0_JOB_TIMEOUT_S"])
def test_empty_values_mean_unset(monkeypatch, name):
    monkeypatch.setenv(name, "  ")
    s = make()
    assert getattr(s, name.removeprefix("CODE0_").lower()) is None


def test_demos_port_follows_the_setting_and_zero_means_no_local_server():
    assert make(demos_port=9100).effective_demos_url == "http://127.0.0.1:9100"
    assert make(demos_port=0).demos_port == 0
    with pytest.raises(ValueError):
        make(demos_port=-1)
    with pytest.raises(ValueError):
        make(demos_port=70000)


@pytest.mark.parametrize("field, bad", [("demo_first_hits_per_min", 0), ("demo_max_queued", -1),
                                        ("demo_lookups_per_min", 0),
                                        ("db_pool_size", 0), ("db_max_overflow", -1),
                                        ("db_pool_timeout_s", 0), ("sse_per_user", 0), ("sse_max", 0),
                                        ("intake_idle_days", 0)])
def test_limits_are_validated(field, bad):
    with pytest.raises(ValueError):
        make(**{field: bad})


# ---- job timeout (H3) ----------------------------------------------------------------------------


def test_job_timeout_defaults_to_the_active_cap_plus_30_min():
    s = make()
    assert s.effective_job_timeout_s == 23400 == 6 * 3600 + 1800
    assert make(build_max_hours=2).effective_job_timeout_s == 2 * 3600 + 1800
    assert make(build_max_hours=0.5).effective_job_timeout_s == 3600


def test_job_timeout_override_wins_and_is_bounded():
    assert make(job_timeout_s=7200, build_max_hours=6).effective_job_timeout_s == 7200
    with pytest.raises(ValueError):
        make(job_timeout_s=599)
    with pytest.raises(ValueError):
        make(job_timeout_s=7 * 86400 + 1)
    # a huge active-time cap can't derive a timeout Cloud Run would refuse (max 7 days)
    assert make(build_max_hours=500).effective_job_timeout_s == 7 * 86400
    assert make(build_max_hours=0.01).effective_job_timeout_s >= 600


def test_cloudrun_runner_passes_the_effective_timeout_to_run_job():
    from code0.builds.runner_cloudrun import CloudRunJobRunner

    calls = []

    class Jobs:
        def run_job(self, request=None, *, retry=None, timeout=None):
            calls.append(request)
            return SimpleNamespace(metadata=SimpleNamespace(
                name="projects/p/locations/us-central1/jobs/code0-worker/executions/code0-worker-x1"))

    settings = make(runner="cloudrun", gcp_project="p")
    runner = CloudRunJobRunner(settings, jobs_client=Jobs(), executions_client=object())
    runner.start("b_abcdefghij", {})
    assert calls[0].overrides.timeout.total_seconds() == 23400
    settings = make(runner="cloudrun", gcp_project="p", build_max_hours=1)
    CloudRunJobRunner(settings, jobs_client=Jobs(), executions_client=object()).start("b_abcdefghij", {})
    assert calls[1].overrides.timeout.total_seconds() == 5400


# ---- the demos origin ----------------------------------------------------------------------------


def test_production_service_without_demos_url_refuses():
    with pytest.raises((ConfigError, ValueError)) as err:
        prod()
    assert "CODE0_DEMOS_URL is required with CODE0_ENV=production" in str(err.value)
    assert SECRET not in str(err.value)
    s = prod(demos_url=DEMOS)
    assert s.effective_demos_url == DEMOS


@pytest.mark.parametrize("role", ["worker", "migrate"])
def test_worker_and_migrate_need_no_demos_url(role):
    with as_process_role(role):
        assert make(env="production").demos_url is None
    assert process_role() == "service"


@pytest.mark.parametrize("demos, public", [
    (PUBLIC, PUBLIC),
    (PUBLIC + "/", PUBLIC),
    (PUBLIC + "/apps", PUBLIC + "/"),
    ("HTTPS://Code0-123.us-central1.run.app", PUBLIC),
    ("https://code0-123.us-central1.run.app:443", PUBLIC),
    ("http://localhost:8001", "http://localhost:8001/"),
    ("http://localhost", "http://localhost:80"),
])
def test_demos_url_sharing_the_public_origin_refuses(demos, public):
    with pytest.raises((ConfigError, ValueError), match="must not share an origin with CODE0_PUBLIC_URL"):
        make(demos_url=demos, public_url=public)
    with pytest.raises((ConfigError, ValueError), match="must not share an origin"):
        prod(demos_url=demos, public_url=public)


@pytest.mark.parametrize("demos, public", [
    (DEMOS, PUBLIC),
    ("http://127.0.0.1:8002", "http://localhost:8001"),
    ("http://localhost:8002", "http://localhost:8001"),
    ("https://code0-123.us-central1.run.app", "http://code0-123.us-central1.run.app"),
])
def test_a_different_origin_is_accepted(demos, public):
    assert make(demos_url=demos, public_url=public).effective_demos_url == demos


@pytest.mark.parametrize("bad", ["code0-demos.run.app", "ftp://demos.example", "https://", "/apps"])
def test_demos_url_must_be_an_http_origin(bad):
    with pytest.raises((ConfigError, ValueError), match="CODE0_DEMOS_URL must be"):
        make(demos_url=bad)


# ---- process role "demos" ------------------------------------------------------------------------


def test_demos_role_needs_no_session_secret():
    with as_process_role("demos"):
        s = make(env="production", demos_url=DEMOS)
        assert s.session_secret is None and s.session_secret_ephemeral is False
    assert process_role() == "service"


def test_demos_role_refuses_local():
    with as_process_role("demos"):
        with pytest.raises((ConfigError, ValueError), match="CODE0_ENV=local"):
            make()
        with pytest.raises((ConfigError, ValueError), match="CODE0_ENV=local"):
            make(env="local", demos_url=DEMOS)


def test_demos_role_still_refuses_a_shared_origin():
    with as_process_role("demos"), pytest.raises((ConfigError, ValueError), match="share an origin"):
        make(env="production", demos_url=PUBLIC, public_url=PUBLIC)


def test_demos_role_is_a_known_role():
    from code0.config import set_process_role

    with as_process_role("demos"):
        assert process_role() == "demos"
    with pytest.raises(ValueError, match="unknown process role"):
        set_process_role("scheduler")  # type: ignore[arg-type]


# ---- entrypoint --------------------------------------------------------------------------------


def _unused_port() -> int:
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_server_refuses_to_start_in_production_without_demos_url(tmp_path):
    env = {k: v for k, v in os.environ.items() if not k.startswith("CODE0_DEMOS")}
    env.update({"CODE0_ENV": "production", "CODE0_ENV_FILE": "", "CODE0_SESSION_SECRET": SECRET,
                "CODE0_DATA_DIR": str(tmp_path), "CODE0_PORT": str(_unused_port())})
    r = subprocess.run([sys.executable, "-m", "code0"], env=env, capture_output=True, text=True,
                       timeout=60)
    assert r.returncode == 2
    lines = [ln for ln in r.stderr.splitlines() if ln.strip()]
    assert len(lines) == 1 and "CODE0_DEMOS_URL" in lines[0], r.stderr
    assert SECRET not in r.stderr and "Traceback" not in r.stderr


# ---- 5A wiring: stubs with the fixed signatures + main.py registration -----------------------------


def test_main_registers_the_phase5_routers_before_the_pages():
    from code0.main import SLICE_MODULES

    for name in ("code0.demos.internal_routes", "code0.builds.tick"):
        assert name in SLICE_MODULES
        assert SLICE_MODULES.index(name) < SLICE_MODULES.index("code0.web.routes")


def test_middleware_order_log_canonical_guard_nudge_bodycap():
    """Request log (outermost) → canonical host (R1-D) → origin guard → nudge → body cap → app."""
    from code0.builds.tick import NudgeMiddleware
    from code0.canonical_host import CanonicalHostMiddleware
    from code0.logging import RequestLoggingMiddleware
    from code0.main import BodySizeLimitMiddleware, create_app
    from code0.origin_guard import OriginGuardMiddleware

    app = create_app()
    order = [m.cls for m in app.user_middleware]   # outermost first
    assert order == [RequestLoggingMiddleware, CanonicalHostMiddleware, OriginGuardMiddleware,
                     NudgeMiddleware, BodySizeLimitMiddleware]


async def test_origin_guard_refuses_cross_site_and_the_nudge_stub_passes_through():
    """5B made the origin guard real (tests/unit/core/test_origin_guard.py has the full table)."""
    import httpx

    from code0.main import create_app

    app = create_app()
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        r = await c.get("/api/me", headers={"Sec-Fetch-Site": "cross-site", "Origin": "null"})
        assert r.status_code == 403 and r.json()["error"]["code"] == "forbidden"
        assert (await c.get("/api/me")).status_code == 401      # a server call: not refused
        assert (await c.post("/internal/tick")).status_code == 401   # 5E: the route exists, no token


def test_internal_caller_stub_always_refuses_without_saying_why():
    from code0.auth.google_idtoken import InternalCaller, verify_internal_caller
    from code0.errors import AppError

    for auth in (None, "", "Bearer x", "Bearer " + "a" * 40):
        for role in ("demos", "scheduler"):
            with pytest.raises(AppError) as err:
                verify_internal_caller(auth, role, make())
            assert (err.value.status, err.value.code, err.value.message) == (
                401, "unauthenticated", "Not allowed.")
    assert InternalCaller(role="demos", email="a@b").role == "demos"


def test_tick_stub_returns_zeros_and_nudge_is_a_no_op():
    from dataclasses import fields

    from code0.builds.tick import NUDGE_MIN_INTERVAL_S, TickResult, nudge, run_tick

    r = run_tick(budget_s=5, wait_intake=False)
    assert [f.name for f in fields(TickResult)] == ["dispatched", "expired_cards", "intake_started",
                                                    "sent", "cancelled_idle", "pruned", "ms"]
    assert (r.dispatched, r.expired_cards, r.intake_started, r.sent, r.cancelled_idle,
            r.pruned) == (0, 0, 0, 0, 0, 0) and r.ms >= 0
    assert nudge() is None and NUDGE_MIN_INTERVAL_S == 5


def test_demo_source_stub_shapes():
    from code0.demos.source import (DemoTarget, GrantedBundleStorage, HttpDemoSource,
                                    LocalProcessTokenProvider)
    from code0.storage.base import StorageError

    t = DemoTarget(build_id="b_abcdefghij", ref=None, kind="main", bundle=None)
    src = HttpDemoSource("http://127.0.0.1:8001/", LocalProcessTokenProvider())
    assert src.internal_url == "http://127.0.0.1:8001"
    store = GrantedBundleStorage(t)
    with pytest.raises(StorageError):
        store.put_bytes("builds/b_abcdefghij/x", b"")
    with pytest.raises(StorageError):
        store.exists("builds/b_abcdefghij/repo.bundle")


def test_demo_source_imports_without_the_database():
    """``demos/source.py`` is imported by the DB-free demos app."""
    env = {k: v for k, v in os.environ.items()
           if k not in ("CODE0_DATABASE_URL", "CODE0_TEST_DATABASE_URL")}
    r = subprocess.run([sys.executable, "-c",
                        "import sys\n"
                        "sys.modules['code0.db.engine'] = None\n"
                        "import code0.demos.source\n"
                        "bad = sorted(m for m in sys.modules if m.split('.')[0] in "
                        "('psycopg', 'psycopg2', 'asyncpg', 'sqlalchemy'))\n"
                        "print(bad); sys.exit(1 if bad else 0)"],
                       capture_output=True, text=True, env=env, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
