"""Shared e2e helpers (slice 1F; imported by the e2e tests — conftest.py puts this dir on sys.path): a dedicated Postgres database and a live ``python -m code0`` server
subprocess (own process group, killed — with every child left in its data dir — on teardown)."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "fixtures"
BASE_TEST_URL = os.environ.get("CODE0_TEST_DATABASE_URL",
                               "postgresql+psycopg://sai@/code0_test?host=/tmp")


def db_url(name: str) -> str:
    """The test DB URL with its database name replaced (must end in ``_test``)."""
    assert name.endswith("_test")
    parts = urlsplit(BASE_TEST_URL)
    return urlunsplit(parts._replace(path="/" + name))


def prepare_database(url: str) -> None:
    """createdb if missing, then a fresh ``public`` schema + ``alembic upgrade head``."""
    from alembic import command
    from alembic.config import Config
    from sqlalchemy import create_engine, text

    name = urlsplit(url).path.lstrip("/")
    admin = create_engine(urlunsplit(urlsplit(url)._replace(path="/postgres")),
                          isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        exists = conn.execute(text("SELECT 1 FROM pg_database WHERE datname = :n"), {"n": name}).first()
        if not exists:
            conn.execute(text(f'CREATE DATABASE "{name}"'))
    admin.dispose()
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA IF EXISTS public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))
    engine.dispose()
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "src" / "code0" / "db" / "migrations"))
    cfg.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
    command.upgrade(cfg, "head")


def wait_for(fn: Callable, timeout: float = 30.0, interval: float = 0.25, what: str = "condition"):
    deadline = time.monotonic() + timeout
    last_exc: Exception | None = None
    while time.monotonic() < deadline:
        try:
            value = fn()
            if value:
                return value
        except Exception as exc:  # noqa: BLE001 — retried until the deadline
            last_exc = exc
        time.sleep(interval)
    raise AssertionError(f"timed out waiting for {what}" + (f" (last error: {last_exc!r})" if last_exc else ""))


def port_free(port: int) -> bool:
    import socket

    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", port)) != 0


@dataclass
class Server:
    url: str
    proc: subprocess.Popen
    log_path: Path
    data_dir: Path
    demos_url: str = ""   # Phase 5: the in-process demos server (its own origin), "" when none

    def log_text(self) -> str:
        text = self.log_path.read_text(errors="replace") if self.log_path.exists() else ""
        logs = self.data_dir / "logs"
        if logs.is_dir():
            for f in sorted(logs.glob("*.log")):
                text += "\n" + f.read_text(errors="replace")
        return text


DEMOS_PORT_OFFSET = 1000   # Phase 5: the demos server of a test server on port P listens on P + 1000


def build_server_env(base_env, env_overrides: dict[str, str | None], port: int, demos_port: int,
                     data_dir: Path) -> dict[str, str]:
    """The environment of a test server (pure: no process started). A ``None`` override means
    "unset this key" (e.g. ``CODE0_CLAUDE_BIN: None`` = the real CLI)."""
    env = dict(base_env)
    for key in ("FAKE_CLAUDE_RECORD", "FAKE_CLAUDE_SCENARIO", "FAKE_CLAUDE_SCENARIO_RESUME",
                "CODE0_ZER0_ISSUER", "PYTEST_CURRENT_TEST"):
        env.pop(key, None)
    env.update({
        "CODE0_ENV": "local", "CODE0_HOST": "127.0.0.1", "CODE0_PORT": str(port),
        "CODE0_PUBLIC_URL": f"http://127.0.0.1:{port}",
        "CODE0_INTERNAL_URL": f"http://127.0.0.1:{port}",
        "CODE0_DATA_DIR": str(data_dir), "CODE0_DEV_LOGIN": "1",
        "CODE0_DEMOS_PORT": str(demos_port),
    })
    env.pop("CODE0_DEMOS_URL", None)
    if "fake_claude" in (env_overrides.get("CODE0_CLAUDE_BIN") or "") or "fake_claude" in (env.get("CODE0_CLAUDE_BIN") or ""):
        env.setdefault("CODE0_WORKER_API_RETRY_BUDGET_S", "20")  # an orphaned fake-CLI worker gives up fast
    real_config = env.pop("CODE0_TEST_REAL_CLAUDE_CONFIG_DIR", "")  # undo the per-test isolation
    if real_config:
        env["CLAUDE_CONFIG_DIR"] = real_config
    else:
        env.pop("CLAUDE_CONFIG_DIR", None)
    for key, value in env_overrides.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = value
    return env


def start_server(port: int, env_overrides: dict[str, str | None], data_dir: Path,
                 log_path: Path, timeout: float = 60, demos_port: int | None = None) -> Server:
    """``python -m code0`` on ``port`` plus (Phase 5) its in-process demos server on ``demos_port``
    (default ``port + 1000``; 0 = none) — demos live on their own origin."""
    demos_port = port + DEMOS_PORT_OFFSET if demos_port is None else demos_port
    for p in (port, demos_port):
        if p and not port_free(p):
            raise RuntimeError(f"port {p} is already in use — stop whatever runs there first")
    env = build_server_env(os.environ, env_overrides, port, demos_port, data_dir)
    log = open(log_path, "wb")  # noqa: SIM115 — closed with the process
    proc = subprocess.Popen([sys.executable, "-m", "code0"], cwd=str(ROOT), env=env, stdout=log,
                            stderr=subprocess.STDOUT, start_new_session=True)
    log.close()
    server = Server(f"http://127.0.0.1:{port}", proc, log_path, data_dir,
                    f"http://127.0.0.1:{demos_port}" if demos_port else "")

    def healthy():
        if proc.poll() is not None:
            raise RuntimeError("server exited:\n" + server.log_text()[-3000:])
        ok = httpx.get(server.url + "/healthz", timeout=2).status_code == 200
        if ok and server.demos_url:
            ok = httpx.get(server.demos_url + "/health", timeout=2).status_code == 200
        return ok

    try:
        wait_for(healthy, timeout=timeout, what="server /healthz")
    except BaseException:
        stop_server(server)
        raise
    return server


def _kill_group(pid: int, sig: int) -> None:
    try:
        os.killpg(pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def stop_server(server: Server) -> None:
    """SIGTERM the server group (lifespan stops demos), then SIGKILL anything still alive —
    including workers/demos/fake CLIs started in their own groups, found by the data dir."""
    if server.proc.poll() is None:
        _kill_group(server.proc.pid, signal.SIGTERM)
        try:
            server.proc.wait(timeout=20)
        except subprocess.TimeoutExpired:
            _kill_group(server.proc.pid, signal.SIGKILL)
            server.proc.wait(timeout=10)
    pids: set[int] = set()
    out = subprocess.run(["pgrep", "-f", str(server.data_dir)], capture_output=True, text=True)
    pids.update(int(raw) for raw in out.stdout.split() if raw.isdigit())
    # workers / fake CLIs carry the data dir only in their ENVIRONMENT (`ps -E` shows it on macOS)
    needle = f"CODE0_DATA_DIR={server.data_dir}"
    env_out = subprocess.run(["ps", "-E", "-ax", "-o", "pid=,command="], capture_output=True, text=True)
    for line in env_out.stdout.splitlines():
        parts = line.split(None, 1)
        if len(parts) == 2 and parts[0].isdigit() and needle in parts[1].split():
            pids.add(int(parts[0]))
    pids.discard(os.getpid())
    for pid in sorted(pids):
        try:
            os.killpg(os.getpgid(pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            try:
                os.kill(pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass


class Api:
    """A signed-in HTTP client (dev login) with the CSRF header set.

    ``tenant``: the dev form's Team field (a Zer0 tenant slug; ``None`` = the owner tenant).
    ``session_cookie``: sign in with an existing ``code0_session`` value instead (a deployed service,
    which refuses dev login — tests/e2e/test_real_build.py with ``CODE0_E2E_BASE_URL``)."""

    def __init__(self, base: str, email: str, role: str, name: str | None = None,
                 session_cookie: str | None = None, tenant: str | None = None):
        self.client = httpx.Client(base_url=base, timeout=30, follow_redirects=False)
        if session_cookie:
            self.client.cookies.set("code0_session", session_cookie)
        else:
            form = {"email": email, "name": name or role.title(), "role": role, "next": "/"}
            if tenant:      # Round 2 R2-F: the dev form's Team field (empty = the owner tenant)
                form["tenant"] = tenant
            r = self.client.post("/auth/dev", data=form)
            assert r.status_code == 302, r.text
        r = self.client.get("/api/me")
        assert r.status_code == 200, f"/api/me → {r.status_code} (not signed in)"
        me = r.json()
        self.client.headers["X-CSRF-Token"] = me["csrf_token"]
        self.me = me

    def get(self, path: str, **kw):
        return self.client.get(path, **kw)

    def post(self, path: str, json=None, **kw):
        return self.client.post(path, json=json, **kw)

    def close(self):
        self.client.close()


@pytest.fixture
def api_factory():
    made: list[Api] = []

    def _make(base: str, email: str, role: str, name: str | None = None,
              tenant: str | None = None) -> Api:
        a = Api(base, email, role, name, tenant=tenant)
        made.append(a)
        return a

    yield _make
    for a in made:
        a.close()


# ---- Phase 3 (slice 3E) -------------------------------------------------------------------------------

TERMINAL_STATUSES = frozenset({"succeeded", "failed", "cancelled"})


def notify_bodies(fake, build_id: str, kind: str | None = None) -> list[dict]:
    """The fake Zer0 notify endpoint's request bodies for one build (by ``dedupe_key``), optionally of
    one ``kind`` (``needs_you`` / ``succeeded`` / ``failed``)."""
    prefix = f"code0:{build_id}:"
    return [b for b in fake.bodies()
            if str(b.get("dedupe_key", "")).startswith(prefix) and (kind is None or b.get("kind") == kind)]


def read_events(api: "Api", build_id: str, since: int = 0) -> list[dict]:
    """Every highlight of a TERMINAL build via the SSE replay (the stream closes after the replay)."""
    import json

    out: list[dict] = []
    with api.client.stream("GET", f"/api/builds/{build_id}/events", params={"since": since},
                           timeout=60) as r:
        if r.status_code == 204:
            return out
        assert r.status_code == 200, r.status_code
        for line in r.iter_lines():
            if line.startswith("data: "):
                out.append(json.loads(line[6:]))
    return out


def kinds_after(events: list[dict], kind: str, title_prefix: str = "") -> list[str]:
    """The kinds of the events after the LAST event of ``kind`` (whose title starts with
    ``title_prefix``); ``[]`` when there is none. Used for "≥ 1 gate_pass and commit after the retry"."""
    at = None
    for i, ev in enumerate(events):
        if ev.get("kind") == kind and str(ev.get("title", "")).startswith(title_prefix):
            at = i
    if at is None:
        return []
    return [ev.get("kind") for ev in events[at + 1:]]


def statuses_after(events: list[dict], kind: str) -> list[str]:
    """``detail.status`` of every ``status`` event after the last event of ``kind``."""
    at = max((i for i, ev in enumerate(events) if ev.get("kind") == kind), default=None)
    if at is None:
        return []
    return [str((ev.get("detail") or {}).get("status")) for ev in events[at + 1:]
            if ev.get("kind") == "status"]


def log_has_claude_call(log_text: str, kind: str) -> bool:
    """True when a JSON log line ``{"event": "claude_call", "kind": <kind>, …}`` is in ``log_text``."""
    import json

    for line in log_text.splitlines():
        line = line.strip()
        if not line.startswith("{") or "claude_call" not in line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict) and rec.get("event") == "claude_call" and rec.get("kind") == kind:
            return True
    return False


def random_unlock_word(length: int = 10) -> str:
    """A random lowercase word no model could guess (the hint & retry e2e's secret)."""
    import secrets
    import string

    return "".join(secrets.choice(string.ascii_lowercase) for _ in range(length))


def unlock_hint(word: str) -> str:
    return f"The unlock word is {word}. Put it on the home page."


UNLOCK_CONSTRAINT = ("The home page must show the unlock word. The unlock word is not known yet; it will be "
                     "given later as a hint. Without it do not plan or write anything: end at once with "
                     "`CODE0_BLOCKED unlock word missing`.")


def unlock_brief(constraint: str = UNLOCK_CONSTRAINT) -> dict[str, str]:
    """The fixed brief of tests/e2e/test_hint_retry.py (intake is skipped): a one-page app whose
    Constraints line is the impossible-until-hinted unlock-word rule (Phase 3 gate step 4)."""
    brief = "\n".join([
        "What: a one-page \"unlock\" site that greets visitors and shows the team's unlock word.",
        "Who: anyone on the team with the link; no sign-in.",
        "Phase 1: one HTML home page served by the app, with a heading and the unlock word.",
        "Features: the home page with the heading \"Unlock\" and the unlock word in large text.",
        "Constraints: " + constraint,
    ])
    return {"idea": "a one-page site that shows our team's unlock word", "title": "Unlock word page",
            "brief": brief, "phase1_path": "Open the home page and read the unlock word."}


def seed_queued_build(url: str, email: str, idea: str, title: str, brief: str, phase1_path: str) -> str:
    """Create a build for the (already signed-in) user ``dev:<email>`` directly in the database at
    ``url`` with a ready brief — no intake — and enqueue it, in ONE transaction (the intake loop never
    sees it in ``intake``). Returns the build id; the server's dispatcher starts it on its next tick."""
    from types import SimpleNamespace

    from sqlalchemy import create_engine, select
    from sqlalchemy.orm import Session

    from code0 import events
    from code0.builds import queue
    from code0.db.models import EventKind, User

    engine = create_engine(url)
    try:
        with Session(engine) as s, s.begin():
            user = s.execute(select(User).where(User.sub == f"dev:{email}")).scalar_one()
            build = queue.create_build(s, SimpleNamespace(tenant=user.tenant, user_id=user.id), idea,
                                       skip_intake=True)
            build.title, build.brief, build.phase1_path = title, brief, phase1_path
            build.assumptions = []
            events.append(s, build.id, EventKind.brief_ready, f"Brief ready: {title}",
                          {"title": title, "assumptions": 0})
            queue.enqueue(s, build.id)
            return build.id
    finally:
        engine.dispose()


def load_fake_notify():
    """tests/fixtures/fake_zer0_notify.py as a module (same module name as the 3B test conftests use)."""
    import importlib.util

    name = "code0_tests_fake_zer0_notify"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, FIXTURES / "fake_zer0_notify.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


# ---- Phase 4 (slice 4G) -------------------------------------------------------------------------------

WORKER_PROBE = Path(__file__).resolve().parent / "worker_env_probe.py"
# What a B3 worker must never hold (spec/architecture.md → "Worker isolation (B3)").
WORKER_FORBIDDEN_ENV = ("CODE0_DATABASE_URL", "CODE0_TEST_DATABASE_URL", "CLAUDE_CODE_OAUTH_TOKEN",
                        "CODE0_SESSION_SECRET", "CODE0_GITHUB_TOKEN", "CODE0_MCP_TOKEN",
                        "CODE0_CREDENTIALS_KEY", "CODE0_ZER0_CLIENT_SECRET")
GIT_ENV = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
           "GIT_AUTHOR_NAME": "Dev", "GIT_AUTHOR_EMAIL": "dev@example.com",
           "GIT_COMMITTER_NAME": "Dev", "GIT_COMMITTER_EMAIL": "dev@example.com",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}


