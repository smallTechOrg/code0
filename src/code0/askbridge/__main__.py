"""``python -m code0.askbridge`` — stdio MCP server exposing ``ask_user`` (spec/agent.md §5).

The Claude CLI launches this from ``.code0/mcp.json``; the model sees the tool as
``mcp__code0__ask_user``.

Modes:
- **spike** (S0, used by ``scripts/spike_cli.py`` and tests): enabled when
  ``CODE0_ASKBRIDGE_SPIKE_ANSWER`` is set. The tool validates its input, blocks for
  ``CODE0_ASKBRIDGE_SPIKE_DELAY_S`` seconds (default 0), then answers every question with that label
  (or the question's defaults if the label isn't an option).
- **http** (slice 1B): relays to code0's internal API. Until 1B lands, a call returns a tool error.

Its settings come only from the ``env`` block of ``mcp.json`` (``CODE0_API_URL``,
``CODE0_BUILD_ID``, ``CODE0_BUILD_TOKEN``, ``CODE0_ANSWER_TIMEOUT_MIN``) — the CLI's own env is
scrubbed of every ``CODE0_*`` variable (spec/agent.md §4.2).

Input validation is ours alone (``validate_input``): the tool is registered with untyped
parameters plus the exact ``AskUserInput`` JSON schema, so every bad call gets the §5 summary
rather than the MCP SDK's raw validation text.

stdout carries only the MCP protocol; diagnostics go to stderr.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from typing import Any

from pydantic import ValidationError

from code0.questions import (
    AskUserInput,
    ask_user_input_problem,
    ask_user_result,
    default_answers,
    questions_from_ask_user,
)

TOOL_NAME = "ask_user"
TOOL_DESCRIPTION = (
    "Ask the person who requested this build a blocking question. Use ONLY when a decision "
    "truly blocks you and no safe default exists. May take many minutes. Returns the answers, or "
    "your defaults (marked assumed) if nobody answered in time."
)


class ToolInputError(ValueError):
    pass


class BridgeUnavailable(RuntimeError):
    pass


def validate_input(context: Any, questions: Any) -> AskUserInput:
    try:
        return AskUserInput.model_validate({"context": context, "questions": questions})
    except ValidationError as e:
        raise ToolInputError(ask_user_input_problem(e)) from None


def spike_answer(data: AskUserInput, answer: str) -> dict[str, Any]:
    questions = questions_from_ask_user(data)
    answers = []
    for q, default in zip(questions, default_answers(questions), strict=True):
        labels = [o["label"] for o in q["options"]]
        if answer in labels:
            answers.append({"question_id": q["id"], "selected": [answer], "other": None,
                            "assumed": False})
        else:
            answers.append(default)
    return ask_user_result(questions, answers, "Answered by spike")


async def handle_ask_user(context: Any, questions: Any) -> str:
    data = validate_input(context, questions)
    spike = os.environ.get("CODE0_ASKBRIDGE_SPIKE_ANSWER")
    if spike is not None:
        delay = float(os.environ.get("CODE0_ASKBRIDGE_SPIKE_DELAY_S", "0") or 0)
        print(f"askbridge: spike mode, blocking {delay:.0f}s", file=sys.stderr, flush=True)
        if delay > 0:
            await asyncio.sleep(delay)
        return json.dumps(spike_answer(data, spike))
    raise BridgeUnavailable("code0 ask bridge HTTP mode is not available yet (slice 1B).")


def build_server():
    from mcp.server.mcpserver import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError
    from mcp.server.mcpserver.tools import Tool

    async def ask_user(questions: Any = None, context: Any = "") -> str:
        # Untyped on purpose: the SDK passes the arguments through and validate_input() is the
        # only validator, so a bad call is answered with the §5 summary.
        try:
            return await handle_ask_user(context, questions)
        except (ToolInputError, BridgeUnavailable) as e:
            raise ToolError(str(e)) from e  # deliberate: the model sees the message

    tool = Tool.from_function(ask_user, name=TOOL_NAME, description=TOOL_DESCRIPTION,
                              structured_output=False)
    tool.parameters = AskUserInput.model_json_schema()  # what the model is shown
    return MCPServer("code0", tools=[tool])


def main() -> None:
    build_server().run("stdio")


if __name__ == "__main__":
    main()
