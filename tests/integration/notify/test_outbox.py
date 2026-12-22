"""The notifications outbox against the fake Zer0 notify endpoint (slice 3B gate):
real Postgres, real HTTP to 127.0.0.1, events written by the same code paths the service/worker use."""

from __future__ import annotations

import json
import logging
import threading
from datetime import UTC, timedelta

import pytest
from sqlalchemy import select, update

from code0 import events
from code0.builds import queue
from code0.db.engine import session_scope
from code0.db.models import (
    Build,
    BuildStatus,
    DemoStatus,
    EventKind,
    NotificationRow,
    Stage,
    utcnow,
)
from code0.logging import JsonFormatter
from code0.notify import outbox
from code0.notify.zer0 import basic_auth

PUBLIC = "https://code0.example.test"
TOKEN = "tok-" + "n" * 40
ASK = {"context": "Need to pick the storage for uploads",
       "questions": [{"question": "Where should uploaded files live?",
                      "options": [{"label": "Local disk", "description": "simple"},
                                  {"label": "SQLite blobs", "description": "one file"}],
                      "multi_select": False, "default": ["Local disk"]}]}


# ---- helpers -----------------------------------------------------------------------------------


@pytest.fixture
def running(make_build, make_user):
    def _make(notify: bool = True, email: str = "ana@smalltech.in", **fields):
        user = make_user(email=email)
        b = make_build(status=BuildStatus.running.value, user=user, notify=notify, title="Grocery list",
                       started_at=utcnow() - timedelta(minutes=72), stage=Stage.phase.value,
                       bridge_token_hash=queue.hash_token(TOKEN), **fields)
        return b, user

    return _make


def load(build_id) -> Build:
    with session_scope() as s:
        return s.get(Build, build_id)


def rows(build_id=None) -> list[NotificationRow]:
    with session_scope() as s:
        stmt = select(NotificationRow).order_by(NotificationRow.event_seq)
        if build_id:
            stmt = stmt.where(NotificationRow.build_id == build_id)
        out = list(s.execute(stmt).scalars())
        for r in out:
            s.expunge(r)
        return out


def ask(build_id: str):
    from code0 import questions

    with session_scope() as s:
        card = queue.open_build_question(s, queue.lock_build(s, build_id),
                                         questions.AskUserInput.model_validate(ASK))
        s.expunge(card)
        return card


def answer_all(build_id: str, user_id) -> None:
    from code0.db.models import CardStatus, QuestionCard

    with session_scope() as s:
        b = queue.lock_build(s, build_id)
        for card in s.execute(select(QuestionCard).where(QuestionCard.build_id == build_id,
                                                         QuestionCard.status == CardStatus.pending.value)
                              ).scalars():
            queue.answer_card(s, b, card, answers=None, let_code0_decide=True, user_id=user_id,
                              user_name="Ana")


def succeed(build_id: str) -> None:
    """The worker's success transition (worker/session.py ``_succeed``): demo_ready, status, done."""
    with session_scope() as s:
        b = queue.lock_build(s, build_id)
        b.demo_status = DemoStatus.ready.value
        b.finished_at = utcnow()
        b.stage = Stage.done.value
        queue.retire_token(b)
        url = f"/apps/{build_id}/"
        events.append(s, build_id, EventKind.demo_ready, "Demo ready", {"url": url})
        queue.set_status(s, b, BuildStatus.succeeded)
        events.append(s, build_id, EventKind.done, "Done", {"stage": Stage.done.value, "url": url})


def fail(build_id: str, reason: str = "The checks kept failing after 3 tries.") -> None:
    with session_scope() as s:
        queue.finish(s, queue.lock_build(s, build_id), BuildStatus.failed,
                     failure_kind="agent_blocked", reason=reason)


def make_due() -> None:
    with session_scope() as s:
        s.execute(update(NotificationRow).values(next_attempt_at=utcnow() - timedelta(seconds=1)))


# ---- triggers: one POST per needs_you / succeeded / failed -------------------------------------


