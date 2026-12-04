"""Fixtures for slice 1C integration tests: scenario dirs for the fake CLI, round bounds, helpers."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

FIX = Path(__file__).resolve().parents[2] / "fixtures" / "intake"
E2E = FIX / "e2e"


@pytest.fixture
def rounds(monkeypatch):
    """``rounds(min, max)`` sets CODE0_INTAKE_MIN/MAX_ROUNDS for this test."""
    from code0.config import reset_settings

    def _set(lo: int, hi: int) -> None:
        monkeypatch.setenv("CODE0_INTAKE_MIN_ROUNDS", str(lo))
        monkeypatch.setenv("CODE0_INTAKE_MAX_ROUNDS", str(hi))
        reset_settings()

    _set(2, 6)
    return _set


@pytest.fixture
def scenario(tmp_path, fake_claude):
    """``scenario(call_1="not_json.json", round_1="e2e/round_1.json", …)`` → a scenario dir of
    copied fixtures (names relative to tests/fixtures/intake), selected on the fake CLI."""

    def _make(**files: str) -> Path:
        d = tmp_path / "scenario"
        if d.exists():
            shutil.rmtree(d)
        d.mkdir()
        for name, src in files.items():
            shutil.copy(FIX / src, d / f"{name}.json")
        fake_claude.use(d)
        return d

    return _make


@pytest.fixture
def editor(make_user):
    return make_user(email="ed@smalltech.in", name="Ed")


@pytest.fixture
def new_build(editor):
    """Create a build in ``intake`` exactly as ``POST /api/builds`` does (1D's queue.create_build)."""
    from code0.builds import queue
    from code0.db.engine import session_scope

    class U:
        tenant = editor.tenant
        user_id = editor.id

    def _make(idea: str = "a booking page for our meeting rooms", skip_intake: bool = False) -> str:
        with session_scope() as s:
            return queue.create_build(s, U, idea, "phase1", skip_intake).id

    return _make


def load(build_id: str):
    from code0.db.engine import session_scope
    from code0.db.models import Build

    with session_scope() as s:
        b = s.get(Build, build_id)
        s.expunge(b)
        return b


def cards(build_id: str):
    from code0.db.engine import session_scope
    from code0.intake import service

    with session_scope() as s:
        out = service.intake_cards(s, build_id)
        for c in out:
            s.expunge(c)
        return out


def evs(build_id: str):
    from code0 import events
    from code0.db.engine import session_scope

    with session_scope() as s:
        return [events.to_dict(e) for e in events.since(s, build_id)]


def answer_pending(build_id: str, user_id, pick=None):
    """Answer the pending intake card through ``code0.questions.answer()`` (each
    question: its last option unless ``pick`` maps question id → labels)."""
    from code0 import questions
    from code0.db.engine import session_scope
    from code0.db.models import CardStatus

    with session_scope() as s:
        from code0.intake import service

        card = next(c for c in service.intake_cards(s, build_id) if c.status == CardStatus.pending)
        answers = [{"question_id": q["id"],
                    "selected": (pick or {}).get(q["id"], [q["options"][-1]["label"]])}
                   for q in card.questions]
        questions.answer(s, card, answers, user_id)
        return answers


@pytest.fixture
def h():
    """Helpers: ``h.load(id)``, ``h.cards(id)``, ``h.evs(id)``, ``h.answer(id, user_id)``."""
    from types import SimpleNamespace

    return SimpleNamespace(load=load, cards=cards, evs=evs, answer=answer_pending)
