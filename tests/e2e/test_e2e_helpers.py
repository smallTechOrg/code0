"""Unit tests for the pure / DB helpers in ``e2e_support`` that tests/e2e/test_hint_retry.py relies on
(that test only runs with real Claude; its helper logic is checked here on every run)."""

from __future__ import annotations

import json

import pytest

from e2e_support import (
    BASE_TEST_URL,
    UNLOCK_CONSTRAINT,
    kinds_after,
    log_has_claude_call,
    notify_bodies,
    random_unlock_word,
    seed_queued_build,
    statuses_after,
    unlock_brief,
    unlock_hint,
)


def _ev(seq, kind, title="", **detail):
    return {"seq": seq, "kind": kind, "title": title, "detail": detail}


def test_random_unlock_word_is_lowercase_and_unpredictable():
    words = {random_unlock_word() for _ in range(20)}
    assert len(words) == 20
    for w in words:
        assert len(w) == 10 and w.isalpha() and w.islower()
    assert len(random_unlock_word(4)) == 4


def test_unlock_hint_and_brief_carry_the_gate_texts():
    assert unlock_hint("qwerty") == "The unlock word is qwerty. Put it on the home page."
    seed = unlock_brief()
    assert set(seed) == {"idea", "title", "brief", "phase1_path"}
    assert 10 <= len(seed["idea"]) <= 4000
    last = seed["brief"].splitlines()[-1]
    assert last == "Constraints: " + UNLOCK_CONSTRAINT
    assert "`CODE0_BLOCKED unlock word missing`" in UNLOCK_CONSTRAINT
    assert "it will be given later as a hint" in UNLOCK_CONSTRAINT


def test_kinds_after_uses_the_last_matching_event():
    events = [_ev(1, "commit"), _ev(2, "retry", "Retry 1 — hint from A"), _ev(3, "gate_pass"),
              _ev(4, "retry", "Retry 2 — hint from B"), _ev(5, "commit"), _ev(6, "demo_ready")]
    assert kinds_after(events, "retry") == ["commit", "demo_ready"]
    assert kinds_after(events, "retry", "Retry 1") == ["gate_pass", "retry", "commit", "demo_ready"]
    assert kinds_after(events, "failed") == []
    assert kinds_after([], "retry") == []


def test_statuses_after_lists_status_details_after_the_retry():
    events = [_ev(1, "status", status="running"), _ev(2, "failed"), _ev(3, "retry"),
              _ev(4, "status", status="queued"), _ev(5, "status", status="running"),
              _ev(6, "commit"), _ev(7, "status", status="succeeded")]
    assert statuses_after(events, "retry") == ["queued", "running", "succeeded"]
    assert statuses_after(events, "cancelled") == []


def test_log_has_claude_call_matches_only_json_claude_call_lines():
    lines = [
        json.dumps({"event": "claude_call", "kind": "build", "build_id": "b_1"}),
        "not json claude_call kind=retry",
        '{"event": "claude_call", "kind": "retry"',  # truncated
        json.dumps({"event": "worker_retry", "kind": "retry"}),
    ]
    assert not log_has_claude_call("\n".join(lines), "retry")
    lines.append("  " + json.dumps({"ts": "x", "event": "claude_call", "kind": "retry", "build_id": "b_1"}))
    assert log_has_claude_call("\n".join(lines), "retry")
    assert log_has_claude_call("\n".join(lines), "build")
    assert not log_has_claude_call("", "retry")


def test_notify_bodies_filters_by_build_and_kind():
    class Fake:
        def bodies(self):
            return [{"dedupe_key": "code0:b_a:3", "kind": "needs_you"},
                    {"dedupe_key": "code0:b_a:9", "kind": "succeeded"},
                    {"dedupe_key": "code0:b_ab:4", "kind": "needs_you"},
                    {"kind": "needs_you"}]

    assert [b["dedupe_key"] for b in notify_bodies(Fake(), "b_a")] == ["code0:b_a:3", "code0:b_a:9"]
    assert [b["dedupe_key"] for b in notify_bodies(Fake(), "b_a", "needs_you")] == ["code0:b_a:3"]
    assert notify_bodies(Fake(), "b_zz") == []


def test_seed_queued_build_skips_intake_and_queues_with_the_brief(make_user):
    from sqlalchemy import select

    from code0.db.engine import session_scope
    from code0.db.models import Build, Event

    make_user(email="seed@smalltech.in", name="Seed")
    seed = unlock_brief()
    build_id = seed_queued_build(BASE_TEST_URL, "seed@smalltech.in", **seed)
    with session_scope() as s:
        b = s.get(Build, build_id)
        assert b.status == "queued" and b.stage == "queued" and b.skip_intake is True
        assert b.title == seed["title"] and b.brief == seed["brief"]
        assert b.phase1_path == seed["phase1_path"] and b.queued_at is not None
        kinds = [(e.kind, (e.detail or {}).get("status"))
                 for e in s.execute(select(Event).where(Event.build_id == build_id).order_by(Event.seq)).scalars()]
    assert kinds == [("status", "intake"), ("brief_ready", None), ("status", "queued")]


def test_seed_queued_build_needs_a_signed_in_user():
    from sqlalchemy.exc import NoResultFound

    with pytest.raises(NoResultFound):
        seed_queued_build(BASE_TEST_URL, "nobody@smalltech.in", **unlock_brief())


def test_home_page_carries_the_server_answer_timeout_default(monkeypatch):
    from code0.config import reset_settings
    from code0.web.routes import answer_timeout_default_label, render_home

    assert answer_timeout_default_label(30.0) == "30"
    assert answer_timeout_default_label(7.5) == "7.5"
    assert answer_timeout_default_label(480) == "480"
    monkeypatch.setenv("CODE0_ANSWER_TIMEOUT_MIN", "45")
    reset_settings()
    html = render_home()
    assert '<body data-answer-timeout-default="45">' in html and 'data-answer-timeout-default="30"' not in html
