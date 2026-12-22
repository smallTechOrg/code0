"""Intake reply schema (spec/agent.md §3) + JSON extraction from the CLI's ``result`` text.

``IntakeReply = QuestionsReply | BriefReply`` discriminated on ``kind``.
"""

from __future__ import annotations

import json
import re
from typing import Annotated, Any, Literal

from pydantic import BaseModel, Field, TypeAdapter, ValidationError, model_validator

# Template wording for {{must_brief}} and the "Just build it" transcript (spec/agent.md §3).
MUST_BRIEF_DECIDE = "Decide whether another round is needed."
MUST_BRIEF_LAST = "This is the last allowed round: reply with the brief now."
TRANSCRIPT_NONE = "(none yet)"
TRANSCRIPT_SKIPPED = "(skipped — decide everything yourself)"


class Option(BaseModel):
    label: str = Field(min_length=1, max_length=60)
    description: str = Field(max_length=140)
    default: bool = False


class Question(BaseModel):
    id: Literal["q1", "q2", "q3", "q4"]
    text: str = Field(min_length=1, max_length=200)
    multi: bool = True
    options: list[Option] = Field(min_length=2, max_length=5)

    @model_validator(mode="after")
    def _check(self) -> "Question":
        labels = [o.label for o in self.options]
        if len(set(labels)) != len(labels):
            raise ValueError(f"question {self.id}: option labels must be unique")
        if not any(o.default for o in self.options):
            raise ValueError(f"question {self.id}: mark at least one option \"default\": true")
        if not self.multi and sum(o.default for o in self.options) > 1:
            raise ValueError(f"question {self.id}: a single-choice question has one default")
        return self


class QuestionsReply(BaseModel):
    kind: Literal["questions"]
    round: int = Field(ge=1)
    ack: str = Field(default="", max_length=200)
    questions: list[Question] = Field(min_length=2, max_length=4)

    @model_validator(mode="after")
    def _unique_ids(self) -> "QuestionsReply":
        ids = [q.id for q in self.questions]
        if len(set(ids)) != len(ids):
            raise ValueError("question ids must be unique")
        return self

    def card_questions(self) -> list[dict[str, Any]]:
        """The ``question_cards.questions`` JSON."""
        return [q.model_dump() for q in self.questions]


class BriefReply(BaseModel):
    kind: Literal["brief"]
    title: str = Field(min_length=1, max_length=60)
    brief: str = Field(min_length=1, max_length=6000)
    phase1_path: str = Field(min_length=1, max_length=400)
    assumptions: list[str] = Field(default_factory=list)


IntakeReply = Annotated[QuestionsReply | BriefReply, Field(discriminator="kind")]
_ADAPTER: TypeAdapter[QuestionsReply | BriefReply] = TypeAdapter(IntakeReply)


class IntakeParseError(ValueError):
    """The reply is not exactly one valid JSON object of the schema; ``message`` is fed back
    to Claude in the repair call."""

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


_FENCE = re.compile(r"^\s*```(?:json)?\s*\n?(.*?)\n?\s*```\s*$", re.DOTALL)


def extract_json_object(text: str) -> dict[str, Any]:
    """Exactly one JSON object from ``text`` (code fences stripped)."""
    if not isinstance(text, str) or not text.strip():
        raise IntakeParseError("The reply was empty; reply with only the JSON object.")
    body = text.strip()
    m = _FENCE.match(body)
    if m:
        body = m.group(1).strip()
    try:
        value = json.loads(body)
    except ValueError:
        # Tolerate prose around a single object, but never more than one object.
        decoder = json.JSONDecoder()
        objects: list[Any] = []
        i = 0
        while (start := body.find("{", i)) != -1:
            try:
                obj, end = decoder.raw_decode(body, start)
            except ValueError:
                i = start + 1
                continue
            objects.append(obj)
            i = end
        if len(objects) != 1:
            raise IntakeParseError(
                "The reply must contain exactly one JSON object and nothing else "
                f"(found {len(objects)})."
            ) from None
        value = objects[0]
    if not isinstance(value, dict):
        raise IntakeParseError("The reply must be a JSON object, not a list or a value.")
    return value


def parse_intake_reply(text: str, expected_round: int | None = None
                       ) -> QuestionsReply | BriefReply:
    data = extract_json_object(text)
    try:
        reply = _ADAPTER.validate_python(data)
    except ValidationError as e:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in err['loc']) or '(root)'}: {err['msg']}" for err in e.errors()
        )
        raise IntakeParseError(f"The JSON does not match the schema: {problems}") from None
    if isinstance(reply, QuestionsReply) and expected_round is not None \
            and reply.round != expected_round:
        raise IntakeParseError(f"\"round\" must be {expected_round}, got {reply.round}.")
    return reply