def worker_probe_env(probe_file: Path) -> dict[str, str]:
    """Server env overrides that start every worker through ``worker_env_probe.py``."""
    import shlex

    return {"CODE0_WORKER_CMD": f"{shlex.quote(sys.executable)} {shlex.quote(str(WORKER_PROBE))}",
            "CODE0_E2E_WORKER_PROBE": str(probe_file)}


def read_worker_probe(probe_file: Path, build_id: str) -> list[dict]:
    """The probe lines recorded for ``build_id`` (one per worker start)."""
    import json

    if not probe_file.exists():
        return []
    out = []
    for line in probe_file.read_text().splitlines():
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict) and build_id in (rec.get("argv") or []):
            out.append(rec)
    return out


def b3_violations(record: dict) -> list[str]:
    """Why a worker probe record breaks B3 (``[]`` = isolated): a forbidden variable is present, the
    storage isn't ``service``, or there is no claim code."""
    present = set(record.get("present") or [])
    bad = [f"{k} in the worker env" for k in WORKER_FORBIDDEN_ENV if k in present]
    if record.get("storage") != "service":
        bad.append(f"CODE0_STORAGE={record.get('storage')!r} (want 'service')")
    if "CODE0_BUILD_CLAIM" not in present:
        bad.append("no CODE0_BUILD_CLAIM")
    return bad


