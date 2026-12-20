"""Re-export facade (Phase 5, slice 5F — the M10 split; spec/architecture.md → "Structure (M10)").

``builds/queue.py`` used to hold the whole build lifecycle. It now lives in three modules:

- ``builds/lifecycle.py`` — ``ALLOWED`` + ``transition`` (the only writer of ``builds.status``),
  creation, the queue, ``finish``, ``request_cancel``, hint & retry, ``lock_build``, token helpers;
- ``builds/dispatcher.py`` — ``Dispatcher`` (dispatch, parked re-dispatch, watchdog, recover);
- ``builds/cards.py`` — ``answer_card``, ``record_assumed``, ``open_build_question``.

Every name the old module exposed is re-exported here so existing imports keep working
(``from code0.builds import queue``; ``queue.Dispatcher``, ``queue.enqueue``, …). Setting a re-exported
name on this module (``monkeypatch.setattr(queue, "CANCEL_GRACE_S", 0)``) also sets it on the module
that owns it, so the code that reads it sees the change.

``queue.set_status`` (``lifecycle.set_status``) is the pre-5F name, now checked against ``ALLOWED`` like
``transition`` (a disallowed edge raises ``AppError(conflict)``); new code calls ``lifecycle.transition``.
"""

from __future__ import annotations

import sys
import types

from code0.errors import AppError  # noqa: F401 — the pre-5F module exposed it
from code0.usertext import HINT_MAX, HINT_MIN, clean_hint, strip_user_tags  # noqa: F401

from . import cards, dispatcher, lifecycle
from .cards import _resume_if_answered, answer_card, open_build_question, record_assumed  # noqa: F401
from .dispatcher import (  # noqa: F401
    CANCEL_GRACE_S,
    DISPATCH_INTERVAL_S,
    HEARTBEAT_STALE_S,
    MAX_RESUMES,
    RESUME_TITLE,
    RETRY_DISPATCH_TITLE,
    Dispatcher,
)
from .lifecycle import (  # noqa: F401
    _USER_TAG_RE,
    ALLOWED,
    HINT_EXCERPT_MAX,
    HINT_RAW_MAX,
    IDEA_MAX,
    IDEA_MIN,
    ON_BUILD_CREATED,
    RETIRED_PREFIX,
    RETRY_TITLE,
    SERVER_FAILURES,
    STATUS_TITLES,
    _cancel_requested_by,
    _pause_events,
    create_build,
    enqueue,
    finish,
    hash_token,
    hint_excerpt,
    lock_build,
    new_bridge_token,
    queue_position,
    queue_positions,
    request_cancel,
    retire_token,
    retry,
    set_status,
    timeout_sentence,
    transition,
)
from .runner import BuildRunner, RunnerError  # noqa: F401

# name → every split module holding the same object under that name (for ``__setattr__`` below)
_OWNERS: dict[str, tuple[types.ModuleType, ...]] = {}
_MISSING = object()
for _name, _value in list(globals().items()):
    if _name.startswith("__") or _name == "annotations" or isinstance(_value, types.ModuleType):
        continue
    _held = tuple(m for m in (lifecycle, cards, dispatcher) if vars(m).get(_name, _MISSING) is _value)
    if _held:
        _OWNERS[_name] = _held
del _name, _value, _held


class _Facade(types.ModuleType):
    def __setattr__(self, name: str, value) -> None:
        for owner in _OWNERS.get(name, ()):
            setattr(owner, name, value)
        super().__setattr__(name, value)


sys.modules[__name__].__class__ = _Facade
