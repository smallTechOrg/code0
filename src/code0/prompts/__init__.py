"""Prompt templates (``*.md`` beside this file) and a tiny ``{{name}}`` renderer."""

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


def render(name: str, **values: object) -> str:
    return render_text(load(name), values)
