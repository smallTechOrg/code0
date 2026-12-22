import json
from pathlib import Path

import pytest

from code0.intake.schema import (
    BriefReply,
    IntakeParseError,
    QuestionsReply,
    extract_json_object,
    parse_intake_reply,
)

SPIKE = Path(__file__).resolve().parents[2] / "fixtures" / "intake" / "spike_round.json"


def questions(**over):
    d = {"kind": "questions", "round": 1, "ack": "Love it.", "questions": [
        {"id": "q1", "text": "Who adds items?", "multi": True, "options": [
            {"label": "Anyone", "description": "all flatmates", "default": True},
            {"label": "Owner", "description": "one person", "default": False}]},
        {"id": "q2", "text": "Mark bought?", "multi": False, "options": [
            {"label": "Tick", "description": "check box", "default": True},
            {"label": "Delete", "description": "remove it", "default": False}]}]}
    d.update(over)
    return d


def test_real_spike_round_parses():
    envelope = json.loads(SPIKE.read_text())
    reply = parse_intake_reply(envelope["result"], expected_round=1)
    assert isinstance(reply, QuestionsReply) and 2 <= len(reply.questions) <= 4
    assert all(len(q.options) >= 2 and any(o.default for o in q.options) for q in reply.questions)


def test_questions_reply_and_card_shape():
    reply = parse_intake_reply(json.dumps(questions()), expected_round=1)
    assert reply.card_questions()[1] == {"id": "q2", "text": "Mark bought?", "multi": False,
                                         "options": [{"label": "Tick", "description": "check box", "default": True},
                                                     {"label": "Delete", "description": "remove it", "default": False}]}


def test_brief_reply_in_code_fence():
    text = '```json\n{"kind":"brief","title":"FlatList","brief":"# What","phase1_path":"add item","assumptions":["x"]}\n```'
    reply = parse_intake_reply(text)
    assert isinstance(reply, BriefReply) and reply.assumptions == ["x"]


def test_prose_around_one_object_tolerated():
    assert extract_json_object('Here you go: {"a": 1} hope that helps') == {"a": 1}


@pytest.mark.parametrize("text, fragment", [
    ("", "empty"),
    ("no json", "exactly one"),
    ('{"a":1} {"b":2}', "exactly one"),
    ("[1,2]", "JSON object"),
])
def test_extract_errors(text, fragment):
    with pytest.raises(IntakeParseError, match=fragment):
        extract_json_object(text)


@pytest.mark.parametrize("data, fragment", [
    (questions(round=2), "round"),
    (questions(questions=questions()["questions"][:1]), "questions"),
    ({**questions(), "kind": "other"}, "kind"),
    (questions(questions=[{**questions()["questions"][0], "options": [
        {"label": "A", "description": "", "default": False},
        {"label": "B", "description": "", "default": False}]}, questions()["questions"][1]]), "default"),
    (questions(questions=[questions()["questions"][0], {**questions()["questions"][1], "id": "q1"}]), "unique"),
    ({"kind": "brief", "title": "x" * 61, "brief": "b", "phase1_path": "p"}, "title"),
])
def test_schema_errors_are_explained(data, fragment):
    with pytest.raises(IntakeParseError, match=fragment):
        parse_intake_reply(json.dumps(data), expected_round=1)
