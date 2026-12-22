"""R4-D required tests 8 and 9 — ``POST /internal/asks/{id}/claim`` and ``…/answer`` (auth, one-time claims, the
body cap, answer hygiene at the route) and the sweep and prune of code questions. Real app over ASGI, real
Postgres; no worker."""

from __future__ import annotations

import logging
from datetime import timedelta

import pytest

from code0.asks import service
from code0.db.models import utcnow

from .conftest import get_ask


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def claim_url(ask_id: str) -> str:
    return f"/internal/asks/{ask_id}/claim"


def answer_url(ask_id: str) -> str:
    return f"/internal/asks/{ask_id}/answer"


EXEC = {"execution": "local:4242"}


# ---- claim ----------------------------------------------------------------------------------------------------


async def test_a_claim_answers_the_ask_the_claude_env_the_config_and_a_tree_grant(client, make_ask, monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat01-CLAIM-TEST-" + "Zz" * 12)
    from code0.config import reset_settings

    reset_settings()
    a = make_ask(tree=True)
    r = await client.post(claim_url(a.id), json=EXEC, headers=bearer(a.claim))
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == {"token", "ask", "claude_env", "config", "tree"}
    assert body["ask"] == {"id": a.id, "repo_full_name": "acme-org/greeter", "base_branch": "main",
                           "base_sha": "a" * 40, "question": "What does /api/greet return?"}
    assert body["claude_env"] == {"CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-CLAIM-TEST-" + "Zz" * 12}
    assert body["config"]["ask_model"] == "claude-sonnet-5-5" and body["config"]["ask_effort"] == "low"
    assert body["config"]["max_turns"] == 40 and body["config"]["session_timeout_s"] == 420
    assert body["config"]["internal_url"]
    tree = body["tree"]
    assert tree["url"].startswith("http") and f"asks/{a.id}/tree.tar.gz" in tree["url"] and tree["expires_at"]
    row = get_ask(a.id)
    assert row.status == "running" and row.started_at is not None and row.claim_hash is None
    from code0.tokens import hash_token

    assert row.token_hash == hash_token(body["token"]) and body["token"] != a.claim


async def test_a_claim_twice_is_403_the_second_time(client, make_ask):
    a = make_ask()
    first = await client.post(claim_url(a.id), json=EXEC, headers=bearer(a.claim))
    again = await client.post(claim_url(a.id), json=EXEC, headers=bearer(a.claim))
    assert first.status_code == 200
    assert again.status_code == 403 and again.json()["error"]["code"] == "forbidden"
    assert get_ask(a.id).status == "running"


async def test_a_claim_after_fifteen_minutes_is_403(client, make_ask):
    a = make_ask(claim_expires_at=utcnow() - timedelta(seconds=1))
    r = await client.post(claim_url(a.id), json=EXEC, headers=bearer(a.claim))
    assert r.status_code == 403
    assert get_ask(a.id).status == "queued"


async def test_the_claim_of_another_ask_a_wrong_code_and_a_bad_execution_are_403_and_leave_the_claim_alone(
        client, make_ask):
    a, b = make_ask(), make_ask()
    for code in (b.claim, "nope", a.token):
        r = await client.post(claim_url(a.id), json=EXEC, headers=bearer(code))
        assert r.status_code == 403 and r.json()["error"]["message"] == "Claim refused."
    r = await client.post(claim_url(a.id), json=EXEC)                       # no bearer at all
    assert r.status_code == 403
    r = await client.post(claim_url(a.id), json={"execution": "somewhere"}, headers=bearer(a.claim))
    assert r.status_code == 403
    r = await client.post(claim_url(a.id), json=None, headers=bearer(a.claim))
    assert r.status_code == 403
    r = await client.post(claim_url("a_zzzzzzzzzz"), json=EXEC, headers=bearer(a.claim))
    assert r.status_code == 403                                             # an unknown ask
    ok = await client.post(claim_url(a.id), json=EXEC, headers=bearer(a.claim))
    assert ok.status_code == 200                                           # still redeemable by its own worker


async def test_a_claim_names_the_execution_of_its_runner_ref(client, make_ask):
    a = make_ask(runner_ref="local:111")
    assert (await client.post(claim_url(a.id), json={"execution": "local:222"}, headers=bearer(a.claim))
            ).status_code == 403
    assert (await client.post(claim_url(a.id), json={"execution": "local:111"}, headers=bearer(a.claim))
            ).status_code == 200


async def test_a_claim_for_a_pool_without_a_login_fails_the_ask_with_the_auth_sentence_and_is_403(client, make_ask):
    a = make_ask(pool="tenant:acme")           # no stored login for acme
    r = await client.post(claim_url(a.id), json=EXEC, headers=bearer(a.claim))
    assert r.status_code == 403
    row = get_ask(a.id)
    assert row.status == "failed" and row.failure_kind == "auth" and row.error.startswith("Claude isn't signed in")
    assert row.finished_at is not None


async def test_an_unreadable_credential_store_is_503_and_the_claim_stays_redeemable(client, make_ask, monkeypatch):
    from code0.claude import credentials
    from code0.tenants.store import CredentialStoreError

    class Broken:
        def env_for_pool(self, pool):
            raise CredentialStoreError("store_down", "down")

    a = make_ask()
    with monkeypatch.context() as m:
        m.setattr(credentials, "get_credential_provider", lambda settings=None: Broken())
        r = await client.post(claim_url(a.id), json=EXEC, headers=bearer(a.claim))
    assert r.status_code == 503
    assert get_ask(a.id).status == "queued"
    ok = await client.post(claim_url(a.id), json=EXEC, headers=bearer(a.claim))
    assert ok.status_code == 200


# ---- answer ---------------------------------------------------------------------------------------------------


async def test_an_answer_is_stored_redacted_clipped_and_retires_the_token(client, make_ask):
    a = make_ask("running")
    ghs = "ghs_" + "A1b2C3d4E5f6G7h8I9j0K1l2"
    body = {"answer": f"It returns {ghs} and\tmore\x07 text. " + "y" * 4000,
            "files": [{"path": "greet/app.py", "line": 12}, {"path": "/etc/passwd", "line": 1},
                      {"path": "a/../b.py", "line": None}, {"path": "x\\y.py", "line": None},
                      {"path": "p" * 301, "line": None}, {"path": "ok.md", "line": 0}, {"path": "t/x.py", "line": "3"}]}
    r = await client.post(answer_url(a.id), json=body, headers=bearer(a.token))
    assert r.status_code == 200 and r.json() == {}
    row = get_ask(a.id)
    assert row.status == "answered" and len(row.answer) == service.ANSWER_MAX
    assert ghs not in row.answer and "[redacted]" in row.answer and "\x07" not in row.answer and "\t" not in row.answer
    assert row.files == [{"path": "greet/app.py", "line": 12}, {"path": "ok.md", "line": None},
                         {"path": "t/x.py", "line": None}]
    assert row.token_hash.startswith("retired:") and row.finished_at is not None and row.error is None
    again = await client.post(answer_url(a.id), json=body, headers=bearer(a.token))
    assert again.status_code == 409                                         # its own retired token: it ended


async def test_a_failure_is_stored_as_its_sentence(client, make_ask):
    cases = {"timeout": "code0 couldn't answer within 7 minutes. Ask a narrower question.",
             "too_big": "This repository is too big to read here.",
             "crashed": "code0 couldn't answer this time. Try again in a minute.",
             "internal": "code0 couldn't answer this time. Try again in a minute."}
    for kind, sentence in cases.items():
        a = make_ask("running")
        r = await client.post(answer_url(a.id), json={"failure_kind": kind}, headers=bearer(a.token))
        assert r.status_code == 200
        row = get_ask(a.id)
        assert (row.status, row.failure_kind, row.error, row.answer) == ("failed", kind, sentence, None)
    a = make_ask("running")
    soon = (utcnow() + timedelta(hours=2)).isoformat()
    await client.post(answer_url(a.id), json={"failure_kind": "usage_limit", "resets_at": soon},
                      headers=bearer(a.token))
    assert get_ask(a.id).error.startswith("code0's Claude login hit its usage limit — try again after ~")
    b = make_ask("running")
    await client.post(answer_url(b.id), json={"failure_kind": "usage_limit"}, headers=bearer(b.token))
    assert get_ask(b.id).error == "code0's Claude login hit its usage limit — try again later."
    c = make_ask("running")
    await client.post(answer_url(c.id), json={"failure_kind": "auth"}, headers=bearer(c.token))
    assert get_ask(c.id).error.startswith("Claude isn't signed in")


async def test_another_asks_token_a_wrong_token_and_no_token_are_401(client, make_ask):
    a, b = make_ask("running"), make_ask("running")
    for headers in (bearer(b.token), bearer("nope"), {}, bearer(a.claim)):
        r = await client.post(answer_url(a.id), json={"answer": "x" * 10, "files": []}, headers=headers)
        assert r.status_code == 401 and r.json()["error"]["code"] == "unauthenticated"
    r = await client.post(answer_url("a_zzzzzzzzzz"), json={"answer": "x" * 10}, headers=bearer(a.token))
    assert r.status_code == 401
    assert get_ask(a.id).status == "running"


async def test_an_answer_when_the_ask_is_not_running_is_409(client, make_ask):
    from code0.tokens import hash_token

    queued = make_ask("queued", token_hash=hash_token("tok"))
    r = await client.post(answer_url(queued.id), json={"answer": "x" * 10}, headers=bearer("tok"))
    assert r.status_code == 409 and get_ask(queued.id).status == "queued"
    failed = make_ask("failed", token_hash=hash_token("tok2"), failure_kind="deadline", error="x")
    r = await client.post(answer_url(failed.id), json={"answer": "x" * 10}, headers=bearer("tok2"))
    assert r.status_code == 409 and get_ask(failed.id).status == "failed"


async def test_a_body_over_256_kib_is_413(client, make_ask):
    a = make_ask("running")
    big = {"answer": "z" * (260 * 1024), "files": []}
    r = await client.post(answer_url(a.id), json=big, headers=bearer(a.token))
    assert r.status_code == 413 and r.json()["error"]["code"] == "payload_too_large"
    assert get_ask(a.id).status == "running"
    c = make_ask()
    r = await client.post(claim_url(c.id), content=b"{" + b" " * (260 * 1024) + b"}",
                          headers={**bearer(c.claim), "content-type": "application/json"})
    assert r.status_code == 413


@pytest.mark.parametrize("payload", [None, [], {}, {"answer": 5}, {"answer": "x" * 20_001},
                                     {"answer": "ok", "files": "no"}, {"answer": "ok", "files": [{}] * 21},
                                     {"failure_kind": "weird"}])
async def test_a_malformed_answer_is_422_and_changes_nothing(client, make_ask, payload):
    a = make_ask("running")
    r = await client.post(answer_url(a.id), json=payload, headers=bearer(a.token))
    assert r.status_code == 422, r.text
    assert get_ask(a.id).status == "running"


# ---- sweep and prune -----------------------------------------------------------------------------------------------


class RecordingRunner:
    def __init__(self):
        self.stopped: list[str] = []

    def stop(self, ref):
        self.stopped.append(ref)


def test_sweep_fails_questions_open_for_more_than_900_s_and_stops_their_execution(make_ask):
    runner = RecordingRunner()
    service.set_runner(runner)
    old_q = make_ask("queued", age_s=901, runner_ref="local:111")
    old_r = make_ask("running", age_s=2000, runner_ref="local:222")
    young = make_ask("queued", age_s=800, runner_ref="local:333")
    done = make_ask("answered", age_s=5000, answer="a")
    assert service.sweep() == 2
    for a in (old_q, old_r):
        row = get_ask(a.id)
        assert row.status == "failed" and row.failure_kind == "deadline"
        assert row.error == "code0 couldn't answer in time. Try again in a minute."
        assert row.claim_hash is None and (row.token_hash is None or row.token_hash.startswith("retired:"))
    assert sorted(runner.stopped) == ["local:111", "local:222"]
    assert get_ask(young.id).status == "queued" and get_ask(done.id).status == "answered"
    assert service.sweep() == 0 and len(runner.stopped) == 2


def test_prune_deletes_questions_older_than_24_hours_with_their_snapshots(make_ask):
    from code0.storage import get_storage
    from code0.storage.base import ask_tree_key

    storage = get_storage()
    old = make_ask("answered", age_s=24 * 3600 + 60, tree=True, answer="a")
    young = make_ask("answered", age_s=23 * 3600, tree=True, answer="a")
    assert service.prune() == 1
    assert get_ask(old.id) is None and not storage.exists(ask_tree_key(old.id))
    assert get_ask(young.id) is not None and storage.exists(ask_tree_key(young.id))
    assert service.prune() == 0


def test_the_tick_runs_the_sweep_and_the_hourly_prune(make_ask, monkeypatch):
    from code0.builds import tick

    service.set_runner(RecordingRunner())
    stuck = make_ask("queued", age_s=1000)
    gone = make_ask("answered", age_s=25 * 3600, answer="a")
    monkeypatch.setattr(tick, "_last_hourly", None)
    tick.run_tick(budget_s=5, wait_intake=False, hourly=True)
    assert get_ask(stuck.id).status == "failed" and get_ask(gone.id) is None


def test_a_runner_that_cannot_start_fails_the_question_with_the_start_sentence(make_ask, caplog):
    from code0.builds.runner import RunnerError

    class Broken:
        def start(self, *a, **k):
            raise RunnerError("no job")

    service.set_runner(Broken())
    a = make_ask("queued")
    from code0.errors import AppError

    with pytest.raises(AppError) as exc:
        service._start_worker(a.id, "code")
    assert exc.value.message == "code0 couldn't start reading the repository. Try again in a minute."
    row = get_ask(a.id)
    assert row.status == "failed" and row.failure_kind == "start_failed"
    assert row.error == exc.value.message


def test_redact_replaces_values_shapes_and_controls():
    token = "sk-ant-oat01-" + "a" * 30
    assert service.redact("x github_pat_11ABCDEFG0abcdefghij_klmnopqrstuvwxyz y", []) == "x [redacted] y"
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdefghij1234567890"
    text = (f"a {token} b ghp_{'x' * 22} c z0d_{'y' * 24} d {jwt} e -----BEGIN RSA PRIVATE KEY----- f "
            "secretvalue-1234567 short\x00\x01\r\nline")
    out = service.redact(text, ["secretvalue-1234567", "tiny"])
    assert out.count("[redacted]") == 6 and "tiny" not in text.replace("tiny", "") + "x"
    assert token not in out and jwt not in out and "secretvalue" not in out and "\x00" not in out
    assert out.endswith("short\nline")
    assert service.redact("keep short values", ["short"]) == "keep short values"      # < 16 chars: not a secret


def test_snapshots_in_progress_count_against_the_team_limit_and_the_hourly_limit_is_rechecked(make_ask, make_user):
    from code0.db.engine import session_scope
    from code0.errors import AppError

    with service._process_lock:
        service._snapshotting_by_tenant["acme"] = 2
    try:
        with session_scope() as s, pytest.raises(AppError) as exc:
            service._check_limits(s, "acme", utcnow())
        assert exc.value.message == service.BUSY
    finally:
        with service._process_lock:
            service._snapshotting_by_tenant.clear()
    user = make_user(email="hour@acme.example", tenant="acme")
    for _ in range(service.TENANT_HOURLY_MAX):
        make_ask("answered", user=user, age_s=30, answer="a")
    with session_scope() as s, pytest.raises(AppError) as exc:
        service._check_hourly(s, "acme", utcnow())
    assert exc.value.message == service.HOURLY


async def test_a_body_is_cut_off_while_streaming_not_read_whole(client, make_ask):
    a = make_ask("running")

    async def chunks():
        for _ in range(40):
            yield b"x" * 16384

    r = await client.post(answer_url(a.id), content=chunks(), headers=bearer(a.token))
    assert r.status_code == 413
