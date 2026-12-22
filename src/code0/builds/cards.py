"""Question cards between a running build and a person (spec/agent.md §5) — moved out of
``builds/queue.py`` in slice 5F (M10 split; ``queue`` re-exports these names).

- ``open_build_question(session, build, data)`` — the ask bridge posted an ``ask_user`` call: card +
  ``running → waiting`` + ``needs_you``.
- ``answer_card(session, build, card, …)`` — a person answers (or lets code0 decide).
- ``record_assumed(session, build, card, by_name)`` — a card closed with its defaults.
A closed build card moves the build ``waiting → running`` once no other build card is pending. Every
status change goes through ``lifecycle.transition``.
"""

from __future__ import annotations

import uuid
from datetime import UTC
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from code0 import events, questions
from code0.db.models import Build, BuildStatus, CardSource, CardStatus, EventKind, QuestionCard
from code0.errors import AppError

from . import lifecycle


def _resume_if_answered(session: Session, build: Build) -> None:
    """A build card was closed: waiting → running when no other build card is still pending."""
    if build.status != BuildStatus.waiting:
        return
    pending = session.execute(
        select(func.count()).select_from(QuestionCard).where(
            QuestionCard.build_id == build.id, QuestionCard.source == CardSource.build.value,
            QuestionCard.status == CardStatus.pending.value)
    ).scalar_one()
    if not pending:
        lifecycle.transition(session, build, BuildStatus.running, title="Back to building")


def record_assumed(session: Session, build: Build, card: QuestionCard, by_name: str | None) -> None:
    described = questions.describe_answers(card.questions, card.answers or [])
    build.assumptions = [*(build.assumptions or []), described]
    events.append(session, build.id, EventKind.assumed, f"Assumed: {described}",
                  {"card_id": str(card.id), "by": by_name})
    if card.source == CardSource.build:
        _resume_if_answered(session, build)


def answer_card(session: Session, build: Build, card: QuestionCard, *,
                answers: list[dict[str, Any]] | None, let_code0_decide: bool,
                user_id: uuid.UUID, user_name: str) -> QuestionCard:
    """A person answers (or lets code0 decide). 409 if not pending, 422 if answers don't fit."""
    if let_code0_decide:
        card, changed = questions.assume_defaults(session, card, user_id)
        if not changed:
            raise AppError("conflict", "This question card was already answered or closed.",
                           detail={"status": card.status})
        record_assumed(session, build, card, user_name)
        return card
    card = questions.answer(session, card, answers or [], user_id)
    described = questions.describe_answers(card.questions, card.answers or [])
    events.append(session, build.id, EventKind.answered, f"Answered by {user_name}: {described}",
                  {"card_id": str(card.id), "by": user_name})
    if card.source == CardSource.build:
        _resume_if_answered(session, build)
    return card


def open_build_question(session: Session, build: Build, data: questions.AskUserInput) -> QuestionCard:
    """The ask bridge posted an ``ask_user`` call: card + ``waiting`` + ``needs_you``."""
    if build.status != BuildStatus.running:
        raise AppError("conflict", "The build is not running.", detail={"status": build.status})
    card = questions.create_card(session, build.id, CardSource.build,
                                 questions.questions_from_ask_user(data),
                                 context=data.context or None)
    lifecycle.transition(session, build, BuildStatus.waiting, card_id=str(card.id))
    about = data.context or data.questions[0].question
    events.append(session, build.id, EventKind.needs_you, f"The build needs you: {about}",
                  {"card_id": str(card.id), "deadline_at": card.deadline_at.astimezone(UTC).isoformat()})
    return card
