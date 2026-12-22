"""``ask_code`` over MCP (Round 2 R4, slice R4-D; spec/api.md → "Round 2 R4 — Zer0 MCP tools"; spec/architecture.md →
"Code questions"), and the question half of ``get_status`` (``a_`` ids).

``ask_code`` (viewer, read-only) — a linked person asks about the code of one of their team's GitHub repositories. After the
common steps (identity → linked → role → unknown arguments → the tool's argument checks → ``jti``) the work runs in a
worker thread (``asks.service.start_ask``: the team's Claude login, the limits, the person's ``github:read`` borrow, the
repo checks, the snapshot, the row, the worker execution), then the call waits — an async poll — until the question is
answered or failed or ``ASK_WAIT_S`` (170 s) have passed since the call began. A question and its answer belong to the
asker only: ``get_status`` of an ``a_`` id of anyone else, or of another team, is "No such question.".
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

import anyio
from mcp.server.mcpserver import Context
from mcp_types import CallToolResult, ToolAnnotations
from sqlalchemy import select

from code0.asks import service
from code0.db.engine import session_scope
from code0.db.models import AskStatus, CodeAsk, Role, User, utcnow
from code0.errors import AppError
from code0.github.exchange import GitHubAccessError
from code0.logging import get_logger

from . import identity as ident
from . import repo_tools

log = get_logger("code0.zer0")

NO_SUCH_QUESTION = "No such question."
INTERNAL = "code0 hit an internal error. Try again in a minute."

ASK_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "repo": {"type": "string", "maxLength": repo_tools.REPO_MAX,
                 "description": "The GitHub repository as owner/name, or just its name in the team's organisation."},
        "question": {"type": "string",
                     "description": "The question about the code, in the person's words (5–2000 characters)."},
    },
    "required": ["repo", "question"],
    "additionalProperties": False,
}
ASK_DESCRIPTION = (
    "Answer a question about the code in one of the team's GitHub repositories: what it does, how something works, "
    "where something is implemented. Read-only: code0 reads the default branch and answers with file references. "
    "Takes up to about three minutes; if it needs longer it returns an id to check with get_status.")

TOOL_SPECS: dict[str, dict[str, Any]] = {
    "ask_code": {"description": ASK_DESCRIPTION, "schema": ASK_SCHEMA,
                 "annotations": ToolAnnotations(title="Ask code0 about a repo's code", read_only_hint=True)},
}


# ---- results --------------------------------------------------------------------------------------------------


def result_data(data: dict[str, Any]) -> dict[str, Any]:
    """``describe``'s shape → ``ask_code``'s ``structuredContent``."""
    return {"ask_id": data["id"], "repo": data["repo"], "status": data["status"], "answer": data["answer"],
            "files": data["files"], "base_sha": data["base_sha"], "error": data["error"]}


def answer_sentence(data: dict[str, Any]) -> str:
    if data["status"] == AskStatus.answered.value:
        return f"code0's answer about {data['repo']}:\n\n{data['answer']}"
    if data["status"] == AskStatus.failed.value:
        return f"code0 couldn't answer: {data['error']}"
    return f"code0 is still reading {data['repo']}. Ask again in a minute."


def status_of_question(settings, who: ident.Zer0Identity, ask_id: str) -> tuple[dict[str, Any], str] | None:
    """``get_status`` of an ``a_`` id: only the asker's own question (by tenant and ``sub``), else ``None``."""
    with session_scope() as s:
        user_id = s.execute(select(User.id).where(User.tenant == who.tenant, User.sub == who.sub)).scalar()
        if user_id is None:
            return None
        ask = service.load_for_person(s, who.tenant, user_id, ask_id)
        if ask is None:
            return None
        data = service.describe(s, ask)
        return data, answer_sentence(data)


# ---- the work (sync; run in a worker thread) ---------------------------------------------------------------------


