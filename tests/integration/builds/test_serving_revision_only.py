"""R1-S: background loops run only on the serving revision. A production-configured app (lifespan
entered) starts no dispatcher/intake/outbox loop and no boot ``recover()``; everything is claimed from
``POST /internal/tick``, the nudge, or an intake-card answer (spec/architecture.md → "Background loops
run only on the serving revision")."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import shutil
import sys
import time
import uuid
from datetime import timedelta
from pathlib import Path

import httpx
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import select

from code0.builds import queue
from code0.db.engine import session_scope
from code0.db.models import Build, NotificationRow, QuestionCard, TenantSettings, utcnow

FIX = Path(__file__).resolve().parents[2] / "fixtures"
AUD = "http://testserver"
LOOP_TASKS = {"code0-dispatcher", "code0-intake-loop", "code0-notify-sweep"}


def _load(name: str, filename: str):
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, FIX / filename)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


G = _load("code0_tests_fake_google_oidc", "fake_google_oidc.py")


class StubRunner:
    """The stub worker's runner seam: records ``start``; ``dead`` refs report not alive."""

    def __init__(self):
        self.started: list[str] = []
        self.dead: set[str] = set()
        self.alive_checks: list[str] = []

    def start(self, build_id, env):
        self.started.append(build_id)
        return f"stub:{len(self.started)}"

    def is_alive(self, ref):
        self.alive_checks.append(ref)
        return ref not in self.dead

    def stop(self, ref):
        pass


@pytest.fixture(autouse=True)
def _clean_process_state():
    from code0.builds import tick
    from code0.intake import loop

    tick.reset_state()
    yield
    loop.wait_in_flight(30)
    loop.shutdown()
    tick.disarm_nudge(5)
    tick.reset_state()


INTAKE_FIX = FIX / "intake"


@pytest.fixture
def rounds(monkeypatch):
    from code0.config import reset_settings

    def _set(lo: int, hi: int) -> None:
        monkeypatch.setenv("CODE0_INTAKE_MIN_ROUNDS", str(lo))
        monkeypatch.setenv("CODE0_INTAKE_MAX_ROUNDS", str(hi))
        reset_settings()

    return _set


@pytest.fixture
def scenario(tmp_path, fake_claude):
    """``scenario(round_1="e2e/round_1.json", …)`` → a fake-CLI scenario dir of copied intake fixtures."""

    def _make(**files: str) -> Path:
        d = tmp_path / "scenario"
        d.mkdir(exist_ok=True)
        for name, src in files.items():
            shutil.copy(INTAKE_FIX / src, d / f"{name}.json")
        fake_claude.use(d)
        return d

    return _make


@pytest.fixture
def new_build(make_user):
    def _make() -> str:
        user = make_user(email="ed@smalltech.in", name="Ed")
        with session_scope() as s:
            b = Build(tenant="smalltech", created_by=user.id, idea="a booking page for our meeting rooms",
                      status="intake")
            s.add(b)
            s.flush()
            return b.id

    return _make


@pytest.fixture
def runner(monkeypatch):
    from code0.builds import routes

    r = StubRunner()
    monkeypatch.setattr(routes, "get_runner", lambda: r)
    return r


@pytest.fixture
def google(monkeypatch):
    from code0.auth import google_idtoken

    fake = G.FakeGoogleOidc().start()
    google_idtoken.reset_key_cache()
    monkeypatch.setenv("CODE0_GOOGLE_CERTS_URL", fake.certs_url)
    try:
        yield fake
    finally:
        fake.stop()
        google_idtoken.reset_key_cache()


@pytest.fixture
def production(monkeypatch, google, fake_claude):
    from code0.config import reset_settings

    monkeypatch.setenv("CODE0_ENV", "production")
    monkeypatch.setenv("CODE0_SESSION_SECRET", "s" * 40)
    monkeypatch.setenv("CODE0_PUBLIC_URL", AUD)
    monkeypatch.setenv("CODE0_DEMOS_URL", "https://demos.example.test")
    monkeypatch.setenv("CODE0_INTERNAL_URL", AUD)
    monkeypatch.setenv("CODE0_DEMOS_SA_EMAIL", G.DEMOS_SA)
    monkeypatch.setenv("CODE0_SCHEDULER_SA_EMAIL", G.SCHEDULER_SA)
    monkeypatch.setenv("CODE0_NOTIFIER", "log")
    # R2-D: production-shaped settings need an owner login (rule 1), and a team's own login is a pool
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "owner-token-" + "x" * 20)
    monkeypatch.setenv("CODE0_CREDENTIALS_STORE", "db")
    monkeypatch.setenv("CODE0_CREDENTIALS_KEY", Fernet.generate_key().decode())
    reset_settings()


def _scheduler(google) -> dict[str, str]:
    return {"Authorization": f"Bearer {google.mint(G.SCHEDULER_SA, AUD)}"}


def _row(build_id: str) -> Build:
    with session_scope() as s:
        b = s.get(Build, build_id)
        s.expunge(b)
        return b


def _cards(build_id: str) -> list[QuestionCard]:
    with session_scope() as s:
        out = list(s.execute(select(QuestionCard).where(QuestionCard.build_id == build_id,
                                                        QuestionCard.source == "intake")).scalars())
        for c in out:
            s.expunge(c)
        return out


def _wait(pred, timeout: float = 5.0):
    deadline = time.monotonic() + timeout
    while not pred():
        assert time.monotonic() < deadline, f"not met within {timeout}s"
        time.sleep(0.05)


