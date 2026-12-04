"""Pure intake rules: transcript, round plan, reply checks, next action, prompts, error wording."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from code0.claude import cli
from code0.config import get_settings, reset_settings
from code0.intake import service
from code0.intake.schema import (
    MUST_BRIEF_DECIDE,
    MUST_BRIEF_LAST,
    TRANSCRIPT_NONE,
    TRANSCRIPT_SKIPPED,
    BriefReply,
    IntakeParseError,
    QuestionsReply,
    parse_intake_reply,
)

FIX = Path(__file__).resolve().parents[2] / "fixtures" / "intake"
NOW = datetime(2026, 12, 4, 10, 0, tzinfo=UTC)


def settings(monkeypatch, lo=3, hi=6):
    monkeypatch.setenv("CODE0_INTAKE_MIN_ROUNDS", str(lo))
    monkeypatch.setenv("CODE0_INTAKE_MAX_ROUNDS", str(hi))
    reset_settings()
    return get_settings()


def fixture_text(name: str) -> str:
    return json.dumps(json.loads((FIX / name).read_text()))


def card(status="answered", round=1, consumed=None, error=None, deadline=NOW, source="intake",
         answers=None):
    qs = [{"id": "q1", "text": "Who books?", "multi": True, "options": [
        {"label": "Anyone", "description": "", "default": True},
        {"label": "Admins", "description": "", "default": False}]},
          {"id": "q2", "text": "Slot length?", "multi": False, "options": [
        {"label": "30 min", "description": "", "default": True},
        {"label": "1 hour", "description": "", "default": False}]}]
    return SimpleNamespace(source=source, status=status, round=round, questions=qs,
                           answers=answers, consumed_at=consumed, error=error, deadline_at=deadline)


# ---- transcript ---------------------------------------------------------------------------------


def test_transcript_lines_with_other_and_assumed():
    c1 = card(answers=[{"question_id": "q1", "selected": ["Anyone", "Admins"], "other": "guests too",
                        "assumed": False},
                       {"question_id": "q2", "selected": ["30 min"], "other": None, "assumed": True}])
    text = service.transcript([c1, card(status="pending", round=2)])
    assert text.splitlines() == [
        "Round 1 — Q: Who books? → A: Anyone, Admins; Other: guests too",
        "Round 1 — Q: Slot length? → A: 30 min [assumed default]",
    ]


def test_transcript_empty_is_none_yet():
    assert service.transcript([]) == TRANSCRIPT_NONE
    assert service.transcript([card(status="error")]) == TRANSCRIPT_NONE


# ---- round plan ----------------------------------------------------------------------------------


def test_plan_bounds(monkeypatch):
    s = settings(monkeypatch, 3, 6)
    assert service.plan_round(0, False, s) == service.RoundPlan(1, False, False)
    assert service.plan_round(3, False, s) == service.RoundPlan(4, False, True)
    assert service.plan_round(5, False, s) == service.RoundPlan(6, True, True)   # last allowed
    assert service.plan_round(0, True, s) == service.RoundPlan(1, True, True)    # just build it


def test_last_round_prompt_says_brief_now(monkeypatch):
    s = settings(monkeypatch, 1, 2)
    plan = service.plan_round(1, False, s)
    text = service.render_prompt("a booking page", [], plan, s)
    assert plan.round == 2 and MUST_BRIEF_LAST in text and MUST_BRIEF_DECIDE not in text
    assert "This is round 2" in text


def test_skip_prompt_uses_skipped_transcript(monkeypatch):
    s = settings(monkeypatch)
    plan = service.plan_round(0, True, s)
    text = service.render_prompt("a todo list app", [card()], plan, s, skip_intake=True)
    assert TRANSCRIPT_SKIPPED in text and MUST_BRIEF_LAST in text and "Who books?" not in text


def test_prompt_contains_idea_and_prior_answers(monkeypatch):
    s = settings(monkeypatch)
    c1 = card(answers=[{"question_id": "q1", "selected": ["Admins"], "other": None, "assumed": False},
                       {"question_id": "q2", "selected": ["1 hour"], "other": None, "assumed": False}])
    text = service.render_prompt("a booking page for our meeting rooms", [c1],
                                 service.plan_round(1, False, s), s)
    assert "a booking page for our meeting rooms" in text
    assert "Round 1 — Q: Who books? → A: Admins" in text and "Slot length? → A: 1 hour" in text
    assert "{{" not in text


# ---- reply checks -----------------------------------------------------------------------------------


def test_spike_round_passes_round_rules(monkeypatch):
    s = settings(monkeypatch)
    text = json.loads((FIX / "spike_round.json").read_text())["result"]
    reply = service.check_reply(text, service.plan_round(0, False, s), s)
    assert isinstance(reply, QuestionsReply) and len(reply.questions) == 4


def test_overlong_ack_fixture_is_rejected_with_reason(monkeypatch):
    s = settings(monkeypatch)
    with pytest.raises(IntakeParseError) as e:
        service.check_reply(fixture_text("overlong_ack_round.json"), service.plan_round(0, False, s), s)
    assert "ack" in e.value.message and "200" in e.value.message


def test_questions_on_last_round_rejected(monkeypatch):
    s = settings(monkeypatch, 1, 2)
    text = fixture_text("e2e/round_2.json")
    with pytest.raises(IntakeParseError, match="last allowed round"):
        service.check_reply(text, service.plan_round(1, False, s), s)


def test_brief_before_min_rounds_rejected_then_allowed(monkeypatch):
    s = settings(monkeypatch, 2, 6)
    text = fixture_text("e2e/brief.json")
    with pytest.raises(IntakeParseError, match="At least 2 question rounds"):
        service.check_reply(text, service.plan_round(1, False, s), s)
    assert isinstance(service.check_reply(text, service.plan_round(2, False, s), s), BriefReply)


def test_wrong_round_number_rejected(monkeypatch):
    s = settings(monkeypatch)
    with pytest.raises(IntakeParseError, match='"round" must be 2'):
        service.check_reply(fixture_text("e2e/round_1.json"), service.plan_round(1, False, s), s)


def test_stack_question_rejected(monkeypatch):
    s = settings(monkeypatch)
    data = json.loads(fixture_text("e2e/round_1.json"))
    data["questions"][1]["text"] = "Which framework should the app use?"
    with pytest.raises(IntakeParseError, match="tech stack"):
        service.check_reply(json.dumps(data), service.plan_round(0, False, s), s)


def test_not_json_rejected():
    with pytest.raises(IntakeParseError):
        parse_intake_reply(json.loads((FIX / "not_json.json").read_text())["_result_text"])


def test_repair_prompt_has_error_reply_and_original():
    text = service.render_repair("ORIGINAL PROMPT This is round 3", "{bad", "ack: too long")
    assert "ack: too long" in text and "{bad" in text and "ORIGINAL PROMPT This is round 3" in text
    assert "ONLY one JSON object" in text
    long = service.render_repair("p", "x" * 20000, "e")
    assert len(long) < 9000


# ---- next action --------------------------------------------------------------------------------


@pytest.mark.parametrize("cards,expected", [
    ([], "round"),
    ([card(status="pending")], None),
    ([card(consumed=NOW), card(status="pending", round=2)], None),
    ([card()], "round"),
    ([card(status="assumed")], "round"),
    ([card(consumed=NOW)], None),
    ([card(status="error", error="code0 couldn't prepare the next questions: x")], "retry_error"),
    ([card(status="error", error=service.LIMIT_PREFIX + ", intake continues ~10:30",
           deadline=NOW + timedelta(minutes=5))], "retry_error"),
    ([card(status="error", error=service.LIMIT_PREFIX + ", intake continues ~09:30",
           deadline=NOW - timedelta(minutes=5))], "round"),
    ([card(status="cancelled")], None),
    ([card(source="build", status="pending")], "round"),   # build cards don't block intake
])
def test_next_action(cards, expected):
    assert service.next_action(cards, NOW) == expected


# ---- wording ----------------------------------------------------------------------------------------


def test_limit_message_in_zone():
    msg = service.limit_message(datetime(2026, 12, 4, 9, 30, tzinfo=UTC), "Asia/Kolkata")
    assert msg == "Claude is at its usage limit, intake continues ~15:00"


def _res(error, text="", stderr=""):
    return cli.JsonResult(ok=False, envelope=None, result_text=text, is_error=True, exit_code=1,
                          stderr_tail=stderr, duration_ms=1, error=error)


def test_cli_failure_reasons():
    assert "couldn't find the Claude CLI" in service.cli_failure_reason(_res("cli_missing"))
    assert "too long" in service.cli_failure_reason(_res("timeout"))
    assert "isn't signed in" in service.cli_failure_reason(
        _res("exit", stderr="Invalid API key · Please run /login"))
    assert "busy" in service.cli_failure_reason(_res("is_error", text="API Error: 529 overloaded"))
    assert service.cli_failure_reason(_res("bad_envelope")) == "Claude returned an error."


def test_limit_detected_from_envelope_and_stderr():
    env = json.loads((FIX / "limit_reply.json").read_text())["_envelope"]
    res = cli.JsonResult(ok=False, envelope=env, result_text=env["result"], is_error=True,
                         exit_code=0, stderr_tail="", duration_ms=1, error="is_error")
    sig = service._limit_of(res)
    assert sig is not None and sig.kind == "limit" and sig.resets_at == datetime.fromtimestamp(
        4102444800, UTC)
    sig2 = service._limit_of(_res("exit", stderr="You've hit your limit · resets 3pm (Europe/London)"))
    assert sig2 is not None and sig2.shape == 3
    assert service._limit_of(_res("exit", stderr="API Error: 529 overloaded")) is None