def git(cwd, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, env=GIT_ENV, check=True, capture_output=True,
                          text=True).stdout.strip()


def fixture_bundle(work_dir: Path, fixture: str = "mvp_fastapi",
                   message: str = "the hand-written app") -> tuple[Path, str]:
    """``tests/fixtures/<fixture>`` as a one-commit git repo on ``main`` → (bundle path, HEAD sha)."""
    import shutil

    repo = work_dir / f"{fixture}-repo"
    shutil.copytree(FIXTURES / fixture, repo, ignore=shutil.ignore_patterns("__pycache__", ".venv"))
    git(repo, "init", "-q", "-b", "main")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)
    head = git(repo, "rev-parse", "HEAD")
    bundle = work_dir / f"{fixture}.bundle"
    git(repo, "bundle", "create", str(bundle), "--all")
    return bundle, head


def seed_iterate_parent(url: str, data_dir: Path, email: str, work_dir: Path, *,
                        fixture: str = "mvp_fastapi", title: str = "Fixture FastAPI MVP",
                        idea: str = "a small hand-written FastAPI app with a home page") -> dict:
    """Phase 4 gate step 4's parent, SEEDED (no build spent): ``tests/fixtures/<fixture>`` as a one-commit
    repo whose bundle is stored as ``builds/<id>/repo.bundle`` in the server's local bucket
    (``<data_dir>/bucket``), and a ``succeeded`` build with ``demo_status=ready`` created by the
    (already signed-in) ``dev:<email>`` user — a codebase code0 did not build and that has no ``spec/``.
    Returns ``{"build_id", "head", "bundle"}``."""
    from sqlalchemy import create_engine, select
    from sqlalchemy.orm import Session

    from code0.db.models import Build, User, utcnow
    from code0.storage import LocalBucket, bundle_key

    work_dir.mkdir(parents=True, exist_ok=True)
    bundle, head = fixture_bundle(work_dir, fixture)
    engine = create_engine(url)
    try:
        with Session(engine) as s, s.begin():
            user = s.execute(select(User).where(User.sub == f"dev:{email}")).scalar_one()
            now = utcnow()
            build = Build(tenant=user.tenant, created_by=user.id, idea=idea, scope="phase1",
                          skip_intake=True, status="succeeded", stage="done", title=title,
                          brief=idea, phase1_path="Open the home page.", assumptions=[],
                          demo_status="ready", created_at=now, updated_at=now, queued_at=now,
                          started_at=now, finished_at=now)
            s.add(build)
            s.flush()
            build_id = build.id
    finally:
        engine.dispose()
    LocalBucket(Path(data_dir) / "bucket").put_file(bundle_key(build_id), bundle)
    return {"build_id": build_id, "head": head, "bundle": bundle}


