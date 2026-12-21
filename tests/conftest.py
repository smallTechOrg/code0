"""Shared test fixtures (spec/architecture.md → Conventions → Tests).

- Real Postgres only: ``CODE0_TEST_DATABASE_URL`` (default ``code0_test``) must name a database
  ending in ``_test``. At session start the ``public`` schema is dropped and recreated and
  ``alembic upgrade head`` runs; every test starts from ``TRUNCATE … RESTART IDENTITY CASCADE``.
- ``.env`` is NOT read in tests (``CODE0_ENV_FILE`` is emptied); each test gets fresh settings,
  engine and storage, a temp ``CODE0_DATA_DIR`` and the fake CLI as ``CODE0_CLAUDE_BIN``.
- Real-CLI tests: mark ``@pytest.mark.real_claude`` (needs ``CODE0_REAL_CLAUDE=1``) or
  ``@pytest.mark.real_e2e`` (needs ``CODE0_REAL_E2E=1``); otherwise they are skipped.
"""

from __future__ import annotations

import json
import os
import shlex
import sys
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

import pytest

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures"
OTHER_TENANT = "acme"   # Round 2 R2: the second tenant of the two-tenant tests
FAKE_CLAUDE = FIXTURES / "fake_claude.py"
FAKE_CLAUDE_BIN = f"{shlex.quote(sys.executable)} {shlex.quote(str(FAKE_CLAUDE))}"

TEST_DB_URL = os.environ.get("CODE0_TEST_DATABASE_URL",
                             "postgresql+psycopg://sai@/code0_test?host=/tmp")
_REAL_CLAUDE_BIN = os.environ.get("CODE0_CLAUDE_BIN", "claude")
_REAL_CLAUDE_CONFIG_DIR = os.environ.get("CLAUDE_CONFIG_DIR")
# Remembered for subprocess servers that run the real CLI (tests/e2e/e2e_support.py).
os.environ.setdefault("CODE0_TEST_REAL_CLAUDE_CONFIG_DIR", _REAL_CLAUDE_CONFIG_DIR or "")


def _db_name(url: str) -> str:
    return urlsplit(url).path.lstrip("/").split("?")[0]


if not _db_name(TEST_DB_URL).endswith("_test"):
    raise pytest.UsageError(
        f"CODE0_TEST_DATABASE_URL must point at a database ending in _test (got {_db_name(TEST_DB_URL)!r})"
    )

# Base test environment — applied before code0 is imported anywhere.
os.environ["CODE0_ENV_FILE"] = ""
os.environ["CODE0_ENV"] = "local"
os.environ["CODE0_DATABASE_URL"] = TEST_DB_URL
os.environ["CODE0_TEST_DATABASE_URL"] = TEST_DB_URL
os.environ.setdefault("CODE0_SESSION_SECRET", "test-secret-" + "x" * 40)
os.environ["CODE0_CLAUDE_BIN"] = FAKE_CLAUDE_BIN
for _k in ("CODE0_DEV_LOGIN", "CODE0_ZER0_ISSUER", "CODE0_HARNESS_DIR", "CODE0_HARNESS_MODE",
           "CODE0_STORAGE", "CODE0_DATA_DIR",
           "CODE0_DEMOS_URL", "CODE0_DEMOS_PORT"):   # Phase 5: demo URLs default to 127.0.0.1:8002
    os.environ.pop(_k, None)


# Round 2 R3 (R3-C): the fixture tenant repo carries its own pytest tests; code0's pytest never collects them.
collect_ignore_glob = ["fixtures/repo_pyapp/*"]


def pytest_collection_modifyitems(config, items):
    real = os.environ.get("CODE0_REAL_CLAUDE") == "1"
    e2e = os.environ.get("CODE0_REAL_E2E") == "1"
    for item in items:
        if "real_claude" in item.keywords and not real:
            item.add_marker(pytest.mark.skip(reason="needs CODE0_REAL_CLAUDE=1"))
        if "real_e2e" in item.keywords and not e2e:
            item.add_marker(pytest.mark.skip(reason="needs CODE0_REAL_E2E=1"))


# ---- database ----------------------------------------------------------------------------------


def _alembic_config():
    from alembic.config import Config

    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "src" / "code0" / "db" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", TEST_DB_URL.replace("%", "%%"))
    return cfg


