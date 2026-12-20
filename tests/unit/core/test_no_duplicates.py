"""5I / M10: the shared helpers are defined once (``timefmt.py`` / ``tokens.py``)."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

from code0 import timefmt, tokens

SRC = Path(__file__).resolve().parents[3] / "src" / "code0"


def _defs(name: str) -> list[str]:
    pat = re.compile(rf"^\s*(?:async\s+)?def {name}\b", re.M)
    return [str(p.relative_to(SRC)) for p in sorted(SRC.rglob("*.py")) if pat.search(p.read_text())]


def test_each_shared_helper_is_defined_exactly_once():
    assert _defs("iso") == ["timefmt.py"]
    assert _defs("resume_label") == ["timefmt.py"]
    assert _defs("hash_token") == ["tokens.py"]
    assert _defs("new_token") == ["tokens.py"]


def test_the_old_copies_are_gone():
    assert _defs("_iso") == []
    assert _defs("new_bridge_token") == []


def test_helpers_behave():
    ist = timezone(timedelta(hours=5, minutes=30))
    assert timefmt.iso(None) is None
    assert timefmt.iso(datetime(2026, 1, 1, 12, 0, tzinfo=ist)) == "2026-01-01T06:30:00+00:00"
    assert timefmt.iso(datetime(2026, 1, 1, 12, 0)) == "2026-01-01T12:00:00+00:00"
    assert timefmt.resume_label(datetime(2026, 1, 1, 12, 0, tzinfo=UTC), "Asia/Kolkata") == "17:30"
    assert timefmt.resume_label(datetime(2026, 1, 1, 12, 0, tzinfo=UTC), "UTC") == "12:00"
    assert tokens.hash_token("a") == tokens.hash_token("a") != tokens.hash_token("b")
    assert len(tokens.hash_token("a")) == 64
    assert tokens.new_token() != tokens.new_token() and len(tokens.new_token()) >= 40


def test_worker_side_modules_stay_db_free():
    for mod in (SRC / "timefmt.py", SRC / "tokens.py"):
        assert "code0" not in re.sub(r'""".*?"""', "", mod.read_text(), flags=re.S)
