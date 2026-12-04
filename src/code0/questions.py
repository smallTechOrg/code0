"""Question cards — intake rounds and in-build ``ask_user`` questions (spec/data.md, spec/agent.md §5).

Card ``questions``: ``[{id, text, multi, options: [{label, description, default}]}]``.
Card ``answers``:   ``[{question_id, selected: [label], other: str|None, assumed: bool}]``.

Pure helpers (``validate_answers``, ``default_answers``, ``questions_from_ask_user``,
``ask_user_result``, ``ask_user_input_problem``) plus DB operations (``create_card``, ``answer``,
``assume_defaults``, ``cancel_pending``). Highlights are written by the callers (intake loop,
builds API).
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

from pydantic import BaseModel, Field, ValidationError, model_validator
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from code0.config import effective_answer_timeout_min
from code0.db.models import Build, CardSource, CardStatus, QuestionCard, utcnow
from code0.errors import AppError

OTHER_MAX = 500


class AnswerError(ValueError):
    """Answers don't fit the card's questions (→ 422 validation)."""

    def __init__(self, message: str, detail: dict[str, Any] | None = None):
        super().__init__(message)
        self.message = message
        self.detail = detail or {}


# ---- ask_user tool input (spec/agent.md §5) — shared by askbridge (1B) and internal API (1D) ----

# The input contract exactly as spec/agent.md §5 states it; returned to the model with every
# invalid ask_user call so it can fix the input and retry.
ASK_USER_SCHEMA_SUMMARY = (
    "{context: str (≤ 300, why you are asking), questions: [{question: str (≤ 200), "
    "options: [{label: str ≤ 60, description: str ≤ 140}] (2–5), multi_select: bool = true, "
    "default: [label] (≥ 1)}] (1–4)}"
)


class AskOption(BaseModel):
    label: str = Field(min_length=1, max_length=60)
    description: str = Field(default="", max_length=140)


class AskQuestion(BaseModel):
    question: str = Field(min_length=1, max_length=200)
    options: list[AskOption] = Field(min_length=2, max_length=5)
    multi_select: bool = True
    default: list[str] = Field(min_length=1)

    @model_validator(mode="after")
    def _defaults_exist(self) -> "AskQuestion":
        labels = [o.label for o in self.options]
        if len(set(labels)) != len(labels):
            raise ValueError("option labels must be unique within a question")
        missing = [d for d in self.default if d not in labels]
        if missing:
            raise ValueError(f"default labels {missing} are not among the options {labels}")
        if not self.multi_select and len(self.default) > 1:
            raise ValueError("a single-select question can have only one default")
        return self


class AskUserInput(BaseModel):
    context: str = Field(default="", max_length=300)
    questions: list[AskQuestion] = Field(min_length=1, max_length=4)


ASK_USER_MAX_PROBLEMS = 5


def ask_user_input_problem(error: ValidationError) -> str:
    """Short, model-facing text for an invalid ``ask_user`` input (spec/agent.md §5 step 1): where
    and why it is wrong — never the input values or pydantic's raw dump — plus the expected shape."""
    errors = error.errors(include_url=False, include_input=False)
    problems = []
    for err in errors[:ASK_USER_MAX_PROBLEMS]:
        where = ".".join(str(p) for p in err.get("loc", ())) or "input"
        problems.append(f"{where}: {str(err.get('msg', 'invalid')).removeprefix('Value error, ')}")
    if len(errors) > ASK_USER_MAX_PROBLEMS:
        problems.append(f"and {len(errors) - ASK_USER_MAX_PROBLEMS} more")
    return (f"Invalid ask_user input: {'; '.join(problems)}. Expected {ASK_USER_SCHEMA_SUMMARY}. "
            "Fix the input and call ask_user again.")


def questions_from_ask_user(data: AskUserInput) -> list[dict[str, Any]]:
    """Convert ``ask_user`` input to the card ``questions`` shape."""
    return [
        {
            "id": f"q{i}",
            "text": q.question,
            "multi": q.multi_select,
            "options": [
                {"label": o.label, "description": o.description, "default": o.label in q.default}
                for o in q.options
            ],
        }
        for i, q in enumerate(data.questions, start=1)
    ]


