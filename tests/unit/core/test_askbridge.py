"""Ask bridge spike mode over real MCP stdio (the same path the CLI uses)."""

import json
import os
import sys

import pytest

from code0.askbridge.__main__ import ToolInputError, spike_answer, validate_input
from code0.questions import ASK_USER_SCHEMA_SUMMARY

ASK = {"context": "colour", "questions": [{"question": "Pick a colour", "options": [
    {"label": "red", "description": ""}, {"label": "blue", "description": ""}],
    "multi_select": False, "default": ["red"]}]}

RAW_VALIDATION_MARKERS = ("validation error for", "input_value", "type=", "errors.pydantic.dev",
                          "Arguments")


async def _session(env_extra, action):
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    env = dict(os.environ)
    env.update(env_extra)
    params = StdioServerParameters(command=sys.executable, args=["-P", "-m", "code0.askbridge"], env=env)
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            return await action(session)


async def _call(tool_input, env_extra):
    async def action(session):
        tools = await session.list_tools()
        result = await session.call_tool("ask_user", tool_input)
        return tools, result

    tools, result = await _session(env_extra, action)
    text = "".join(getattr(c, "text", "") for c in result.content)
    return [t.name for t in tools.tools], text, result.is_error


async def test_spike_mode_answers_over_mcp():
    names, text, is_error = await _call(ASK, {"CODE0_ASKBRIDGE_SPIKE_ANSWER": "blue",
                                              "CODE0_ASKBRIDGE_SPIKE_DELAY_S": "0"})
    assert names == ["ask_user"] and not is_error
    assert json.loads(text) == {"answers": [{"question": "Pick a colour", "selected": ["blue"],
                                             "other": None, "assumed": False}],
                                "note": "Answered by spike"}


TWO_OPTIONS = [{"label": "a", "description": ""}, {"label": "b", "description": ""}]


@pytest.mark.parametrize("tool_input, where", [
    ({"context": "x", "questions": [{"question": "Q", "options": [{"label": "a"}],
                                     "default": ["a"]}]}, "questions.0.options"),
    ({"questions": [{"question": "Q", "options": TWO_OPTIONS, "default": ["z"]}]}, "questions.0"),
    ({"context": "x" * 400, "questions": [{"question": "Q", "options": TWO_OPTIONS,
                                            "default": ["a"]}]}, "context"),
    ({"context": "no questions at all"}, "questions"),
], ids=["one-option", "default-not-an-option", "context-too-long", "questions-missing"])
async def test_bad_input_gets_the_schema_summary_not_raw_validation_text(tool_input, where):
    """spec/agent.md §5 step 1: bad input → a short explanation + the schema, so the model retries.
    Regression (QA): inputs failing the SDK's own argument check used to return pydantic's dump."""
    _, text, is_error = await _call(tool_input, {"CODE0_ASKBRIDGE_SPIKE_ANSWER": "a"})
    assert is_error
    assert ASK_USER_SCHEMA_SUMMARY in text
    assert f"{where}:" in text
    for marker in RAW_VALIDATION_MARKERS:
        assert marker not in text
    assert len(text) < 900


async def test_tool_advertises_the_ask_user_input_schema():
    async def action(session):
        return (await session.list_tools()).tools[0]

    tool = await _session({}, action)
    schema = tool.input_schema
    assert schema["required"] == ["questions"]
    assert schema["properties"]["context"]["maxLength"] == 300
    questions = schema["properties"]["questions"]
    assert (questions["minItems"], questions["maxItems"]) == (1, 4)
    question = schema["$defs"]["AskQuestion"]["properties"]
    assert (question["options"]["minItems"], question["options"]["maxItems"]) == (2, 5)
    assert question["default"]["minItems"] == 1


async def test_http_mode_without_settings_is_tool_error():
    env = {k: v for k, v in os.environ.items() if not k.startswith("CODE0_ASKBRIDGE")}
    os_env = os.environ.copy()
    try:
        os.environ.pop("CODE0_ASKBRIDGE_SPIKE_ANSWER", None)
        _, text, is_error = await _call(ASK, {})
    finally:
        os.environ.clear()
        os.environ.update(os_env)
    assert is_error and "not configured" in text and "CODE0_API_URL" in text
    assert env is not None


def test_spike_answer_unknown_label_uses_defaults():
    res = spike_answer(validate_input(ASK["context"], ASK["questions"]), "green")
    assert res["answers"][0] == {"question": "Pick a colour", "selected": ["red"], "other": None,
                                 "assumed": True}


def test_validate_input_explains_schema():
    with pytest.raises(ToolInputError) as err:
        validate_input("x", [])
    assert str(err.value).startswith("Invalid ask_user input")
    assert "questions:" in str(err.value) and ASK_USER_SCHEMA_SUMMARY in str(err.value)