def test_needs_you_sends_one_contract_post(zer0_notify, running):
    b, user = running()
    card = ask(b.id)
    assert outbox.sweep() == 1
    [req] = zer0_notify.requests
    assert req["headers"]["Authorization"] == basic_auth("code0", zer0_notify.client_secret)
    assert req["basic"] == ("code0", zer0_notify.client_secret)
    seq = load(b.id).last_seq
    assert req["body"] == {
        "v": 1, "agent": "code0", "tenant": "smalltech", "recipient_sub": user.sub,
        "kind": "needs_you", "title": "code0 needs you: Grocery list",
        "text": "Need to pick the storage for uploads\nQuestions: Where should uploaded files live?\n"
                "If nobody answers in time, code0 uses the suggested answers.",
        "url": f"{PUBLIC}/b/{b.id}", "demo_url": None,
        "deadline_at": card.deadline_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "dedupe_key": f"code0:{b.id}:{seq}", "ref": b.id,
    }
    [row] = rows(b.id)
    assert (row.kind, row.status, row.attempts, row.event_seq, row.recipient_sub, row.sent_at is not None) \
        == ("needs_you", "sent", 1, seq, user.sub, True)
    assert outbox.sweep() == 0 and len(zer0_notify.requests) == 1


def test_success_sends_exactly_one_succeeded(zer0_notify, running):
    b, user = running()
    succeed(b.id)          # writes demo_ready + status(succeeded) + done
    assert outbox.sweep() == 1
    [body] = zer0_notify.bodies()
    assert body["kind"] == "succeeded" and body["title"] == "Ready: Grocery list"
    demos = "http://127.0.0.1:8002"   # Phase 5: the demo lives on the demos origin, not under PUBLIC
    assert body["demo_url"] == f"{demos}/apps/{b.id}/" and body["deadline_at"] is None
    assert body["text"].startswith("Your build is done after 1h 12m. Open the demo: ")
    assert body["text"].endswith(f"{demos}/apps/{b.id}/")
    assert body["recipient_sub"] == user.sub
    assert [r.kind for r in rows(b.id)] == ["succeeded"]
    assert outbox.sweep() == 0 and len(zer0_notify.requests) == 1


def test_failure_sends_exactly_one_failed(zer0_notify, running):
    b, _ = running()
    fail(b.id, "The checks kept failing after 3 tries.")
    assert outbox.sweep() == 1
    [body] = zer0_notify.bodies()
    assert body["kind"] == "failed" and body["title"] == "Failed: Grocery list"
    assert body["text"] == ("The checks kept failing after 3 tries.\n"
                            "You can give a hint and retry on the build page.")
    assert body["demo_url"] is None
    assert [r.kind for r in rows(b.id)] == ["failed"]


def test_full_life_needs_you_then_success(zer0_notify, running):
    """Multi-interaction: question → answered (no notification) → success: two POSTs in order."""
    b, user = running()
    ask(b.id)
    outbox.sweep()
    answer_all(b.id, user.id)   # answered/assumed + status(running): no trigger
    succeed(b.id)
    outbox.sweep()
    assert [x["kind"] for x in zer0_notify.bodies()] == ["needs_you", "succeeded"]
    assert len({x["dedupe_key"] for x in zer0_notify.bodies()}) == 2


def test_cancel_does_not_notify(zer0_notify, running):
    b, _ = running()
    with session_scope() as s:
        queue.finish(s, queue.lock_build(s, b.id), BuildStatus.cancelled, by_name="Ana")
    assert outbox.sweep() == 0 and zer0_notify.requests == [] and rows() == []


# ---- opt-in --------------------------------------------------------------------------------------


def test_notify_false_sends_nothing(zer0_notify, running):
    b, _ = running(notify=False)
    ask(b.id)
    fail(b.id)
    assert outbox.sweep() == 0
    assert zer0_notify.requests == [] and rows() == []


async def test_toggle_on_later_skips_earlier_events_but_sends_the_next(zer0_notify, running, client,
                                                                       make_user):
    from code0.auth.sessions import create_session

    b, user = running(notify=False)
    ask(b.id)                          # before the switch: never notifies
    outbox.sweep()
    with session_scope() as s:
        cookie, sess = create_session(s, user.id, "editor")
    r = await client.post(f"/api/builds/{b.id}/notify", json={"enabled": True},
                          headers={"Cookie": f"code0_session={cookie}", "X-CSRF-Token": sess.csrf_token})
    assert r.status_code == 200 and r.json() == {"notify": True}
    row = load(b.id)
    assert row.notify and row.notify_cursor == row.last_seq
    assert outbox.sweep() == 0 and zer0_notify.requests == []
    fail(b.id)
    assert outbox.sweep() == 1
    assert [x["kind"] for x in zer0_notify.bodies()] == ["failed"]