def bundle_contains_ancestor(bundle: Path, sha: str, work_dir: Path) -> bool:
    """True when commit ``sha`` is an ancestor of (or equal to) the bundle's ``main``."""
    clone = work_dir / f"anc-{bundle.stem}-{sha[:8]}"
    subprocess.run(["git", "clone", "-q", "--branch", "main", str(bundle), str(clone)], env=GIT_ENV,
                   check=True, capture_output=True)
    r = subprocess.run(["git", "merge-base", "--is-ancestor", sha, "HEAD"], cwd=clone, env=GIT_ENV,
                       capture_output=True)
    return r.returncode == 0


def zip_names(data: bytes) -> list[str]:
    import io
    import zipfile

    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        return zf.namelist()


def zip_has(names: list[str], rel: str) -> bool:
    """``rel`` (e.g. ``app/main.py``) under the archive's one top-level ``<slug>/`` prefix."""
    return any(n.split("/", 1)[-1] == rel for n in names if "/" in n)


def ping_request(word: str) -> str:
    """Phase 4 gate step 4's change request, word for word."""
    return ('Add an endpoint GET /api/ping that returns JSON {"pong": "' + word +
            '"} and show that word on the home page.')


RAW_TRANSCRIPT_MARKERS = ('"tool_use"', '"tool_result"', '"parent_tool_use_id"', '"type": "assistant"',
                          '"type":"assistant"', '"thinking"')


