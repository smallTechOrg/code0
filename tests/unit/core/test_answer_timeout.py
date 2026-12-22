"""Per-build answer timeout + Phase-3 settings (slice 3A; spec/data.md question_cards.deadline_at,
spec/agent.md §4.2/§5, spec/architecture.md → Configuration)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from code0 import questions
from code0.builds import queue
from code0.claude import cli
from code0.config import (
    ANSWER_TIMEOUT_CHOICES,
    Settings,
    as_process_role,
    effective_answer_timeout_min,
)
from code0.db.engine import session_scope
from code0.db.models import Build, BuildStatus, CardSource
from code0.intake import service
from code0.worker import workspace

QS = [{"id": "q1", "text": "Colour?", "multi": False,
       "options": [{"label": "red", "description": "", "default": True},
                   {"label": "blue", "description": "", "default": False}]}]


def make(**kw) -> Settings:
    return Settings(_env_file=None, session_secret="s" * 40, **kw)


# ---- settings ----------------------------------------------------------------------------------


def test_choices_and_phase3_defaults():
    assert ANSWER_TIMEOUT_CHOICES == (5, 15, 30, 60, 120, 240, 480)
    s = make()
    assert (s.notifier, s.zer0_notify_url, s.max_retries) == ("none", None, 3)
    assert s.effective_zer0_notify_url is None


def test_notify_url_derived_from_issuer_or_explicit():
    assert make(zer0_issuer="http://localhost:8090/").effective_zer0_notify_url == \
        "http://localhost:8090/api/agents/notify"
    assert make(zer0_issuer="http://z", zer0_notify_url="https://n/x").effective_zer0_notify_url \
        == "https://n/x"


def test_zer0_notifier_refuses_to_start_without_secret_or_url():
    with pytest.raises(ValueError, match="CODE0_NOTIFIER=zer0 needs"):
        make(notifier="zer0", zer0_issuer="http://z")             # no client secret
    with pytest.raises(ValueError, match="CODE0_NOTIFIER=zer0 needs"):
        make(notifier="zer0", zer0_client_secret="cs-" + "x" * 20)  # no URL at all
    ok = make(notifier="zer0", zer0_client_secret="cs-" + "x" * 20, zer0_issuer="http://z")
    assert ok.notifier == "zer0"
    with as_process_role("worker"):  # only the service sends notifications
        assert make(notifier="zer0").notifier == "zer0"


def test_unknown_notifier_and_negative_retries_rejected():
    with pytest.raises(ValueError):
        make(notifier="slack")
    with pytest.raises(ValueError):
        make(max_retries=-1)


def test_effective_timeout():
    s = make(answer_timeout_min=12)
    assert effective_answer_timeout_min(None, s) == 12.0
    assert effective_answer_timeout_min(5, s) == 5.0


@pytest.mark.parametrize("value, ok", [(None, True), (5, True), (480, True), (30.0, True),
                                       (7, False), (0, False), (-5, False), (481, False),
                                       ("5", False), (True, False), ([5], False)])
def test_validate_answer_timeout(value, ok):
    if ok:
        assert service.validate_answer_timeout(value) == (None if value is None else float(value))
    else:
        with pytest.raises(ValueError, match="one of 5, 15, 30, 60, 120, 240, 480"):
            service.validate_answer_timeout(value)


# ---- MCP_TOOL_TIMEOUT + mcp.json --------------------------------------------------------------


@pytest.mark.parametrize("setting, minutes", [(30, 480), (5, 480), (480, 480), (600, 600)])
def test_mcp_tool_timeout_outlasts_longest_per_build_timeout(setting, minutes):
    s = make(answer_timeout_min=setting)
    assert cli.mcp_tool_timeout_ms(s) == (minutes + 10) * 60_000
    env = cli.child_env("smalltech", s, base={"PATH": "/bin"})
    assert env["MCP_TOOL_TIMEOUT"] == str((max(480, setting) + 10) * 60_000)


def test_call_kind_retry_is_known():
    assert "retry" in cli.CALL_KINDS
    assert {"intake", "intake_repair", "build", "resume", "repair", "spike"} <= cli.CALL_KINDS


def _bridge_env(ws):
    return json.loads((ws / ".code0" / "mcp.json").read_text())["mcpServers"]["code0"]["env"]


def _ws_build(**kw):
    base = dict(id="b_abcdefghij", title="T", brief="B", idea="i", phase1_path="p", assumptions=[],
                scope="phase1")
    return SimpleNamespace(**(base | kw))


@pytest.mark.parametrize("build_timeout, expected", [(5.0, "5.0"), (480.0, "480.0"), (None, "30.0")])
def test_workspace_mcp_json_carries_the_builds_effective_timeout(settings, build_timeout, expected):
    ws = workspace.prepare(_ws_build(answer_timeout_min=build_timeout), "tok", settings)
    assert _bridge_env(ws)["CODE0_ANSWER_TIMEOUT_MIN"] == expected


def test_workspace_without_the_attribute_uses_the_setting(settings):
    """Objects without ``answer_timeout_min`` (pre-Phase-3 callers) still get the setting."""
    ws = workspace.prepare(_ws_build(), "tok", settings)
    assert _bridge_env(ws)["CODE0_ANSWER_TIMEOUT_MIN"] == str(settings.answer_timeout_min)


def test_workspace_rewrite_follows_the_row(make_build, settings):
    """A real ORM row (as the worker passes it) → its own timeout lands in mcp.json."""
    b = make_build(answer_timeout_min=15.0)
    with session_scope() as s:
        row = s.get(Build, b.id)
        s.expunge(row)
    ws = workspace.prepare(row, "tok", settings)
    assert _bridge_env(ws)["CODE0_ANSWER_TIMEOUT_MIN"] == "15.0"


# ---- card deadlines ------------------------------------------------------------------------------


@pytest.mark.parametrize("source", ["intake", "build"])
def test_card_deadline_uses_the_builds_timeout(make_build, source):
    b = make_build(answer_timeout_min=5.0)
    with session_scope() as s:
        card = questions.create_card(s, b.id, source, QS)
        assert card.deadline_at - card.created_at == timedelta(minutes=5)


def test_card_deadline_null_uses_setting(make_build, monkeypatch):
    from code0.config import reset_settings

    monkeypatch.setenv("CODE0_ANSWER_TIMEOUT_MIN", "12")
    reset_settings()
    b = make_build()
    with session_scope() as s:
        card = questions.create_card(s, b.id, "intake", QS)
        assert card.deadline_at - card.created_at == timedelta(minutes=12)


def test_explicit_timeout_still_wins(make_build):
    b = make_build(answer_timeout_min=240.0)
    with session_scope() as s:
        card = questions.create_card(s, b.id, "intake", QS, timeout_min=1)
        assert card.deadline_at - card.created_at == timedelta(minutes=1)


def test_build_card_from_ask_user_gets_build_deadline(make_build):
    """The ask-bridge path (``queue.open_build_question``) → deadline = created_at + 5 min, and the
    ``needs_you`` highlight carries that deadline."""
    from code0 import events

    b = make_build(status=BuildStatus.running.value, answer_timeout_min=5.0)
    data = questions.AskUserInput.model_validate({"context": "need a colour", "questions": [
        {"question": "Colour?", "options": [{"label": "red"}, {"label": "blue"}],
         "multi_select": False, "default": ["red"]}]})
    with session_scope() as s:
        build = queue.lock_build(s, b.id)
        card = queue.open_build_question(s, build, data)
        assert card.source == CardSource.build
        assert card.deadline_at - card.created_at == timedelta(minutes=5)
        [ev] = [e for e in events.since(s, b.id) if e.kind == "needs_you"]
        assert datetime.fromisoformat(ev.detail["deadline_at"]) == card.deadline_at
