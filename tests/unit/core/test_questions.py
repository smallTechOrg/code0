import pytest
from pydantic import ValidationError

from code0 import questions as qmod
from code0.db.engine import session_scope
from code0.db.models import CardStatus, QuestionCard
from code0.errors import AppError

QS = [
    {"id": "q1", "text": "Who uses the list?", "multi": True, "options": [
        {"label": "Everyone in the flat", "description": "shared", "default": True},
        {"label": "Just me", "description": "solo", "default": False}]},
    {"id": "q2", "text": "Sort items by?", "multi": False, "options": [
        {"label": "Aisle", "description": "", "default": False},
        {"label": "Added time", "description": "", "default": True}]},
]


def test_default_answers_pick_marked_defaults():
    assert qmod.default_answers(QS) == [
        {"question_id": "q1", "selected": ["Everyone in the flat"], "other": None, "assumed": True},
        {"question_id": "q2", "selected": ["Added time"], "other": None, "assumed": True},
    ]


def test_default_answers_fall_back_to_first_option():
    q = [{"id": "q1", "text": "t", "multi": True, "options": [
        {"label": "A", "description": ""}, {"label": "B", "description": ""}]}]
    assert qmod.default_answers(q)[0]["selected"] == ["A"]


def test_validate_answers_happy_and_other():
    got = qmod.validate_answers(QS, [
        {"question_id": "q2", "selected": ["Aisle"]},
        {"question_id": "q1", "selected": [], "other": "  my partner  "},
    ])
    assert got == [
        {"question_id": "q1", "selected": [], "other": "my partner", "assumed": False},
        {"question_id": "q2", "selected": ["Aisle"], "other": None, "assumed": False},
    ]


@pytest.mark.parametrize("answers, fragment", [
    ([{"question_id": "q1", "selected": ["Nope"]}, {"question_id": "q2", "selected": ["Aisle"]}], "Unknown option"),
    ([{"question_id": "q1", "selected": ["Just me"]}], "missing"),
    ([{"question_id": "q1", "selected": []}, {"question_id": "q2", "selected": ["Aisle"]}], "at least one"),
    ([{"question_id": "q1", "selected": ["Just me"]}, {"question_id": "q2", "selected": ["Aisle", "Added time"]}], "only one"),
    ([{"question_id": "q9", "selected": ["x"]}], "Unknown question"),
    ([{"question_id": "q1", "selected": ["Just me"]}, {"question_id": "q1", "selected": ["Just me"]}], "twice"),
    ("nope", "list"),
])
def test_validate_answers_errors(answers, fragment):
    with pytest.raises(qmod.AnswerError, match=fragment):
        qmod.validate_answers(QS, answers)


def test_card_answer_then_conflict(make_build, make_user):
    b = make_build()
    u = make_user(email="bo@smalltech.in")
    with session_scope() as s:
        card = qmod.create_card(s, b.id, "intake", QS, round=1, ack="Nice idea!", timeout_min=5)
        cid = card.id
        assert (card.deadline_at - card.created_at).total_seconds() == 300
    with session_scope() as s:
        card = s.get(QuestionCard, cid)
        qmod.answer(s, card, [{"question_id": "q1", "selected": ["Just me"]},
                              {"question_id": "q2", "selected": ["Aisle"]}], u.id)
    with session_scope() as s:
        card = s.get(QuestionCard, cid)
        assert card.status == CardStatus.answered and card.answered_by == u.id
        assert card.answers[0]["selected"] == ["Just me"]
        with pytest.raises(AppError) as e:
            qmod.answer(s, card, [], u.id)
        assert e.value.code == "conflict" and e.value.status == 409


def test_card_answer_invalid_is_422(make_build):
    b = make_build()
    with session_scope() as s:
        card = qmod.create_card(s, b.id, "intake", QS, round=1)
        with pytest.raises(AppError) as e:
            qmod.answer(s, card, [{"question_id": "q1", "selected": ["Nope"]}], None)
    assert e.value.code == "validation" and e.value.status == 422


def test_assume_defaults_is_idempotent(make_build):
    b = make_build()
    with session_scope() as s:
        card = qmod.create_card(s, b.id, "build", QS, context="need a choice")
        card, changed = qmod.assume_defaults(s, card)
        assert changed and card.status == CardStatus.assumed
        assert all(a["assumed"] for a in card.answers)
        card, changed = qmod.assume_defaults(s, card)
        assert not changed


def test_cancel_pending_and_overdue(make_build, monkeypatch):
    from datetime import timedelta

    b = make_build()
    with session_scope() as s:
        qmod.create_card(s, b.id, "intake", QS, round=1, timeout_min=0.001)
        qmod.create_card(s, b.id, "intake", QS, round=2, timeout_min=60)
    with session_scope() as s:
        from code0.db.models import utcnow
        assert len(qmod.overdue_pending(s, utcnow() + timedelta(seconds=1))) == 1
        assert qmod.cancel_pending(s, b.id) == 2
        assert qmod.cancel_pending(s, b.id) == 0


def test_get_card_bad_id_returns_none(make_build):
    b = make_build()
    with session_scope() as s:
        assert qmod.get_card(s, b.id, "not-a-uuid") is None


ASK = {"context": "Need to pick", "questions": [
    {"question": "Pick a colour", "options": [{"label": "red", "description": ""},
                                              {"label": "blue", "description": ""}],
     "multi_select": False, "default": ["red"]}]}


def test_ask_user_input_to_card_and_result():
    data = qmod.AskUserInput.model_validate(ASK)
    qs = qmod.questions_from_ask_user(data)
    assert qs == [{"id": "q1", "text": "Pick a colour", "multi": False, "options": [
        {"label": "red", "description": "", "default": True},
        {"label": "blue", "description": "", "default": False}]}]
    res = qmod.ask_user_result(qs, qmod.default_answers(qs), "Nobody answered")
    assert res == {"answers": [{"question": "Pick a colour", "selected": ["red"], "other": None,
                                "assumed": True}], "note": "Nobody answered"}


@pytest.mark.parametrize("mutate", [
    lambda d: d["questions"][0].update(default=["green"]),
    lambda d: d["questions"][0].update(options=[{"label": "red"}]),
    lambda d: d.update(questions=[]),
    lambda d: d["questions"][0].update(default=["red", "blue"]),
])
def test_ask_user_input_rejects_bad_shapes(mutate):
    import copy

    d = copy.deepcopy(ASK)
    mutate(d)
    with pytest.raises(ValidationError):
        qmod.AskUserInput.model_validate(d)


def test_ask_user_input_problem_caps_the_list_and_never_echoes_input():
    secretish = "SENTINEL-" + "q" * 300  # an over-long question: its text must not come back
    bad = {"context": 7, "questions": [
        {"question": secretish, "options": [{"label": ""}], "default": []} for _ in range(3)]}
    with pytest.raises(ValidationError) as err:
        qmod.AskUserInput.model_validate(bad)
    assert len(err.value.errors()) > qmod.ASK_USER_MAX_PROBLEMS

    text = qmod.ask_user_input_problem(err.value)

    assert text.startswith("Invalid ask_user input: context: ")
    assert text.count(": ") >= qmod.ASK_USER_MAX_PROBLEMS and "more." in text
    assert qmod.ASK_USER_SCHEMA_SUMMARY in text
    assert "SENTINEL" not in text and "input_value" not in text


def test_describe_answers():
    text = qmod.describe_answers(QS, qmod.default_answers(QS))
    assert text == "Who uses the list? → Everyone in the flat; Sort items by? → Added time"
