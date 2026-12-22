"""Card serialisation: the intake card's stored context is an internal marker, never sent (spec/api.md)."""

from __future__ import annotations

import uuid

from code0.builds.routes import card_dict
from code0.db.models import QuestionCard


def _card(source, context):
    return QuestionCard(id=uuid.uuid4(), build_id="b_x", source=source, round=1 if source == "intake" else None,
                        context=context, questions=[], status="error" if source == "intake" else "pending")


def test_intake_card_context_is_null_even_with_usage_limit_marker():
    assert card_dict(_card("intake", "usage_limit:2"), {})["context"] is None
    assert card_dict(_card("intake", None), {})["context"] is None


def test_build_card_context_is_the_agents_reason():
    assert card_dict(_card("build", "Need a colour for the theme"), {})["context"] == \
        "Need a colour for the theme"