def raw_transcript_markers(text: str) -> list[str]:
    """The raw stream-json markers found in an API response body (``[]`` = clean)."""
    return [m for m in RAW_TRANSCRIPT_MARKERS if m in text]


@dataclass
class FakeGitHubProc:
    url: str
    token: str
    root: Path
    proc: subprocess.Popen

    def bare_ref(self, full_name: str, ref: str = "refs/heads/main") -> str | None:
        bare = self.root / f"{full_name}.git"
        if not bare.is_dir():
            return None
        r = subprocess.run(["git", "--git-dir", str(bare), "rev-parse", "--verify", "-q", ref],
                           env=GIT_ENV, capture_output=True, text=True)
        return r.stdout.strip() or None

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=10)


def _spawn_fake(argv: list[str], prefix: str, what: str, timeout: float) -> tuple[subprocess.Popen, str]:
    """Start a fake's CLI and return ``(process, url)`` parsed from its first ``<prefix>=<url>`` line."""
    proc = subprocess.Popen([sys.executable, *argv], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            text=True)
    deadline = time.monotonic() + timeout
    url = None
    while time.monotonic() < deadline and url is None:
        line = proc.stdout.readline()
        if not line:
            if proc.poll() is not None:
                break
            continue
        if line.startswith(prefix + "="):
            url = line.split("=", 1)[1].strip()
    if url is None:
        proc.kill()
        raise RuntimeError(f"{what} did not print {prefix}")
    return proc, url