def test_switching_off_skips_pending_rows(zer0_notify, running):
    b, _ = running()
    zer0_notify.script([(503, {})])
    ask(b.id)
    outbox.sweep()                     # first try fails transiently → still pending
    with session_scope() as s:
        s.execute(update(Build).where(Build.id == b.id).values(notify=False))
    make_due()
    assert outbox.sweep() == 0
    [row] = rows(b.id)
    assert (row.status, row.last_error) == ("skipped", "notify_off")
    assert len(zer0_notify.requests) == 1


# ---- delivery outcomes ---------------------------------------------------------------------------


def test_503_then_202_is_sent_after_a_retry(zer0_notify, running):
    b, _ = running()
    zer0_notify.script([(503, {"error": "busy"})])
    ask(b.id)
    before = utcnow()
    assert outbox.sweep() == 0
    [row] = rows(b.id)
    assert (row.status, row.attempts, row.last_error) == ("pending", 1, "http_503")
    assert timedelta(seconds=29) <= row.next_attempt_at - before <= timedelta(seconds=35)
    assert outbox.sweep() == 0 and len(zer0_notify.requests) == 1   # not due yet
    make_due()
    assert outbox.sweep() == 1
    [row] = rows(b.id)
    assert (row.status, row.attempts, row.last_error) == ("sent", 2, None)
    assert len(zer0_notify.requests) == 2
    assert zer0_notify.requests[0]["body"]["dedupe_key"] == zer0_notify.requests[1]["body"]["dedupe_key"]


def test_delivered_false_is_failed_and_not_retried(zer0_notify, running):
    b, _ = running()
    zer0_notify.script([(200, {"delivered": False, "reason": "no_slack_link"})])
    ask(b.id)
    assert outbox.sweep() == 0
    [row] = rows(b.id)
    assert (row.status, row.attempts, row.last_error) == ("failed", 1, "no_slack_link")
    make_due()
    assert outbox.sweep() == 0 and len(zer0_notify.requests) == 1


def test_five_transient_failures_end_failed(zer0_notify, running):
    b, _ = running()
    zer0_notify.script([(503, {})] * 5)
    ask(b.id)
    for _ in range(6):
        outbox.sweep()
        make_due()
    [row] = rows(b.id)
    assert (row.status, row.attempts, row.last_error) == ("failed", 5, "http_503")
    assert len(zer0_notify.requests) == 5


def test_notifier_none_records_skipped(use_notifier, running):
    use_notifier("none")
    b, _ = running()
    ask(b.id)
    assert outbox.sweep() == 0
    [row] = rows(b.id)
    assert (row.status, row.attempts) == ("skipped", 0)


def test_log_notifier_marks_sent_and_logs_one_line(use_notifier, running, caplog):
    use_notifier("log")
    caplog.set_level(logging.INFO, logger="code0.notify")
    b, _ = running()
    fail(b.id)
    assert outbox.sweep() == 1
    assert rows(b.id)[0].status == "sent"
    lines = [r for r in caplog.records if r.getMessage() == "notify"]
    assert len(lines) == 1 and lines[0].kind == "failed" and lines[0].notifier == "log"


# ---- idempotency ---------------------------------------------------------------------------------


def test_sweep_twice_sends_once(zer0_notify, running):
    b, _ = running()
    ask(b.id)
    outbox.enqueue_new()
    outbox.enqueue_new()
    assert len(rows(b.id)) == 1
    assert outbox.sweep() + outbox.sweep() == 1
    assert len(zer0_notify.requests) == 1


def test_unique_build_event_seq_holds_if_the_cursor_is_rewound(zer0_notify, running):
    b, _ = running()
    ask(b.id)
    outbox.sweep()
    with session_scope() as s:   # simulate a second process that read an old cursor
        s.execute(update(Build).where(Build.id == b.id).values(notify_cursor=0))
    outbox.sweep()
    assert len(rows(b.id)) == 1 and len(zer0_notify.requests) == 1