def _start(who: ident.Zer0Identity, raw_identity: str | None, repo: str, question: str) -> str:
    with session_scope() as s:
        service.precheck(s, who.tenant)           # no Claude login / pool at its limit: before any Zer0 exchange
        service._check_limits(s, who.tenant, utcnow())   # a busy team: before any Zer0 exchange too (re-checked at insert)
        user = repo_tools.github_person(s, who, raw_identity)
        s.commit()                    # the delegation outlives a refused or failed start
        ask = service.start_ask(s, user, repo, question)
        return ask.id


def _describe(ask_id: str) -> dict[str, Any]:
    with session_scope() as s:
        ask = s.get(CodeAsk, ask_id)
        return service.describe(s, ask)


# ---- the tool -----------------------------------------------------------------------------------------------


def make_ask_tools(env) -> dict[str, Callable[..., Any]]:
    from . import tools as T

    async def ask_code(ctx: Context, repo: Any = None, question: Any = None, extra: Any = None) -> CallToolResult:
        began = time.monotonic()
        tool = "ask_code"
        try:
            who, raw = await T._identify(env, ctx, tool)
        except T._Refused as exc:
            return T.error_result(exc.reason)
        if not who.linked:
            T._auth_log(tool, "unlinked", sub=who.sub, tenant=who.tenant)
            return T.error_result(T.UNLINKED)
        if not T._role_at_least(who, Role.viewer):
            T._auth_log(tool, "no_role", sub=who.sub, tenant=who.tenant)
            return T.error_result(ident.NO_ROLE)
        try:
            T.check_extra(extra)
        except T._Refused as exc:
            T._auth_log(tool, exc.decision, sub=who.sub, tenant=who.tenant)
            return T.error_result(exc.reason)
        try:
            repo_ = repo_tools._check_repo_shape(repo)
            question_ = service.validate_question(question)
        except AppError as exc:
            T._auth_log(tool, "bad_arguments", sub=who.sub, tenant=who.tenant)
            return T.error_result(exc.message)
        if not ident.replay_cache.accept(who.jti):
            T._auth_log(tool, "replay", sub=who.sub, tenant=who.tenant)
            return T.error_result(ident.REPLAYED)
        try:
            ask_id = await anyio.to_thread.run_sync(_start, who, raw, repo_, question_)
        except GitHubAccessError as exc:
            T._auth_log(tool, f"refused_{exc.reason}", sub=who.sub, tenant=who.tenant)
            return T.error_result(repo_tools.github_refusal(exc))
        except AppError as exc:
            detail = exc.detail if isinstance(exc.detail, dict) else {}
            reason = detail.get("reason")
            T._auth_log(tool, f"refused_{reason}" if reason else f"refused_{exc.code}",
                        sub=who.sub, tenant=who.tenant)
            return T.error_result(exc.message)
        except Exception:  # noqa: BLE001
            log.error("mcp_tool_failed", extra={"tool": tool}, exc_info=True)
            T._auth_log(tool, "error", sub=who.sub, tenant=who.tenant)
            return T.error_result(INTERNAL)
        T._auth_log(tool, "allowed", sub=who.sub, tenant=who.tenant, role=who.role.value, ask_id=ask_id)
        try:
            ask = await service.wait_for(ask_id, began + service.ASK_WAIT_S)
            data = await anyio.to_thread.run_sync(_describe, ask_id)
        except Exception:  # noqa: BLE001
            log.error("mcp_tool_failed", extra={"tool": tool}, exc_info=True)
            return T.error_result(INTERNAL)
        out = result_data(data)
        if data["status"] == AskStatus.failed.value:
            return T.error_result(data["error"] or INTERNAL)
        if data["status"] == AskStatus.answered.value:
            return T.ok_result(f"code0's answer about {data['repo']}:\n\n{data['answer']}", out, out)
        return T.ok_result(f"code0 is still reading {data['repo']}. Ask me again in a minute for the answer "
                           f"to {ask_id}.", out, out)

    return {"ask_code": ask_code}


__all__ = ["make_ask_tools", "TOOL_SPECS", "status_of_question", "NO_SUCH_QUESTION"]