@pytest.fixture(scope="session", autouse=True)
def _database() -> Iterator[None]:
    from alembic import command
    from sqlalchemy import create_engine, text

    engine = create_engine(TEST_DB_URL)
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA IF EXISTS public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))
    engine.dispose()
    command.upgrade(_alembic_config(), "head")
    yield


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch, _database) -> Iterator[None]:
    """Fresh settings/engine/storage, temp data dir, clean tables for every test."""
    from sqlalchemy import text

    from code0.claude.policy import reset_policy
    from code0.config import reset_settings, set_process_role
    from code0.db.engine import get_engine, reset_engine
    from code0.db.models import ALL_TABLES
    from code0.storage import reset_storage

    monkeypatch.setenv("CODE0_DATA_DIR", str(tmp_path / "data"))
    # Session snapshots/restores (slice 2C) and the fake CLI's transcripts stay in the test's tmp dir —
    # never the developer's ~/.claude. Real-CLI tests switch back (``real_claude_bin``).
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude-config"))
    reset_settings()
    reset_engine()
    reset_storage()
    reset_policy()
    with get_engine().begin() as conn:
        conn.execute(text(f"TRUNCATE {', '.join(ALL_TABLES)} RESTART IDENTITY CASCADE"))
    yield
    set_process_role("service")  # an in-process worker main() declares "worker"; don't leak it
    reset_engine()
    reset_settings()
    reset_storage()
    reset_policy()


@pytest.fixture
def settings():
    from code0.config import get_settings

    return get_settings()


@pytest.fixture
def db():
    """A SQLAlchemy session; commits on success."""
    from code0.db.engine import session_scope

    with session_scope() as s:
        yield s


# ---- domain helpers ----------------------------------------------------------------------------


@pytest.fixture
def make_user():
    from code0.auth.sessions import upsert_user
    from code0.db.engine import session_scope

    def _make(email: str = "ana@smalltech.in", name: str = "Ana", tenant: str = "smalltech"):
        with session_scope() as s:
            user = upsert_user(s, tenant=tenant, sub=f"dev:{email}", email=email, name=name)
            s.expunge(user)
            return user

    return _make


@pytest.fixture
def make_build(make_user):
    from code0.db.engine import session_scope
    from code0.db.models import Build

    def _make(idea: str = "a shared grocery list for a flat", status: str = "intake",
              tenant: str = "smalltech", user=None, **fields):
        user = user or make_user()
        with session_scope() as s:
            build = Build(tenant=tenant, created_by=user.id, idea=idea, status=status, **fields)
            s.add(build)
            s.flush()
            s.expunge(build)
            return build

    return _make


@dataclass
class SignedIn:
    user_id: uuid.UUID
    cookie: str
    csrf: str
    role: str

    @property
    def cookies(self) -> dict[str, str]:
        return {"code0_session": self.cookie}

    @property
    def cookie_header(self) -> dict[str, str]:
        return {"Cookie": f"code0_session={self.cookie}"}

    @property
    def headers(self) -> dict[str, str]:
        return {"X-CSRF-Token": self.csrf}


@pytest.fixture
def sign_in(make_user):
    """``sign_in("editor")`` → SignedIn (cookie + csrf) for a fresh user; ``tenant=`` picks the team."""
    from code0.auth.sessions import create_session
    from code0.db.engine import session_scope

    def _sign_in(role: str = "editor", email: str | None = None,
                 tenant: str = "smalltech") -> SignedIn:
        domain = "smalltech.in" if tenant == "smalltech" else f"{tenant}.example"
        user = make_user(email=email or f"{role}-{uuid.uuid4().hex[:6]}@{domain}", name=role.title(),
                         tenant=tenant)
        with session_scope() as s:
            cookie, row = create_session(s, user.id, role)
            return SignedIn(user.id, cookie, row.csrf_token, role)

    return _sign_in


# ---- app / HTTP --------------------------------------------------------------------------------


@pytest.fixture
def app():
    from code0.main import create_app

    return create_app()


@pytest.fixture
async def client(app):
    import httpx

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as c:
        yield c