def _client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=AUD)


def _seed(make_build, queued_build, scenario_ready: bool = True):
    intake = make_build(status="intake")
    queued = queued_build(brief="Build a thing", title="Thing", notify=True)
    other = make_build(status="running", tenant="other-team", brief="b", title="Dead",
                       started_at=utcnow(), heartbeat_at=utcnow() - timedelta(seconds=5),
                       runner_ref="stub:dead")
    with session_scope() as s:
        # R2-D: "other-team" has its own saved login, i.e. its own pool, so its dead build doesn't hold the
        # owner pool's slot (it did hold "the first tenant's slot" before: one slot per tenant)
        s.merge(TenantSettings(tenant="other-team", claude_token_set=True))
        s.add(NotificationRow(id=uuid.uuid4(), build_id=queued.id, event_seq=1, tenant="smalltech",
                              recipient_sub="s", kind="succeeded", status="pending",
                              next_attempt_at=utcnow() - timedelta(seconds=1)))
    return intake, queued, other


async def test_production_starts_no_loop_then_the_tick_does_all_the_work(
        production, runner, google, scenario, rounds, fake_claude, make_build, queued_build, capsys):
    from code0.main import create_app

    rounds(2, 6)
    scenario(round_1="e2e/round_1.json")
    runner.dead.add("stub:dead")
    intake, queued, dead = _seed(make_build, queued_build)
    app = create_app()
    async with app.router.lifespan_context(app):
        await asyncio.sleep(7)       # longer than the 1 / 2 / 5 s loop periods, no request
        assert fake_claude.calls() == []
        assert _row(queued.id).status == "queued" and _row(queued.id).runner_ref is None
        assert runner.started == []
        with session_scope() as s:
            assert s.execute(select(NotificationRow.status)).scalar_one() == "pending"
        assert _row(dead.id).status == "running" and _row(dead.id).runner_ref == "stub:dead"
        assert runner.alive_checks == []                       # no boot recover(), no watchdog
        assert app.state.dispatcher is not None and app.state.dispatcher._task is None
        assert not LOOP_TASKS & {t.get_name() for t in asyncio.all_tasks()}
        assert not hasattr(app.state, "intake_loop")
        lines = [json.loads(x) for x in capsys.readouterr().out.splitlines() if x.startswith("{")]
        startup = [x for x in lines if x.get("event") == "startup"]
        assert startup and startup[-1]["background_loops"] == "requests_only"

        async with _client(app) as client:                     # 2. the scheduler's tick
            r = await client.post("/internal/tick", headers=_scheduler(google))
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["dispatched"] >= 1 and body["intake_started"] == 1 and body["sent"] == 1
        assert [c.round for c in _cards(intake.id)] == [1]
        assert _row(queued.id).status == "running" and queued.id in runner.started
        assert "stub:dead" in runner.alive_checks               # the watchdog handled it
        after = _row(dead.id)
        assert after.runner_ref != "stub:dead" or after.status != "running"
        with session_scope() as s:
            assert s.execute(select(NotificationRow.status)).scalar_one() == "sent"


async def test_one_api_request_nudges_the_dispatch_and_nothing_ran_before(
        production, runner, sign_in, make_build, queued_build):
    from code0.main import create_app

    queued = queued_build(brief="Build a thing", title="Thing")
    e = sign_in("editor")
    app = create_app()
    async with app.router.lifespan_context(app):
        await asyncio.sleep(2.5)
        assert runner.started == [] and _row(queued.id).status == "queued"
        async with _client(app) as client:
            r = await client.get("/api/me", headers=e.cookie_header)
        assert r.status_code == 200, r.text
        _wait(lambda: _row(queued.id).status == "running", 3)
        assert runner.started == [queued.id]


async def test_answering_an_intake_card_runs_the_next_round_and_the_brief_dispatches_it(
        production, runner, sign_in, new_build, scenario, rounds, fake_claude):
    from code0.intake import service
    from code0.main import create_app

    rounds(1, 2)
    scenario(round_1="e2e/round_1.json", brief="e2e/brief.json")
    bid = new_build()
    assert service.run_round(bid) == "questions"             # round 1 (a request did this)
    assert len(fake_claude.calls()) == 1
    [card] = _cards(bid)
    e = sign_in("editor")
    app = create_app()
    async with app.router.lifespan_context(app):
        async with _client(app) as client:
            r = await client.post(f"/api/builds/{bid}/questions/{card.id}/answer",
                                  json={"let_code0_decide": True}, headers=e.cookie_header | e.headers)
        assert r.status_code == 200, r.text
        _wait(lambda: len(fake_claude.calls()) == 2, 5)      # the next round ran — no tick
        _wait(lambda: _row(bid).status in ("queued", "running"), 5)
        _wait(lambda: _row(bid).status == "running" and runner.started == [bid], 3)   # dispatch_soon


async def test_local_app_keeps_its_loops(monkeypatch, scenario, rounds, fake_claude, make_build, runner):
    from code0.config import get_settings
    from code0.main import create_app

    assert get_settings().env == "local"
    rounds(2, 6)
    scenario(round_1="e2e/round_1.json")
    b = make_build(status="intake")
    app = create_app()
    async with app.router.lifespan_context(app):
        assert {"code0-intake-loop", "code0-dispatcher", "code0-notify-sweep"} <= {
            t.get_name() for t in asyncio.all_tasks()}
        _wait(lambda: len(_cards(b.id)) == 1, 5)             # no request, no tick
