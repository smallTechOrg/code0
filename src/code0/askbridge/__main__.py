"""``python -m code0.askbridge`` — stdio MCP server exposing ``ask_user`` (spec/agent.md §5).

The Claude CLI launches this from ``.code0/mcp.json``; the model sees the tool as
``mcp__code0__ask_user``.

Modes:
- **spike** (S0, used by ``scripts/spike_cli.py`` and tests): enabled when
  ``CODE0_ASKBRIDGE_SPIKE_ANSWER`` is set. The tool validates its input, blocks for
  ``CODE0_ASKBRIDGE_SPIKE_DELAY_S`` seconds (default 0), then answers every question with that label
  (or the question's defaults if the label isn't an option).
- **http** (slice 1B, default): relays to code0's internal API (spec/api.md → Internal):
  ``POST /internal/builds/{id}/questions`` (card + ``waiting`` + ``needs_you``), then polls
  ``GET …/questions/{card_id}`` every 2 s until ``answered``/``assumed``; once the card's deadline
  has passed it calls ``POST …/assume`` (server applies the defaults and records ``Assumed:``).
  code0 unreachable → retries with backoff until deadline + 5 min, then returns the defaults itself
  (note "code0 was unreachable"). Missing settings → a tool error.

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
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from pydantic import ValidationError

from code0.questions import (
    AskUserInput,
    ask_user_input_problem,
    ask_user_result,
    default_answers,
    questions_from_ask_user,
)

POLL_S = 2.0
UNREACHABLE_GRACE_S = 300.0   # keep retrying until deadline + 5 min (spec/agent.md §5 step 6)
BACKOFF_MAX_S = 30.0
HTTP_TIMEOUT_S = 15.0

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
    config = HttpConfig.from_env()
    return json.dumps(await HttpBridge(config).ask(data))


# ---- HTTP mode -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class HttpConfig:
    api_url: str
    build_id: str
    token: str
    timeout_min: float
    poll_s: float = POLL_S
    grace_s: float = UNREACHABLE_GRACE_S

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> "HttpConfig":
        env = dict(os.environ if env is None else env)
        missing = [k for k in ("CODE0_API_URL", "CODE0_BUILD_ID", "CODE0_BUILD_TOKEN")
                   if not env.get(k)]
        if missing:
            raise BridgeUnavailable("The code0 ask bridge is not configured (missing "
                                    f"{', '.join(missing)}); continue with your safest default.")
        try:
            timeout = float(env.get("CODE0_ANSWER_TIMEOUT_MIN") or 30)
            poll = float(env.get("CODE0_ASKBRIDGE_POLL_S") or POLL_S)
            grace = float(env.get("CODE0_ASKBRIDGE_UNREACHABLE_GRACE_S") or UNREACHABLE_GRACE_S)
        except ValueError:
            timeout, poll, grace = 30.0, POLL_S, UNREACHABLE_GRACE_S
        return cls(env["CODE0_API_URL"].rstrip("/"), env["CODE0_BUILD_ID"], env["CODE0_BUILD_TOKEN"],
                   timeout if timeout > 0 else 30.0, poll if poll > 0 else POLL_S, max(grace, 0.0))


def _minutes(value: float) -> str:
    return f"{value:g}"


class _Unreachable(Exception):
    pass


class HttpBridge:
    """One ``ask_user`` call relayed to code0's internal API."""

    def __init__(self, config: HttpConfig, client: Any = None):
        self.config = config
        self._client = client

    def _now(self) -> datetime:
        return datetime.now(UTC)

    async def ask(self, data: AskUserInput) -> dict[str, Any]:
        import httpx

        questions = questions_from_ask_user(data)
        local_deadline = self._now() + timedelta(minutes=self.config.timeout_min)
        give_up = local_deadline + timedelta(seconds=self.config.grace_s)
        headers = {"Authorization": f"Bearer {self.config.token}"}
        base = f"/internal/builds/{self.config.build_id}/questions"
        client = self._client or httpx.AsyncClient(base_url=self.config.api_url, headers=headers,
                                                   timeout=HTTP_TIMEOUT_S, trust_env=False)
        try:
            try:
                created = await self._request(client, "POST", base, give_up,
                                              json=data.model_dump(mode="json"))
            except _Unreachable:
                return self._own_defaults(questions)
            card_id = created["card_id"]
            deadline = _parse_time(created.get("deadline_at")) or local_deadline
            give_up = max(give_up, deadline + timedelta(seconds=self.config.grace_s))
            state: dict[str, Any] = {}
            try:
                while True:
                    state = await self._request(client, "GET", f"{base}/{card_id}", give_up)
                    if state.get("status") not in ("pending", None):
                        break
                    if self._now() >= deadline:
                        state = await self._request(client, "POST", f"{base}/{card_id}/assume",
                                                    give_up)
                        if state.get("status") not in ("pending", None):
                            break
                    await asyncio.sleep(self.config.poll_s)
            except _Unreachable:
                return self._own_defaults(questions)
            return self._result(questions, state)
        finally:
            if self._client is None:
                await client.aclose()

    async def _request(self, client: Any, method: str, url: str, give_up: datetime,
                       **kwargs: Any) -> dict[str, Any]:
        """JSON body of a 2xx; retries network errors / 5xx with backoff until ``give_up``."""
        import httpx

        delay = 1.0
        while True:
            try:
                r = await client.request(method, url, **kwargs)
            except httpx.HTTPError as e:
                problem = e.__class__.__name__
            else:
                if r.status_code < 300:
                    return r.json()
                if r.status_code == 422:
                    raise ToolInputError(_error_message(r) or "Invalid ask_user input.")
                if r.status_code == 409:
                    raise BridgeUnavailable("code0 can't take a question right now (the build is not "
                                            "running); continue with your safest default.")
                if r.status_code in (401, 403, 404):
                    raise _Unreachable()  # build finished or token revoked: defaults, no retry
                problem = f"HTTP {r.status_code}"
            if self._now() >= give_up:
                raise _Unreachable()
            print(f"askbridge: code0 unreachable ({problem}), retrying in {delay:.0f}s",
                  file=sys.stderr, flush=True)
            await asyncio.sleep(delay)
            delay = min(delay * 2, BACKOFF_MAX_S)

    def _result(self, questions: list[dict[str, Any]], state: dict[str, Any]) -> dict[str, Any]:
        status = state.get("status")
        answers = state.get("answers") or default_answers(questions)
        name = state.get("answered_by_name")
        if status == "answered":
            note = f"Answered by {name}" if name else "Answered"
        elif status == "assumed" and name:
            note = f"{name} let code0 decide; defaults used"
        elif status == "assumed":
            note = f"Nobody answered in {_minutes(self.config.timeout_min)} min; defaults used"
        else:  # cancelled — the build is stopping anyway
            answers = default_answers(questions)
            note = "The question was closed; defaults used"
        return ask_user_result(questions, answers, note)

    def _own_defaults(self, questions: list[dict[str, Any]]) -> dict[str, Any]:
        return ask_user_result(questions, default_answers(questions),
                               "code0 was unreachable; defaults used")


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def _error_message(r: Any) -> str | None:
    try:
        return r.json()["error"]["message"]
    except (ValueError, KeyError, TypeError):
        return None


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