# ---- demos app (Phase 5, 5B) ----------------------------------------------------------------------
# Demos are served by the demos app on its own origin, never the service. ``demos_stack`` runs the demos
# app (lifespan on: reaper) whose ``HttpDemoSource`` reaches a service app in-process:
# ``GET /internal/demos/{id}`` through an ASGI transport with the per-process local token, the granted
# bundle through ``SyncASGITransport`` (the bundle download is sync, in a worker thread).


def in_process_source(service_app, base_url: str = "http://testserver"):
    """An ``HttpDemoSource`` that reaches ``service_app`` in-process (local token)."""
    import asyncio

    import httpx

    from code0.demos.source import HttpDemoSource, LocalProcessTokenProvider

    class SyncASGITransport(httpx.BaseTransport):
        """A sync httpx transport over an ASGI app (one event loop per request, run in the caller's
        thread — the demos manager downloads bundles from a worker thread)."""

        def __init__(self, app):
            self._inner = httpx.ASGITransport(app=app)

        def handle_request(self, request: httpx.Request) -> httpx.Response:
            async def go() -> httpx.Response:
                body = b"".join(request.stream) if request.stream is not None else b""
                req = httpx.Request(request.method, request.url, headers=request.headers,
                                    content=body)
                resp = await self._inner.handle_async_request(req)
                content = b"".join([chunk async for chunk in resp.stream])
                return httpx.Response(resp.status_code, headers=resp.headers, content=content)

            return asyncio.run(go())

    return HttpDemoSource(base_url, LocalProcessTokenProvider(),
                          transport=httpx.ASGITransport(app=service_app),
                          bundle_transport=SyncASGITransport(service_app))


@pytest.fixture
def demos_stack():
    """``async with demos_stack(service_app=None) as (client, manager, demos_app)`` — the demos app
    (lifespan on) wired to the service app (default: a fresh ``create_app()``); demos stopped after."""
    from contextlib import asynccontextmanager

    import httpx

    @asynccontextmanager
    async def _stack(service_app=None):
        from code0.demos.app import create_demos_app, get_manager
        from code0.main import create_app

        service = service_app if service_app is not None else create_app()
        demos = create_demos_app(in_process_source(service))
        async with demos.router.lifespan_context(demos):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=demos),
                                         base_url="http://testserver") as c:
                yield c, get_manager(demos), demos

    return _stack


# ---- CLI ---------------------------------------------------------------------------------------


@dataclass
class FakeClaude:
    record: Path
    bin: str = FAKE_CLAUDE_BIN

    def use(self, scenario: str | Path | None = None, resume: str | Path | None = None) -> None:
        mp = self._mp  # type: ignore[attr-defined]
        if scenario is None:
            mp.delenv("FAKE_CLAUDE_SCENARIO", raising=False)
        else:
            mp.setenv("FAKE_CLAUDE_SCENARIO", str(scenario))
        if resume is None:
            mp.delenv("FAKE_CLAUDE_SCENARIO_RESUME", raising=False)
        else:
            mp.setenv("FAKE_CLAUDE_SCENARIO_RESUME", str(resume))

    def calls(self) -> list[dict]:
        if not self.record.exists():
            return []
        return [json.loads(line) for line in self.record.read_text().splitlines() if line.strip()]


@pytest.fixture
def fake_claude(tmp_path, monkeypatch) -> FakeClaude:
    """Fake CLI with call recording; ``fake_claude.use(<scenario>)`` selects the reply."""
    from code0.config import reset_settings

    record = tmp_path / "fake_claude_calls.jsonl"
    monkeypatch.setenv("CODE0_CLAUDE_BIN", FAKE_CLAUDE_BIN)
    monkeypatch.setenv("FAKE_CLAUDE_RECORD", str(record))
    monkeypatch.delenv("FAKE_CLAUDE_SCENARIO", raising=False)
    monkeypatch.delenv("FAKE_CLAUDE_SCENARIO_RESUME", raising=False)
    reset_settings()
    fc = FakeClaude(record=record)
    fc._mp = monkeypatch  # type: ignore[attr-defined]
    return fc


