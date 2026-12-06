"""Prompt templates (``*.md`` beside this file) and a tiny ``{{name}}`` renderer.

``_rules.md`` (Phase 4, slice 4D) holds code0's binding build rules — BINDING STACK, SERVED UNDER A
BASE PATH, RUN MANIFEST — once, for both ``build.md`` and ``iterate.md`` (spec/agent.md §4.8). A
template that contains ``{{rules}}`` gets that text spliced in *before* rendering (so the variables
inside it, e.g. ``{{build_id}}``, render with the template's own values) unless the caller passes
``rules`` itself. Values are substituted in one pass: text from a value is never re-rendered.
"""

from __future__ import annotations

import re
from pathlib import Path

PROMPTS_DIR = Path(__file__).resolve().parent
_VAR = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")


class MissingPromptVariable(KeyError):
    pass


def load(name: str) -> str:
    """Template text of ``<name>.md`` (``name`` may include the ``.md`` suffix)."""
    stem = name[:-3] if name.endswith(".md") else name
    return (PROMPTS_DIR / f"{stem}.md").read_text(encoding="utf-8")


def render_text(template: str, values: dict[str, object]) -> str:
    """Replace every ``{{var}}``; a variable without a value raises ``MissingPromptVariable``."""

    def sub(m: re.Match[str]) -> str:
        key = m.group(1)
        if key not in values:
            raise MissingPromptVariable(key)
        return str(values[key])

    return _VAR.sub(sub, template)


RULES = "_rules"


def rules_text() -> str:
    """The shared rules block (``_rules.md``) without its file-final newline."""
    text = load(RULES)
    return text[:-1] if text.endswith("\n") else text


def with_rules(template: str) -> str:
    """``template`` with every ``{{rules}}`` replaced by the raw ``_rules.md`` text."""
    if "rules" not in {m.group(1) for m in _VAR.finditer(template)}:
        return template
    rules = rules_text()
    return _VAR.sub(lambda m: rules if m.group(1) == "rules" else m.group(0), template)


def render(name: str, **values: object) -> str:
    template = load(name)
    if "rules" not in values:
        template = with_rules(template)
    return render_text(template, values)