def ask_user_result(questions: list[dict[str, Any]], answers: list[dict[str, Any]],
                    note: str) -> dict[str, Any]:
    """The tool-result payload: ``{"answers": [{question, selected, other, assumed}], "note"}``."""
    by_id = {a["question_id"]: a for a in answers}
    out = []
    for q in questions:
        a = by_id.get(q["id"], {})
        out.append({"question": q["text"], "selected": list(a.get("selected", [])),
                    "other": a.get("other"), "assumed": bool(a.get("assumed", False))})
    return {"answers": out, "note": note}


# ---- pure validation ---------------------------------------------------------------------------


def default_labels(question: dict[str, Any]) -> list[str]:
    labels = [o["label"] for o in question.get("options", []) if o.get("default")]
    if not labels and question.get("options"):
        labels = [question["options"][0]["label"]]
    if not question.get("multi", True):
        labels = labels[:1]
    return labels


def default_answers(questions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Lowest-risk defaults for every question, marked ``assumed``."""
    return [{"question_id": q["id"], "selected": default_labels(q), "other": None, "assumed": True}
            for q in questions]


def validate_answers(questions: list[dict[str, Any]], answers: list[dict[str, Any]]
                     ) -> list[dict[str, Any]]:
    """Return normalised answers or raise ``AnswerError``.

    Rules: every question answered exactly once; selected labels exist; a single-select question
    has at most one selection; each question has ≥1 selection or a non-empty ``other``.
    """
    if not isinstance(answers, list):
        raise AnswerError("Answers must be a list.")
    by_id = {q["id"]: q for q in questions}
    seen: dict[str, dict[str, Any]] = {}
    for raw in answers:
        if not isinstance(raw, dict):
            raise AnswerError("Each answer must be an object.")
        qid = raw.get("question_id")
        if qid not in by_id:
            raise AnswerError(f"Unknown question {qid!r}.", {"question_id": qid})
        if qid in seen:
            raise AnswerError(f"Question {qid!r} was answered twice.", {"question_id": qid})
        q = by_id[qid]
        selected = raw.get("selected") or []
        if not isinstance(selected, list) or not all(isinstance(s, str) for s in selected):
            raise AnswerError("'selected' must be a list of option labels.", {"question_id": qid})
        labels = [o["label"] for o in q.get("options", [])]
        unknown = [s for s in selected if s not in labels]
        if unknown:
            raise AnswerError(f"Unknown option(s) {unknown} for question {qid!r}.",
                              {"question_id": qid, "unknown": unknown})
        if len(set(selected)) != len(selected):
            raise AnswerError(f"Duplicate selections for question {qid!r}.", {"question_id": qid})
        if not q.get("multi", True) and len(selected) > 1:
            raise AnswerError(f"Question {qid!r} allows only one choice.", {"question_id": qid})
        other = raw.get("other")
        if other is not None and not isinstance(other, str):
            raise AnswerError("'other' must be text.", {"question_id": qid})
        other = (other or "").strip() or None
        if other and len(other) > OTHER_MAX:
            raise AnswerError(f"'other' is longer than {OTHER_MAX} characters.", {"question_id": qid})
        if not selected and not other:
            raise AnswerError(f"Pick at least one option or write your own for {qid!r}.",
                              {"question_id": qid})
        seen[qid] = {"question_id": qid, "selected": list(selected), "other": other, "assumed": False}
    missing = [qid for qid in by_id if qid not in seen]
    if missing:
        raise AnswerError(f"Please answer every question (missing {missing}).", {"missing": missing})
    return [seen[q["id"]] for q in questions]


def describe_answers(questions: list[dict[str, Any]], answers: list[dict[str, Any]]) -> str:
    """``"<q> → <labels>; …"`` — used for ``Assumed:`` highlight titles and transcripts."""
    by_id = {a["question_id"]: a for a in answers}
    parts = []
    for q in questions:
        a = by_id.get(q["id"])
        if not a:
            continue
        chosen = ", ".join(a.get("selected") or [])
        if a.get("other"):
            chosen = f"{chosen}; Other: {a['other']}" if chosen else f"Other: {a['other']}"
        parts.append(f"{q['text']} → {chosen}")
    return "; ".join(parts)


# ---- DB operations -----------------------------------------------------------------------------


def create_card(session: Session, build_id: str, source: CardSource | str,
                questions: list[dict[str, Any]], *, round: int | None = None,
                ack: str | None = None, context: str | None = None,
                status: CardStatus | str = CardStatus.pending, error: str | None = None,
                timeout_min: float | None = None) -> QuestionCard:
    """New card; ``deadline_at = created_at + timeout`` where timeout is ``timeout_min`` if given,
    else the build's own ``answer_timeout_min`` (Phase 3), else ``CODE0_ANSWER_TIMEOUT_MIN``."""
    now = utcnow()
    if timeout_min is None:
        build = session.get(Build, build_id)
        timeout_min = build.answer_timeout_min if build is not None else None
    timeout = effective_answer_timeout_min(timeout_min)
    card = QuestionCard(
        id=uuid.uuid4(), build_id=build_id, source=CardSource(source).value, round=round, ack=ack,
        context=context, questions=questions, status=CardStatus(status).value, error=error,
        deadline_at=now + timedelta(minutes=timeout), created_at=now,
    )
    session.add(card)
    session.flush()
    return card


def get_card(session: Session, build_id: str, card_id: uuid.UUID | str,
             *, for_update: bool = False) -> QuestionCard | None:
    try:
        cid = card_id if isinstance(card_id, uuid.UUID) else uuid.UUID(str(card_id))
    except ValueError:
        return None
    stmt = select(QuestionCard).where(QuestionCard.id == cid, QuestionCard.build_id == build_id)
    if for_update:
        stmt = stmt.with_for_update()
    return session.execute(stmt).scalar_one_or_none()


def answer(session: Session, card: QuestionCard, answers: list[dict[str, Any]],
           user_id: uuid.UUID | None) -> QuestionCard:
    """Record a person's answers. 409 if the card isn't pending, 422 if answers don't fit."""
    session.refresh(card, with_for_update=True)
    if card.status != CardStatus.pending:
        raise AppError("conflict", "This question card was already answered or closed.",
                       detail={"status": card.status})
    try:
        normalised = validate_answers(card.questions, answers)
    except AnswerError as e:
        raise AppError("validation", e.message, detail=e.detail) from e
    card.answers = normalised
    card.status = CardStatus.answered.value
    card.answered_by = user_id
    card.answered_at = utcnow()
    session.flush()
    return card


def assume_defaults(session: Session, card: QuestionCard,
                    user_id: uuid.UUID | None = None) -> tuple[QuestionCard, bool]:
    """Apply defaults if still pending (timeout or "let code0 decide").

    Returns ``(card, changed)``; idempotent — a non-pending card is returned unchanged.
    """
    session.refresh(card, with_for_update=True)
    if card.status != CardStatus.pending:
        return card, False
    card.answers = default_answers(card.questions)
    card.status = CardStatus.assumed.value
    card.answered_by = user_id
    card.answered_at = utcnow()
    session.flush()
    return card, True


def cancel_pending(session: Session, build_id: str) -> int:
    result = session.execute(
        update(QuestionCard)
        .where(QuestionCard.build_id == build_id, QuestionCard.status == CardStatus.pending.value)
        .values(status=CardStatus.cancelled.value)
    )
    return result.rowcount or 0


def overdue_pending(session: Session, now=None) -> list[QuestionCard]:
    now = now or utcnow()
    stmt = select(QuestionCard).where(QuestionCard.status == CardStatus.pending.value,
                                      QuestionCard.deadline_at <= now).order_by(QuestionCard.deadline_at)
    return list(session.execute(stmt).scalars())