@pytest.fixture
def real_claude_bin(monkeypatch):
    """Switch ``CODE0_CLAUDE_BIN`` to the real CLI (use with ``@pytest.mark.real_claude``)."""
    from code0.config import reset_settings

    monkeypatch.setenv("CODE0_CLAUDE_BIN", _REAL_CLAUDE_BIN if "fake_claude" not in _REAL_CLAUDE_BIN
                       else "claude")
    if _REAL_CLAUDE_CONFIG_DIR:
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", _REAL_CLAUDE_CONFIG_DIR)
    else:
        monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    reset_settings()
    return os.environ["CODE0_CLAUDE_BIN"]


# ---- fake GCS (slice 2A) ------------------------------------------------------------------------------
GCS_TEST_BUCKET = "code0-test-bucket"


def _load_fake_gcs():
    import importlib.util
    import sys

    name = "code0_tests_fake_gcs"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, Path(__file__).parent / "fixtures" / "fake_gcs.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


@pytest.fixture
def fake_gcs():
    """A local GCS JSON-API server (real HTTP) the real google-cloud-storage client talks to."""
    server = _load_fake_gcs().FakeGcs().start()
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture
def gcs_bucket_factory(fake_gcs):
    """``make(**kw)`` → a ``GcsBucket`` on the fake server (fast retries); closed at teardown."""
    from google.auth.credentials import AnonymousCredentials
    from google.cloud import storage as gcs

    from code0.storage.gcs import GcsBucket
    from google.cloud.storage.retry import DEFAULT_RETRY

    made = []

    def make(**kw):
        client = gcs.Client(project="test", credentials=AnonymousCredentials(),
                            client_options={"api_endpoint": fake_gcs.url})
        kw.setdefault("retry", DEFAULT_RETRY.with_delay(initial=0.01, maximum=0.05).with_timeout(3))
        kw.setdefault("timeout", 10)
        b = GcsBucket(GCS_TEST_BUCKET, client=client, **kw)
        made.append(b)
        return b

    yield make
    for b in made:
        b._stop.set()


# ---- fake GitHub + fake Zer0 exchange (Round 2 R3, slice R3-C) -------------------------------------------


def load_fixture_module(name: str, filename: str):
    """Load ``tests/fixtures/<filename>`` once under ``code0_tests_<name>`` (shared with other conftests)."""
    import importlib.util

    key = f"code0_tests_{name}"
    if key not in sys.modules:
        spec = importlib.util.spec_from_file_location(key, Path(__file__).parent / "fixtures" / filename)
        module = importlib.util.module_from_spec(spec)
        sys.modules[key] = module
        spec.loader.exec_module(module)
    return sys.modules[key]


@pytest.fixture
def fake_github(tmp_path, monkeypatch):
    """The fake GitHub (REST + git smart HTTP); ``CODE0_GITHUB_API_URL`` points at it."""
    from code0.config import reset_settings

    fake = load_fixture_module("fake_github", "fake_github.py").FakeGitHub(
        root=tmp_path / "github").start()
    monkeypatch.setenv("CODE0_GITHUB_API_URL", fake.url)
    reset_settings()
    try:
        yield fake
    finally:
        fake.stop()
        reset_settings()


@pytest.fixture
def fake_exchange(fake_github, monkeypatch):
    """A fake Zer0 (a ``FakeIssuer`` with a ``FakeZer0Exchange`` attached, registered with ``fake_github``)
    and ``CODE0_ZER0_ISSUER`` / ``_CLIENT_ID`` / ``_CLIENT_SECRET`` pointing at it. ``.issuer`` is the
    ``FakeIssuer`` (sign-in)."""
    from code0.config import reset_settings
    from code0.github import access

    issuer = load_fixture_module("fake_issuer", "fake_issuer.py").FakeIssuer().start()
    exchange = load_fixture_module("fake_zer0_exchange", "fake_zer0_exchange.py").FakeZer0Exchange(
        client_id=issuer.client_id, client_secret=issuer.client_secret, github=fake_github,
        issuer=issuer)
    issuer.exchange = exchange
    monkeypatch.setenv("CODE0_ZER0_ISSUER", issuer.url)
    monkeypatch.setenv("CODE0_ZER0_CLIENT_ID", issuer.client_id)
    monkeypatch.setenv("CODE0_ZER0_CLIENT_SECRET", issuer.client_secret)
    reset_settings()
    access.reset_caches()
    try:
        yield exchange
    finally:
        issuer.stop()
        access.reset_caches()
        reset_settings()