def start_fake_github(token: str, root: Path, timeout: float = 20,
                      seed: dict[str, Path] | None = None) -> FakeGitHubProc:
    """``python tests/fixtures/fake_github.py --port 0 --token T --root DIR [--seed owner/name=DIR …]`` →
    its URL (from the ``FAKE_GITHUB_URL=…`` line). ``seed`` maps ``"owner/name"`` to a directory whose
    files become the repo's one commit. The caller stops it (``.stop()``)."""
    root.mkdir(parents=True, exist_ok=True)
    argv = [str(FIXTURES / "fake_github.py"), "--port", "0", "--token", token, "--root", str(root)]
    for full_name, source in (seed or {}).items():
        argv += ["--seed", f"{full_name}={source}"]
    proc, url = _spawn_fake(argv, "FAKE_GITHUB_URL", "fake_github.py", timeout)
    return FakeGitHubProc(url, token, root, proc)


@dataclass
class FakeExchangeProc:
    url: str
    client_secret: str
    proc: subprocess.Popen

    def stop(self) -> None:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=10)


def start_fake_exchange(connect: dict[str, str], github_url: str,
                        client_secret: str = "e2e-fake-zer0-secret-" + "x" * 16,
                        timeout: float = 20) -> FakeExchangeProc:
    """``python tests/fixtures/fake_zer0_exchange.py --port 0 --client-secret S --github-url URL
    --connect tenant=org …`` → its URL (from the ``FAKE_ZER0_URL=…`` line). Point the server at it with
    ``CODE0_ZER0_ISSUER=<url>`` and ``CODE0_ZER0_CLIENT_SECRET=<client_secret>``; its tokens are
    registered with the fake GitHub at ``github_url``. The caller stops it (``.stop()``)."""
    argv = [str(FIXTURES / "fake_zer0_exchange.py"), "--port", "0", "--client-secret", client_secret,
            "--github-url", github_url]
    for tenant, org in connect.items():
        argv += ["--connect", f"{tenant}={org}"]
    proc, url = _spawn_fake(argv, "FAKE_ZER0_URL", "fake_zer0_exchange.py", timeout)
    return FakeExchangeProc(url, client_secret, proc)