def test_concurrent_sweeps_send_each_once(zer0_notify, running):
    builds = [running(email=f"p{i}@smalltech.in")[0] for i in range(3)]
    for b in builds:
        ask(b.id)
    zer0_notify.delay_s = 0.2            # keep the sends overlapping
    barrier = threading.Barrier(4)
    errors: list[BaseException] = []

    def run():
        try:
            barrier.wait()
            outbox.sweep()
        except BaseException as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=run) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert errors == []
    keys = [x["dedupe_key"] for x in zer0_notify.bodies()]
    assert sorted(keys) == sorted(set(keys)) and len(keys) == 3
    assert all(r.status == "sent" and r.attempts == 1 for r in rows())


# ---- secrets -------------------------------------------------------------------------------------


def test_no_token_or_secret_in_logs(zer0_notify, running, caplog, monkeypatch):
    caplog.set_level(logging.DEBUG)
    b, _ = running()
    ask(b.id)
    zer0_notify.script([(503, {})])
    outbox.sweep()
    make_due()
    outbox.sweep()
    fail(b.id)
    outbox.sweep()
    # a misconfigured secret (401) is logged at ERROR — still without the secret
    from code0.config import reset_settings
    from code0.notify.base import reset_notifier

    wrong = "another-secret-" + "q" * 24
    monkeypatch.setenv("CODE0_ZER0_CLIENT_SECRET", wrong)
    reset_settings()
    reset_notifier()
    succeed_b, _ = running(email="z@smalltech.in")
    fail(succeed_b.id)
    outbox.sweep()
    assert len(zer0_notify.requests) == 4
    formatted = "\n".join(JsonFormatter().format(r) for r in caplog.records)
    assert any(json.loads(line)["event"] == "notify_unauthorized" for line in formatted.splitlines())
    for secret in (zer0_notify.client_secret, wrong, TOKEN,
                   basic_auth("code0", zer0_notify.client_secret).split()[1],
                   basic_auth("code0", wrong).split()[1]):
        assert secret not in formatted and secret not in caplog.text
    for r in rows():
        assert r.last_error is None or len(r.last_error) <= 60


# ---- F1: one row whose message can't be built never blocks the others -------------------------------


def test_compose_error_fails_that_row_and_the_sweep_goes_on(zer0_notify, running, monkeypatch, caplog):
    from sqlalchemy import text

    caplog.set_level(logging.DEBUG)
    bad, _ = running(email="bad@smalltech.in")
    good, good_user = running(email="good@smalltech.in")
    fail(bad.id)
    fail(good.id)
    real = outbox.compose

    def compose(s, row, build):
        if build.id == bad.id:
            s.execute(text("SELECT 1/0"))     # a real SQL error: the transaction must survive it
        return real(s, row, build)

    monkeypatch.setattr(outbox, "compose", compose)
    outbox.enqueue_new()
    with session_scope() as s:   # the bad row is the oldest due one: it is claimed first
        s.execute(update(NotificationRow).where(NotificationRow.build_id == bad.id)
                  .values(next_attempt_at=utcnow() - timedelta(minutes=5)))
    assert outbox.sweep() == 1
    [body] = zer0_notify.bodies()
    assert body["recipient_sub"] == good_user.sub and body["kind"] == "failed"
    [bad_row] = rows(bad.id)
    [good_row] = rows(good.id)
    assert (bad_row.status, bad_row.last_error) == ("failed", "compose_error")
    assert good_row.status == "sent"
    assert outbox.sweep() == 0 and len(zer0_notify.requests) == 1   # not retried
    msgs = [r.getMessage() for r in caplog.records]
    assert "notify_compose_error" in msgs
    assert zer0_notify.client_secret not in caplog.text and "1/0" not in caplog.text


# ---- F3: sweep(build_id=…) sends the calling build's rows first ------------------------------------


def test_sweep_with_build_id_sends_that_build_first(zer0_notify, running):
    others = [running(email=f"o{i}@smalltech.in")[0] for i in range(3)]
    mine, me = running(email="me@smalltech.in")
    for b in others:
        fail(b.id)
    outbox.enqueue_new()
    with session_scope() as s:   # the others are older and due
        s.execute(update(NotificationRow).values(next_attempt_at=utcnow() - timedelta(minutes=5)))
    fail(mine.id)
    assert outbox.sweep(limit=1, budget_s=5, build_id=mine.id) >= 1
    first = zer0_notify.bodies()[0]
    assert first["recipient_sub"] == me.sub
    assert [r.status for r in rows(mine.id)] == ["sent"]
