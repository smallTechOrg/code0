"""R4-D required tests 6 and 11 — ``ask_code`` over MCP (a REAL ``mcp`` SDK client, identities from the fake signer,
the fake GitHub behind the fake Zer0 exchange) with the real ask worker (a subprocess with no database access, the
fake CLI) reaching a live service, and ``get_status`` of code questions (the asker only)."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import time
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy import select

from code0.asks import service
from code0.db.engine import session_scope
from code0.db.models import ClaudePoolStatus, CodeAsk, User, utcnow

from .conftest import ACME_REPO, OTHER_REPO, auth_lines, text_of

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"
STREAMS = FIXTURES / "streams"
QUESTION = "What does /api/greet return?"
LINK = "Link your Slack account to Zer0 first — Zer0 sent you a one-time link."
REPLAYED = "That request was already used once. Ask Zer0 again."
BAD_REPO = "Give the repo as owner/name, or just its name in your team's GitHub organisation."
BAD_QUESTION = "Ask the question in 5–2000 characters."
BUSY = "code0 is answering other code questions for your team right now. Try again in a minute."
HOURLY = "Your team has asked code0 30 code questions in the last hour. Try again later."
NO_SUCH = "No such question."


@pytest.fixture
def live(monkeypatch, github_world):
    name = "code0_tests_worker_harness"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, FIXTURES / "worker_harness.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    svc = sys.modules[name].start_live_service(monkeypatch)
    yield svc
    svc.stop()


@pytest.fixture
def cli(monkeypatch, tmp_path):
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", str(STREAMS / "ask_ok"))
    monkeypatch.setenv("FAKE_CLAUDE_RECORD", str(tmp_path / "rec.jsonl"))
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat01-MCPASK-TEST-" + "Qz9" * 8)
    from code0.config import reset_settings

    reset_settings()
    yield
    service.set_runner(None)
    with service._process_lock:
        service._mine.clear()


@pytest.fixture(autouse=True)
def _fast_polls(monkeypatch):
    monkeypatch.setattr(service, "POLL_S", 0.2)


def ident(w, role="viewer", tenant="acme", sub="u_ana_acme_0000001", **kw):
    return w.signer.mint_identity(role=role, tenant=tenant, sub=sub, **kw)


def asks() -> list[CodeAsk]:
    with session_scope() as s:
        rows = list(s.execute(select(CodeAsk).order_by(CodeAsk.created_at)).scalars())
        for r in rows:
            s.expunge(r)
        return rows


def _clones(w) -> list:
    return [r for r in w.github.requests if r[1].endswith("/git-upload-pack")]


async def _refused(zer0, w, args, sentence, identity=None):
    r = await zer0.call("ask_code", args, identity=identity or ident(w))
    assert (r.is_error, text_of(r)) == (True, sentence)
    assert r.structured_content is None
    return r


async def _wait_final(ask_id: str, timeout: float = 60.0) -> CodeAsk:
    deadline = time.monotonic() + timeout
    while True:
        row = next((a for a in asks() if a.id == ask_id), None)
        if row is not None and row.status in ("answered", "failed"):
            return row
        assert time.monotonic() < deadline, "the question never finished"
        await asyncio.sleep(0.2)


# ---- 1. the happy path --------------------------------------------------------------------------------------


async def test_a_viewer_gets_the_answer_within_the_call(zer0, github_world, live, cli, all_logs):
    w = github_world
    seeded = w.github.ref(ACME_REPO, "refs/heads/main")
    r = await zer0.call("ask_code", {"repo": "greeter", "question": QUESTION}, identity=ident(w))
    assert r.is_error is False, text_of(r)
    out = r.structured_content
    assert set(out) == {"ask_id", "repo", "status", "answer", "files", "base_sha", "error"}
    assert out["repo"] == ACME_REPO and out["status"] == "answered" and out["base_sha"] == seeded
    assert out["error"] is None and out["ask_id"].startswith("a_")
    assert out["answer"].startswith("/api/greet returns a JSON greeting")
    [row] = asks()
    base = f"{row.repo_url}/blob/{seeded}"
    assert out["files"] == [{"path": "greet/app.py", "line": 12, "url": f"{base}/greet/app.py#L12"},
                            {"path": "tests/test_app.py", "line": None, "url": f"{base}/tests/test_app.py"}]
    text = text_of(r)
    assert text.startswith("code0's answer about acme-org/greeter:\n\n/api/greet returns a JSON greeting")
    assert '"ask_id"' in text
    assert (row.id, row.tenant, row.status) == (out["ask_id"], "acme", "answered")
    with session_scope() as s:
        asker = s.get(User, row.user_id)
        assert (asker.tenant, asker.sub) == ("acme", "u_ana_acme_0000001")
    lines = [x for x in auth_lines(all_logs) if x.tool == "ask_code"]
    assert [x.decision for x in lines] == ["allowed"] and lines[0].ask_id == out["ask_id"]
    assert lines[0].tenant == "acme" and lines[0].role == "viewer"
    # nothing secret reached a log
    token = "sk-ant-oat01-MCPASK-TEST-" + "Qz9" * 8
    assert token not in all_logs.text and "eyJ" not in "".join(x.getMessage() for x in all_logs.records)


async def test_a_slow_answer_returns_the_id_and_get_status_gives_the_answer_later(zer0, github_world, live, cli,
                                                                                    monkeypatch):
    w = github_world
    monkeypatch.setenv("FAKE_CLAUDE_SLEEP_S", "5")
    monkeypatch.setattr(service, "ASK_WAIT_S", 2.0)
    t0 = time.monotonic()
    r = await zer0.call("ask_code", {"repo": ACME_REPO, "question": QUESTION}, identity=ident(w))
    assert time.monotonic() - t0 < 4.5
    assert r.is_error is False, text_of(r)
    out = r.structured_content
    assert out["status"] in ("queued", "running") and out["answer"] is None and out["files"] == []
    ask_id = out["ask_id"]
    assert text_of(r).startswith(f"code0 is still reading acme-org/greeter. Ask me again in a minute for the "
                                 f"answer to {ask_id}.")
    mid = await zer0.call("get_status", {"id": ask_id}, identity=ident(w))
    assert mid.is_error is False and mid.structured_content["status"] in ("queued", "running")
    assert text_of(mid).startswith("code0 is still reading acme-org/greeter. Ask again in a minute.")
    await _wait_final(ask_id)
    done = await zer0.call("get_status", {"id": ask_id}, identity=ident(w))
    assert done.is_error is False, text_of(done)
    data = done.structured_content
    assert data["status"] == "answered" and data["kind"] == "ask" and data["id"] == ask_id
    assert data["question"] == QUESTION and data["repo"] == ACME_REPO and data["error"] is None
    assert data["answer"].startswith("/api/greet returns") and data["files"][0]["path"] == "greet/app.py"
    assert text_of(done).startswith("code0's answer about acme-org/greeter:\n\n")
    assert set(data) == {"id", "kind", "repo", "question", "status", "answer", "files", "base_sha", "error",
                         "created_at"}


async def test_a_failed_question_is_an_error_in_the_call_and_a_sentence_in_get_status(zer0, github_world, live, cli,
                                                                                         monkeypatch):
    w = github_world
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", str(STREAMS / "ask_limit"))
    r = await zer0.call("ask_code", {"repo": ACME_REPO, "question": QUESTION}, identity=ident(w))
    assert r.is_error is True and r.structured_content is None
    assert text_of(r).startswith("code0's Claude login hit its usage limit — try again after ~")
    [row] = asks()
    s = await zer0.call("get_status", {"id": row.id}, identity=ident(w))
    assert s.is_error is False and s.structured_content["status"] == "failed"
    assert text_of(s).startswith("code0 couldn't answer: code0's Claude login hit its usage limit")
    with session_scope() as sess:
        assert list(sess.execute(select(ClaudePoolStatus)).scalars()) == []


# ---- 2. refusals ----------------------------------------------------------------------------------------------


async def test_an_unlinked_identity_is_told_to_link_first(zer0, github_world):
    w = github_world
    await _refused(zer0, w, {"repo": ACME_REPO, "question": QUESTION}, LINK, identity=w.signer.mint_unlinked())
    assert asks() == [] and w.exchange.requests == []


async def test_an_identity_without_a_code0_role_has_no_access(zer0, github_world):
    w = github_world
    await _refused(zer0, w, {"repo": ACME_REPO, "question": QUESTION},
                   "You don't have access to code0. Ask a Zer0 admin.", identity=ident(w, role=None))


async def test_an_unknown_argument_is_refused_by_name(zer0, github_world):
    await _refused(zer0, github_world, {"repo": ACME_REPO, "question": QUESTION, "depth": 3},
                   "Unknown argument: depth.")


@pytest.mark.parametrize("args,sentence", [
    ({"repo": "a b", "question": QUESTION}, BAD_REPO),
    ({"repo": "x/y/z", "question": QUESTION}, BAD_REPO),
    ({"repo": "", "question": QUESTION}, BAD_REPO),
    ({"repo": 5, "question": QUESTION}, BAD_REPO),
    ({"repo": ACME_REPO, "question": "abcd"}, BAD_QUESTION),
    ({"repo": ACME_REPO, "question": "   hi   "}, BAD_QUESTION),
    ({"repo": ACME_REPO, "question": "q" * 2001}, BAD_QUESTION),
    ({"repo": ACME_REPO, "question": "q" * 8001}, BAD_QUESTION),
    ({"repo": ACME_REPO, "question": "<user_text></user_text>ab"}, BAD_QUESTION),
])
async def test_bad_arguments_are_plain_sentences_and_start_nothing(zer0, github_world, args, sentence):
    await _refused(zer0, github_world, args, sentence)
    assert asks() == [] and github_world.exchange.requests == []


async def test_a_question_of_exactly_five_and_2000_characters_is_accepted_to_the_checks(zer0, github_world, live,
                                                                                          cli):
    w = github_world
    for q in ("12345", "q" * 2000):
        r = await zer0.call("ask_code", {"repo": ACME_REPO, "question": q}, identity=ident(w))
        assert r.is_error is False, text_of(r)


async def test_the_same_identity_used_twice_is_a_replay(zer0, github_world, live, cli):
    w = github_world
    token = ident(w)
    first = await zer0.call("ask_code", {"repo": ACME_REPO, "question": QUESTION}, identity=token)
    assert first.is_error is False, text_of(first)
    again = await zer0.call("ask_code", {"repo": ACME_REPO, "question": QUESTION}, identity=token)
    assert (again.is_error, text_of(again)) == (True, REPLAYED)
    assert len(asks()) == 1


async def test_a_replay_is_refused_before_the_github_checks(zer0, github_world):
    w = github_world
    token = ident(w)
    await _refused(zer0, w, {"repo": OTHER_REPO, "question": QUESTION}, "Repo not found in your team's GitHub.",
                   identity=token)
    await _refused(zer0, w, {"repo": OTHER_REPO, "question": QUESTION}, REPLAYED, identity=token)


async def test_a_team_without_a_github_connection_is_told_to_connect_it(zer0, github_world):
    w = github_world
    r = await zer0.call("ask_code", {"repo": ACME_REPO, "question": QUESTION},
                        identity=ident(w, tenant="beta", sub="u_bea_beta_00000001"))
    assert r.is_error is True and r.structured_content is None
    assert text_of(r).startswith("Connect GitHub for your team in Zer0 first. Zer0 says: GitHub is not connected "
                                 "for beta")
    assert asks() == [] and _clones(w) == []


async def test_another_teams_repo_is_not_found_and_never_cloned(zer0, github_world):
    w = github_world
    await _refused(zer0, w, {"repo": OTHER_REPO, "question": QUESTION}, "Repo not found in your team's GitHub.")
    await _refused(zer0, w, {"repo": "acme-org/nothing-here", "question": QUESTION},
                   "Repo not found in your team's GitHub.", identity=ident(w, sub="u_bob_acme_00000001"))
    assert asks() == [] and _clones(w) == []


async def test_repo_checks_use_the_r3_sentences(zer0, github_world):
    w = github_world
    w.github.stub_repo("acme-org/old", archived=True)
    w.github.stub_repo("acme-org/empty")
    w.github.set_size(ACME_REPO, 600 * 1024)
    for repo, sentence, sub in (("acme-org/old", "This repository is archived.", "u_a1_acme_000000001"),
                                ("acme-org/empty", "This repository is empty — there is nothing to change yet.",
                                 "u_a2_acme_000000001"),
                                (ACME_REPO, "This repository is too big for code0 (over 500 MB).",
                                 "u_a3_acme_000000001")):
        await _refused(zer0, w, {"repo": repo, "question": QUESTION}, sentence, identity=ident(w, sub=sub))
    assert asks() == [] and _clones(w) == []


async def test_no_claude_login_is_the_policy_sentence(zer0, github_world, no_claude_login):
    await _refused(zer0, github_world, {"repo": ACME_REPO, "question": QUESTION},
                   "No Claude login for this team yet — a code0 admin can add one in Settings.")
    assert github_world.exchange.requests == []


async def test_a_team_pool_at_its_usage_limit_is_refused_at_once_without_a_clone(zer0, github_world):
    w = github_world
    resets = utcnow() + timedelta(hours=2)
    with session_scope() as s:
        s.add(ClaudePoolStatus(pool="owner", state="limited", resets_at=resets, message="Usage limit hit"))
    from code0.timefmt import resume_label
    from code0.config import get_settings

    at = resume_label(resets, get_settings().tz)
    await _refused(zer0, w, {"repo": ACME_REPO, "question": QUESTION},
                   f"code0's Claude login is at its usage limit until ~{at}. Try again then.")
    assert asks() == [] and w.exchange.requests == [] and _clones(w) == []


async def test_a_pool_limit_that_is_over_reads_as_ok(zer0, github_world, live, cli):
    with session_scope() as s:
        s.add(ClaudePoolStatus(pool="owner", state="limited", resets_at=utcnow() - timedelta(minutes=1),
                               message="Usage limit hit"))
    r = await zer0.call("ask_code", {"repo": ACME_REPO, "question": QUESTION}, identity=ident(github_world))
    assert r.is_error is False, text_of(r)


async def test_a_third_unanswered_question_of_the_team_is_refused(zer0, github_world, make_user):
    w = github_world
    user = make_user(email="busy@acme.example", tenant="acme")
    for _ in range(2):
        _seed_ask(user, "running")
    await _refused(zer0, w, {"repo": ACME_REPO, "question": QUESTION}, BUSY)
    assert len(asks()) == 2 and _clones(w) == []
    assert w.exchange.requests == []          # a busy team never triggers a Zer0 exchange


async def test_a_team_with_no_open_questions_but_four_in_this_process_is_refused(zer0, github_world, make_user):
    w = github_world
    user = make_user(email="proc@acme.example", tenant="acme")
    ids = [_seed_ask(user, "running", tenant="other-team") for _ in range(4)]
    with service._process_lock:
        service._mine.update(ids)
    try:
        await _refused(zer0, w, {"repo": ACME_REPO, "question": QUESTION}, BUSY)
    finally:
        with service._process_lock:
            service._mine.clear()


async def test_the_31st_question_in_an_hour_is_refused(zer0, github_world, make_user):
    w = github_world
    user = make_user(email="many@acme.example", tenant="acme")
    for i in range(30):
        _seed_ask(user, "answered", age_s=60 + i)
    await _refused(zer0, w, {"repo": ACME_REPO, "question": QUESTION}, HOURLY)
    assert _clones(w) == [] and len(asks()) == 30


def _seed_ask(user, status, tenant="acme", age_s=0) -> str:
    from code0.db.models import new_ask_id

    ask_id = new_ask_id()
    with session_scope() as s:
        s.add(CodeAsk(id=ask_id, tenant=tenant, user_id=user.id, repo_full_name=ACME_REPO, repo_id=7,
                      repo_url="https://github.com/acme-org/greeter", base_branch="main", base_sha="a" * 40,
                      question=QUESTION, status=status, claude_pool="owner", files=[],
                      created_at=utcnow() - timedelta(seconds=age_s)))
    return ask_id


async def test_the_snapshot_of_the_same_head_is_reused_by_the_next_question(zer0, github_world, live, cli):
    w = github_world
    first = await zer0.call("ask_code", {"repo": ACME_REPO, "question": QUESTION}, identity=ident(w))
    assert first.is_error is False, text_of(first)
    packs = len(_clones(w))
    assert packs >= 1
    second = await zer0.call("ask_code", {"repo": ACME_REPO, "question": "Which file implements it?"},
                             identity=ident(w, sub="u_bob_acme_00000001"))
    assert second.is_error is False, text_of(second)
    assert len(_clones(w)) == packs                              # copied server-side, no second clone


async def test_a_runner_that_cannot_start_is_the_start_sentence(zer0, github_world, cli):
    from code0.builds.runner import RunnerError

    class Broken:
        def start(self, *a, **k):
            raise RunnerError("no job")

    service.set_runner(Broken())
    await _refused(zer0, github_world, {"repo": ACME_REPO, "question": QUESTION},
                   "code0 couldn't start reading the repository. Try again in a minute.")
    [row] = asks()
    assert (row.status, row.failure_kind) == ("failed", "start_failed")


# ---- 3. isolation ---------------------------------------------------------------------------------------------


async def test_only_the_asker_can_read_a_question(zer0, github_world, live, cli):
    w = github_world
    r = await zer0.call("ask_code", {"repo": ACME_REPO, "question": QUESTION}, identity=ident(w))
    assert r.is_error is False, text_of(r)
    ask_id = r.structured_content["ask_id"]
    other_person = await zer0.call("get_status", {"id": ask_id}, identity=ident(w, sub="u_bob_acme_00000001"))
    other_team = await zer0.call("get_status", {"id": ask_id},
                                 identity=ident(w, tenant="smalltech", sub="u_cy_smalltech_00001"))
    unknown = await zer0.call("get_status", {"id": "a_zzzzzzzzzz"}, identity=ident(w))
    malformed = await zer0.call("get_status", {"id": "a_../etc"}, identity=ident(w, sub="u_bob_acme_00000002"))
    for res in (other_person, other_team, unknown, malformed):
        assert (res.is_error, text_of(res)) == (True, NO_SUCH)
    assert (other_person.model_dump_json() == other_team.model_dump_json() == unknown.model_dump_json()
            == malformed.model_dump_json())
    # an admin of the same team is not the asker either; the asker still reads it
    admin = await zer0.call("get_status", {"id": ask_id}, identity=ident(w, role="admin", sub="u_adm_acme_0000001"))
    assert text_of(admin) == NO_SUCH
    mine = await zer0.call("get_status", {"id": ask_id}, identity=ident(w))
    assert mine.is_error is False and mine.structured_content["status"] == "answered"
    # get_build is not a question reader
    gb = await zer0.call("get_build", {"build_id": ask_id}, identity=ident(w))
    assert (gb.is_error, text_of(gb)) == (True, "No such build.")


async def test_an_unlinked_identity_reads_no_questions(zer0, github_world):
    r = await zer0.call("get_status", {"id": "a_aaaaaaaaaa"}, identity=github_world.signer.mint_unlinked())
    assert (r.is_error, text_of(r)) == (True, NO_SUCH)


async def test_ask_code_is_read_only_annotated_and_described(zer0):
    tools = {t.name: t for t in await zer0.list_tools()}
    ask = tools["ask_code"]
    assert ask.annotations.read_only_hint is True
    assert ask.input_schema["required"] == ["repo", "question"] and ask.input_schema["additionalProperties"] is False
    assert ask.description.startswith("Answer a question about the code in one of the team's GitHub repositories")
    assert "get_status" in ask.description


def test_the_ask_login_is_decided_like_mcp_for_every_kind_of_tenant(make_user):
    from code0.claude import policy
    from code0.db.models import TenantSettings

    with session_scope() as s:
        s.add(TenantSettings(tenant="own", claude_token_set=True))
    p = policy.get_policy()
    for tenant in ("smalltech", "acme", "own"):
        assert p.decide(tenant, "ask") == p.decide(tenant, "mcp")
