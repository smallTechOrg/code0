"""``<user_text>`` delimiter stripping, shared by intake (``intake/service.py``) and hint & retry
(``builds/queue.py``, ``worker/session.py``).

Person-typed text goes into prompts wrapped in ``<user_text>…</user_text>`` (spec/agent.md §3, §4.7);
it must never be able to open or close that wrapper itself, so every tag-like opener is removed.

The pattern is deliberately linear-time on hostile input (3D re-audit B2, ReDoS):

- ``<\\s*(?:/\\s*)?`` — the slash is optional as one unit, so the two whitespace runs can never
  split the same spaces between them (the old ``<\\s*/?\\s*`` was quadratic on ``"<" + " " * n``);
- ``[^<>]*>?`` — the tag's tail stops at the next ``<`` or ``>``, so a match attempt never scans past
  the next possible match start (``[^>]*>`` rescanned to the end of the input for every unclosed
  ``<user_text``). An unclosed opener is removed too, which is the stricter choice.
"""

from __future__ import annotations

import re

USER_TAG_RE = re.compile(r"(?i)<\s*(?:/\s*)?user[\s_-]*text\b[^<>]*>?")

# Removing an inner tag can splice a new one together (``</user_te<user_text>xt>`` → ``</user_text>``),
# so the strip repeats to a fixed point. Each extra pass is one extra nesting level an attacker has to
# type; past this many passes the input is hostile and every ``<`` goes (no tag can survive that), which
# keeps the whole strip linear instead of O(depth × length).
MAX_PASSES = 16


def strip_user_tags(text: str, repl: str = "") -> str:
    """Remove ``<user_text>``-style tags (any case, ``_``/``-``/space separators, attributes, slash
    spacing) until none are left; ``repl`` replaces each one. The result never matches ``USER_TAG_RE``."""
    text = text or ""
    for _ in range(MAX_PASSES):
        cleaned = USER_TAG_RE.sub(repl, text)
        if cleaned == text:
            return cleaned
        text = cleaned
    return text.replace("<", repl)


__all__ = ["USER_TAG_RE", "MAX_PASSES", "strip_user_tags"]