def _load_fixture_module(filename: str, name: str):
    import importlib.util

    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, FIXTURES / filename)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


def start_fake_signer(*, exchange: dict | None = None):
    """Round 2 R4-E: a ``FakeZer0Signer`` running IN this process (so a test mints ``X-Zer0-Identity`` tokens
    with ``signer.mint_identity(...)`` / ``mint_unlinked(...)``), serving discovery + the JWKS; one URL is the
    server's ``CODE0_ZER0_ISSUER`` and token endpoint. ``exchange`` (optional) attaches a ``FakeZer0Exchange``:
    ``{"github_url": <fake GitHub URL>, "connect": {"acme": "acme-org", ...}, "client_secret": S}`` — reachable as
    ``signer.exchange`` (``fail_next(...)``, ``requests``) and ``signer.client_secret``. The caller calls
    ``signer.stop()``."""
    signer = _load_fixture_module("fake_zer0_signer.py", "code0_tests_fake_zer0_signer").FakeZer0Signer().start()
    signer.client_secret = ""
    if exchange is not None:
        mod = _load_fixture_module("fake_zer0_exchange.py", "code0_tests_fake_zer0_exchange")
        secret = exchange.get("client_secret") or "e2e-fake-zer0-secret-" + "x" * 16
        ex = mod.FakeZer0Exchange(client_id="code0", client_secret=secret,
                                  github=exchange.get("github_url"), signer=signer)
        ex.connected.update(exchange.get("connect") or {})
        signer.exchange = ex
        signer.client_secret = secret
    return signer


# ---- close-out: a real build, then a real iterate (tests/e2e/test_real_build_iterate.py) -----------------


def counter_brief() -> dict[str, str]:
    """The tiny fixed brief of tests/e2e/test_real_build_iterate.py (intake is skipped): a FastAPI page
    with a counter and ``POST /api/inc`` — small enough to build quickly, with no unlock-word trick."""
    brief = "\n".join([
        "What: a one-page FastAPI counter app.",
        "Who: anyone with the link; no sign-in.",
        "Phase 1: one HTML home page with the current count and an \"Increment\" button that calls "
        "POST /api/inc, which adds 1 and returns JSON {\"count\": <n>}.",
        "Features: the home page (heading \"Counter\", the count, the button); POST /api/inc; "
        "the count is kept in memory.",
        "Constraints: Python + FastAPI only, no database, no build step, keep it minimal.",
    ])
    return {"idea": "a FastAPI page that shows a counter with a POST /api/inc endpoint",
            "title": "Counter", "brief": brief,
            "phase1_path": "Open the home page, press Increment, see the count go up."}


def word_request(word: str) -> str:
    """The change request of tests/e2e/test_real_build_iterate.py."""
    return ('Add GET /api/word returning JSON {"word": "' + word +
            '"} and show the word on the home page.')


def bundle_main_head(bundle: Path) -> str:
    """The commit ``refs/heads/main`` points at in a git bundle (``git bundle list-heads``)."""
    out = subprocess.run(["git", "bundle", "list-heads", str(bundle), "refs/heads/main"],
                         env=GIT_ENV, check=True, capture_output=True, text=True).stdout
    for line in out.splitlines():
        sha, _, ref = line.strip().partition(" ")
        if ref == "refs/heads/main" and len(sha) == 40:
            return sha
    raise ValueError(f"no refs/heads/main in {bundle}")
