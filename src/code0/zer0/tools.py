"""The tools code0 offers Zer0 (spec/api.md → "Zer0 MCP surface", "Round 2 R4 — Zer0 MCP tools";
spec/capabilities/zer0-agent.md).

Every call first verifies ``X-Zer0-Identity`` (``identity.verify_identity``) and logs one
``event=auth`` line (``sub``, ``tenant``, ``tool``, ``decision``; never the token). Every refusal is
a tool result with ``isError: true`` and one plain sentence — never a JSON-RPC error.

- ``list_builds`` (viewer, read-only) — builds and repo changes of the identity's tenant only, newest first;
  ``kind``, ``limit`` 1–50 (default 20), ``total`` / ``truncated``; ``mine`` = created by the user keyed by
  (``tenant``, ``sub``).
- ``get_status`` (viewer, read-only; R4-C) — a build or repo change of the identity's tenant (``zer0/status.py``);
  an ``a_`` id is a code question (``zer0/ask_tools.py``; its asker only). ``get_build`` is its alias (``build_id``) for older threads.
  Anything else, or another tenant's id, is "No such build".
- ``start_build`` (editor; Zer0 asks the person to confirm since it is not read-only) — refused for
  ``linked: false`` identities, below editor, a replayed ``jti`` (remembered 10 min) and a tenant
  without a Claude login (``claude.policy.require_login``'s 409 sentence). Creates the build
  like the web form's "Just build it": ``skip_intake``, ``notify = true``, ``origin = 'mcp'``,
  ``created_by`` = the user keyed by (``tenant``, ``sub``), created if absent.

- ``start_repo_change``, ``approve_repo_change``, ``publish_repo_change`` (editor; R4-B, ``repo_tools.py``) — repo
  changes as the signed-in person: start a change, approve its plan version through a Zer0 Confirm, open its pull
  request. Their handlers receive the raw identity header (``_identify`` returns it too) for a possible delegation
  exchange; it is never logged or stored.

- ``ask_code`` (viewer, read-only; R4-D, ``ask_tools.py``) — a read-only answer about a repo's code from a short worker
  execution over a snapshot (``asks/``); waits up to 170 s inside the call, else returns the question's ``a_`` id.

Every handler takes ``extra`` (the arguments the tool does not declare, collected by ``_accept_extra_arguments``)
and refuses the first one by name — after identity and role, before the tool's own checks and the ``jti``.

Results are one human sentence + a JSON block (and the same data as ``structuredContent``). They never
carry the idea's transcript, prompts, logs, output tails or any secret.
"""

import json
import threading
from datetime import UTC
from collections.abc import Callable
from typing import Any

import anyio
from fastapi import FastAPI
from mcp.server.mcpserver import Context
from mcp_types import CallToolResult, TextContent, ToolAnnotations
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from code0.auth import scope
from code0.auth.oidc import OidcClient
from code0.builds import queue
from code0.config import Settings, get_settings
from code0.db.engine import session_scope
from code0.db.models import (
    ROLE_ORDER,
    TERMINAL_STATUSES,
    Build,
    BuildKind,
    BuildStatus,
    DemoStatus,
    Origin,
    RepoChange,
    Role,
    Scope,
    User,
    utcnow,
)
from code0.errors import AppError
from code0.logging import get_logger

from . import identity as ident
from . import ask_tools, repo_tools
from . import status as status_mod

log = get_logger("code0.zer0")

IDENTITY_HEADER = "x-zer0-identity"

UNLINKED = "Link your Slack account to Zer0 first — Zer0 sent you a one-time link."
BELOW_EDITOR = "You need editor access to code0 to start builds. Ask a Zer0 admin."
NO_SUCH_BUILD = "No such build."
INTERNAL = "code0 hit an internal error. Try again in a minute."

LIST_STATUSES = {
    "active": [s.value for s in BuildStatus if s not in TERMINAL_STATUSES],
    "succeeded": [BuildStatus.succeeded.value],
    "failed": [BuildStatus.failed.value],
    "all": None,
}
LIST_KINDS = ("all", "apps", "changes")
LIMIT_MIN, LIMIT_MAX, LIMIT_DEFAULT = 1, 50, 20
NO_SUCH_QUESTION = "No such question."
INSTRUCTIONS = ("code0 builds apps from ideas, changes a team's GitHub repositories through pull requests a person "
                "reviews, and answers questions about a repository's code. Every tool acts for the asking person "
                "in their team.")
BUILD_ID_MAX = 64

# ---- input schemas (what Zer0's model is shown; validation is ours, below) -------------------------

LIST_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "status": {"type": "string", "enum": list(LIST_STATUSES), "default": "all",
                   "description": "Which builds: active (not finished), succeeded, failed, or all."},
        "kind": {"type": "string", "enum": list(LIST_KINDS), "default": "all",
                 "description": "apps = app builds only, changes = repo changes only, all = both."},
        "mine": {"type": "boolean", "default": False,
                 "description": "Only builds and changes the asking person started."},
        "limit": {"type": "integer", "minimum": LIMIT_MIN, "maximum": LIMIT_MAX,
                  "default": LIMIT_DEFAULT},
    },
    "additionalProperties": False,
}
GET_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"build_id": {"type": "string", "description": "A code0 build id, e.g. b_abc123xyz0."}},
    "required": ["build_id"],
    "additionalProperties": False,
}
STATUS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"id": {"type": "string", "maxLength": BUILD_ID_MAX,
                          "description": "A code0 build or change id (b_…) or a code question id (a_…)."}},
    "required": ["id"],
    "additionalProperties": False,
}
START_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "idea": {"type": "string", "minLength": queue.IDEA_MIN, "maxLength": queue.IDEA_MAX,
                 "description": "What to build, in the person's words."},
        "scope": {"type": "string", "enum": ["phase1", "full"], "default": "phase1",
                  "description": "phase1 = a first working version (default); full = the whole idea."},
    },
    "required": ["idea"],
    "additionalProperties": False,
}

LIST_DESCRIPTION = ("List this team's code0 builds and repo changes, newest first: id, kind, title, status, who "
                    "started it, when, and links to the code0 page, the demo and the pull request.")
GET_DESCRIPTION = "Same as get_status; kept for older threads."
STATUS_DESCRIPTION = ("Show one code0 build, repo change or code question by its id (b_… or a_…): status, what it "
                      "needs next, the plan of a change waiting for approval, and links to the code0 page, the "
                      "demo, the pull request, the repo's preview and the answer.")
START_DESCRIPTION = ("Start a new code0 build from an idea. code0 skips the intake questions "
                     "(\"Just build it\"), writes a brief with its assumptions, builds it, and messages "
                     "the person in Slack when it needs them or finishes.")


class _Refused(Exception):
    def __init__(self, reason: str, decision: str) -> None:
        super().__init__(reason)
        self.reason = reason
        self.decision = decision


# ---- results ----------------------------------------------------------------------------------------


def ok_result(sentence: str, data: Any, structured: dict[str, Any]) -> CallToolResult:
    text = f"{sentence}\n\n{json.dumps(data, indent=2, ensure_ascii=False)}"
    return CallToolResult(content=[TextContent(type="text", text=text)],
                          structured_content=structured)


def error_result(reason: str) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=reason)], is_error=True)


def _auth_log(tool: str, decision: str, *, sub: str | None, tenant: str | None, **extra: Any) -> None:
    log.info("auth", extra={"sub": sub, "tenant": tenant, "tool": tool, "decision": decision,
                            **extra})


# ---- the context the server hands in -------------------------------------------------------------------


class ToolEnv:
    """What the tools need from the app: settings (read per call) and the shared OidcClient."""

    def __init__(self, app: FastAPI | None) -> None:
        self.app = app
        self._own: dict[tuple, OidcClient] = {}

    def settings(self) -> Settings:
        return get_settings()

    def oidc(self, settings: Settings) -> OidcClient | None:
        """The app's ``OidcClient`` for the issuer (the same cache code0's web sign-in uses)."""
        if not settings.zer0_issuer:
            return None
        clients = self._own
        if self.app is not None:
            clients = getattr(self.app.state, "oidc_clients", None)
            if clients is None:
                clients = self.app.state.oidc_clients = {}
        key = (settings.zer0_issuer, settings.zer0_client_id)
        client = clients.get(key)
        if client is None:
            client = clients[key] = OidcClient(settings)
        else:
            client.settings = settings
        return client


def _header(ctx: Context | None) -> str | None:
    headers = None
    if ctx is not None:
        try:
            headers = ctx.headers
        except Exception:  # noqa: BLE001 — no transport request (in-process calls)
            headers = None
    if not headers:
        return None
    value = headers.get(IDENTITY_HEADER)
    if value is None:
        value = headers.get("X-Zer0-Identity")
    return value


async def _identify(env: ToolEnv, ctx: Context | None, tool: str) -> tuple[ident.Zer0Identity, str | None]:
    """The verified identity and the raw header it came from (held only for this call — a GitHub-using tool may
    exchange it for a delegation; never logged or stored)."""
    settings = env.settings()
    raw = _header(ctx)
    try:
        who = await ident.verify_identity(raw, settings, env.oidc(settings))
    except ident.IdentityRefused as exc:
        _auth_log(tool, exc.decision, sub=exc.sub, tenant=exc.tenant)
        raise _Refused(exc.reason, exc.decision) from None
    return who, raw


def _role_at_least(who: ident.Zer0Identity, role: Role) -> bool:
    return who.role is not None and ROLE_ORDER[who.role] >= ROLE_ORDER[role]


# ---- urls ---------------------------------------------------------------------------------------------


def build_url(settings: Settings, build_id: str) -> str:
    return f"{settings.public_url.rstrip('/')}/b/{build_id}"


def absolute(settings: Settings, path: str | None) -> str | None:
    if not path:
        return None
    if path.startswith(("http://", "https://")):
        return path
    return settings.public_url.rstrip("/") + "/" + path.lstrip("/")


def _demo_url(settings: Settings, build: Build) -> str | None:
    """Phase 5: absolute on the demos origin (``demos.urls``)."""
    from code0.demos import urls

    return urls.demo_url(build.id, settings) if build.demo_status == DemoStatus.ready else None


# ---- argument checks -----------------------------------------------------------------------------------


def check_extra(extra: dict[str, Any] | None) -> None:
    """Zer0 agent standard §3: an argument the tool does not declare is refused by name (the first one)."""
    if extra:
        raise _Refused(f"Unknown argument: {next(iter(extra))}.", "bad_arguments")


def _check_kind(kind: Any) -> str:
    kind = "all" if kind is None else kind
    if not isinstance(kind, str) or kind not in LIST_KINDS:
        raise _Refused("kind must be one of: all, apps, changes.", "bad_arguments")
    return kind


def _check_list_args(status: Any, mine: Any, limit: Any) -> tuple[str, bool, int]:
    status = "all" if status is None else status
    if not isinstance(status, str) or status not in LIST_STATUSES:
        raise _Refused("status must be one of: active, succeeded, failed, all.", "bad_arguments")
    mine = False if mine is None else mine
    if not isinstance(mine, bool):
        raise _Refused("mine must be true or false.", "bad_arguments")
    limit = LIMIT_DEFAULT if limit is None else limit
    if isinstance(limit, bool) or not isinstance(limit, int) or not LIMIT_MIN <= limit <= LIMIT_MAX:
        raise _Refused(f"limit must be a whole number from {LIMIT_MIN} to {LIMIT_MAX}.",
                       "bad_arguments")
    return status, mine, limit


def _check_start_args(idea: Any, scope: Any) -> tuple[str, str]:
    if not isinstance(idea, str):
        raise _Refused(f"Describe the idea in {queue.IDEA_MIN}–{queue.IDEA_MAX} characters.",
                       "bad_arguments")
    idea = idea.strip()
    if not queue.IDEA_MIN <= len(idea) <= queue.IDEA_MAX:
        raise _Refused(f"Describe the idea in {queue.IDEA_MIN}–{queue.IDEA_MAX} characters.",
                       "bad_arguments")
    scope = Scope.phase1.value if scope is None else scope
    if scope not in (Scope.phase1.value, Scope.full.value):
        raise _Refused("scope must be phase1 or full.", "bad_arguments")
    return idea, scope


# ---- DB work (sync; run in a worker thread) ----------------------------------------------------------


def _list(settings: Settings, who: ident.Zer0Identity, status: str, kind: str, mine: bool, limit: int
          ) -> tuple[list[dict[str, Any]], int]:
    """→ (the newest ``limit`` rows, ``total`` matching) — builds and repo changes of the identity's tenant."""
    from code0.builds.routes import repo_state

    with session_scope() as s:
        conds = [Build.tenant == who.tenant]
        if kind == "apps":
            conds.append(Build.kind == BuildKind.mvp.value)
        elif kind == "changes":
            conds.append(Build.kind == BuildKind.repo_change.value)
        if LIST_STATUSES[status] is not None:
            conds.append(Build.status.in_(LIST_STATUSES[status]))
        if mine:
            me = s.execute(select(User.id).where(User.tenant == who.tenant,
                                                 User.sub == who.sub)).scalar()
            if me is None:
                return [], 0
            conds.append(Build.created_by == me)
        total = s.execute(select(func.count()).select_from(Build).where(*conds)).scalar_one()
        rows = s.execute(select(Build, User, RepoChange).outerjoin(User, User.id == Build.created_by)
                         .outerjoin(RepoChange, RepoChange.build_id == Build.id).where(*conds)
                         .order_by(Build.created_at.desc(), Build.id.desc()).limit(limit)).all()
        return [{
            "id": b.id, "kind": b.kind, "title": b.title, "status": b.status, "stage": b.stage,
            "state": repo_state(b, rc) if rc is not None else None,
            "repo": rc.repo_full_name if rc is not None else None,
            "revision": b.revision or 1, "created_by": u.name if u else "",
            "created_at": b.created_at.astimezone(UTC).isoformat() if b.created_at else None,
            "url": build_url(settings, b.id), "demo_url": _demo_url(settings, b),
            "pr_url": rc.pr_url if rc is not None and rc.pr_number is not None else None,
        } for b, u, rc in rows], total


def _get(settings: Settings, who: ident.Zer0Identity, build_id: str) -> tuple[dict[str, Any], str] | None:
    """→ (the status data, its sentence) of a build or repo change of the identity's tenant, else ``None``."""
    with session_scope() as s:
        build = scope.tenant_build_or_none(s, who.tenant, build_id)
        if build is None:
            return None
        if build.kind == BuildKind.repo_change.value:
            data = status_mod.change_status(s, settings, who, build)
            return (data, status_mod.change_sentence(data)) if data is not None else None
        data = status_mod.build_status(s, settings, who, build)
        return data, status_mod.build_sentence(data)


class _Creator:
    """What ``queue.create_build`` reads from its ``user`` argument."""

    def __init__(self, user_id, tenant: str) -> None:
        self.user_id = user_id
        self.tenant = tenant


def upsert_person(s, who: ident.Zer0Identity):
    """The ``users`` row keyed by (``tenant``, ``sub``) — created if absent, email/name refreshed from
    the verified claims (linked identities only). Race-safe (``ON CONFLICT``). Returns its id."""
    now = utcnow()
    values = {"tenant": who.tenant, "sub": who.sub, "email": who.email or "", "name": who.name,
              "created_at": now, "last_login_at": now}
    stmt = pg_insert(User).values(**values)
    stmt = stmt.on_conflict_do_update(
        constraint="uq_users_tenant_sub",
        set_={"email": stmt.excluded.email, "name": stmt.excluded.name}).returning(User.id)
    return s.execute(stmt).scalar_one()


def _start(settings: Settings, who: ident.Zer0Identity, idea: str, scope: str) -> dict[str, Any]:
    with session_scope() as s:
        user_id = upsert_person(s, who)
        build = queue.create_build(s, _Creator(user_id, who.tenant), idea, scope, skip_intake=True)
        build.origin = Origin.mcp.value
        build.notify = True                      # Slack-started builds always report back to Slack
        build.notify_cursor = build.last_seq or 0
        s.flush()
        return {"build_id": build.id, "url": build_url(settings, build.id), "status": build.status}


def _run_created_hooks(build_id: str) -> None:
    """Like the web form: the created hooks run at once — the intake hook only queues the round on
    ``intake.loop.submit``'s executor (``code0-intake-*`` threads), so the tool answers immediately;
    the intake loop catches anything missed."""
    for hook in list(queue.ON_BUILD_CREATED):
        try:
            hook(build_id)
        except Exception:  # noqa: BLE001
            log.error("mcp_build_hook_failed", extra={"build_id": build_id}, exc_info=True)


# ---- the tools -----------------------------------------------------------------------------------------


def make_tools(env: ToolEnv) -> dict[str, Callable[..., Any]]:
    """The tool handlers. Parameters are untyped on purpose: the SDK then passes arguments through
    and the checks above are the only validator (plain sentences instead of pydantic text)."""

    async def _viewer_gate(tool: str, ctx: Context, extra: dict[str, Any] | None):
        """identity → role (viewer) → unknown arguments. → ``who``, or a refusal result."""
        try:
            who, _raw = await _identify(env, ctx, tool)
            if not _role_at_least(who, Role.viewer):
                _auth_log(tool, "no_role", sub=who.sub, tenant=who.tenant)
                return error_result(ident.NO_ROLE)
            try:
                check_extra(extra)
            except _Refused as exc:
                _auth_log(tool, exc.decision, sub=who.sub, tenant=who.tenant)
                raise
        except _Refused as exc:
            return error_result(exc.reason)
        return who

    async def list_builds(ctx: Context, status: Any = None, kind: Any = None, mine: Any = None,
                          limit: Any = None, extra: Any = None) -> CallToolResult:
        tool = "list_builds"
        who = await _viewer_gate(tool, ctx, extra)
        if isinstance(who, CallToolResult):
            return who
        try:
            st, mine_, lim = _check_list_args(status, mine, limit)
            kind_ = _check_kind(kind)
        except _Refused as exc:
            return error_result(exc.reason)
        _auth_log(tool, "allowed", sub=who.sub, tenant=who.tenant, role=who.role.value)
        settings = env.settings()
        try:
            builds, total = await anyio.to_thread.run_sync(_list, settings, who, st, kind_, mine_, lim)
        except Exception:  # noqa: BLE001
            log.error("mcp_tool_failed", extra={"tool": tool}, exc_info=True)
            return error_result(INTERNAL)
        truncated = total > len(builds)
        if not builds:
            sentence = "You haven't started any builds yet." if mine_ else "No builds match."
        else:
            sentence = (f"{len(builds)} build{'s' if len(builds) != 1 else ''}"
                        f"{' you started' if mine_ else ''}, newest first.")
            if truncated:
                sentence = f"{len(builds)} of {total} builds{' you started' if mine_ else ''}, newest first."
        data = {"builds": builds, "total": total, "truncated": truncated}
        return ok_result(sentence, data, data)

    async def _status(tool: str, ctx: Context, ident_value: Any, extra: Any, *, questions: bool) -> CallToolResult:
        who = await _viewer_gate(tool, ctx, extra)
        if isinstance(who, CallToolResult):
            return who
        _auth_log(tool, "allowed", sub=who.sub, tenant=who.tenant, role=who.role.value)
        if not isinstance(ident_value, str) or not ident_value.strip() or len(ident_value) > BUILD_ID_MAX:
            return error_result(NO_SUCH_BUILD)
        wanted = ident_value.strip()
        settings = env.settings()
        if questions and wanted.startswith("a_"):          # R4-D: a code question — its asker only
            try:
                found = await anyio.to_thread.run_sync(ask_tools.status_of_question, settings, who, wanted)
            except Exception:  # noqa: BLE001
                log.error("mcp_tool_failed", extra={"tool": tool}, exc_info=True)
                return error_result(INTERNAL)
            if found is None:
                return error_result(NO_SUCH_QUESTION)
            data, sentence = found
            return ok_result(sentence, data, data)
        try:
            found = await anyio.to_thread.run_sync(_get, settings, who, wanted)
        except Exception:  # noqa: BLE001
            log.error("mcp_tool_failed", extra={"tool": tool}, exc_info=True)
            return error_result(INTERNAL)
        if found is None:
            return error_result(NO_SUCH_BUILD)
        data, sentence = found
        return ok_result(sentence, data, data)

    async def get_status(ctx: Context, id: Any = None, extra: Any = None) -> CallToolResult:  # noqa: A002
        return await _status("get_status", ctx, id, extra, questions=True)

    async def get_build(ctx: Context, build_id: Any = None, extra: Any = None) -> CallToolResult:
        return await _status("get_build", ctx, build_id, extra, questions=False)

    async def start_build(ctx: Context, idea: Any = None, scope: Any = None,
                          extra: Any = None) -> CallToolResult:
        tool = "start_build"
        try:
            who, _raw = await _identify(env, ctx, tool)
        except _Refused as exc:
            return error_result(exc.reason)
        if not who.linked:
            _auth_log(tool, "unlinked", sub=who.sub, tenant=who.tenant)
            return error_result(UNLINKED)
        if not _role_at_least(who, Role.editor):
            _auth_log(tool, "below_editor", sub=who.sub, tenant=who.tenant, role=who.role.value)
            return error_result(BELOW_EDITOR)
        try:
            check_extra(extra)
            idea_, scope_ = _check_start_args(idea, scope)
        except _Refused as exc:
            _auth_log(tool, "bad_arguments", sub=who.sub, tenant=who.tenant)
            return error_result(exc.reason)
        if not ident.replay_cache.accept(who.jti):
            _auth_log(tool, "replay", sub=who.sub, tenant=who.tenant)
            return error_result(ident.REPLAYED)
        settings = env.settings()
        try:
            from code0.claude.policy import require_login

            await anyio.to_thread.run_sync(require_login, who.tenant, "mcp")
            out = await anyio.to_thread.run_sync(_start, settings, who, idea_, scope_)
        except AppError as exc:
            reason = (exc.detail or {}).get("reason") if isinstance(exc.detail, dict) else None
            decision = f"refused_{reason}" if exc.status == 409 and reason else f"refused_{exc.code}"
            _auth_log(tool, decision, sub=who.sub, tenant=who.tenant)
            return error_result(exc.message)
        except Exception:  # noqa: BLE001
            log.error("mcp_tool_failed", extra={"tool": tool}, exc_info=True)
            _auth_log(tool, "error", sub=who.sub, tenant=who.tenant)
            return error_result(INTERNAL)
        _auth_log(tool, "allowed", sub=who.sub, tenant=who.tenant, role=who.role.value,
                  build_id=out["build_id"])
        _run_created_hooks(out["build_id"])
        sentence = (f"Started build {out['build_id']}. code0 will message you in Slack when it "
                    "needs you or finishes.")
        return ok_result(sentence, out, out)

    return {"list_builds": list_builds, "get_status": get_status, "get_build": get_build,
            "start_build": start_build,
            **repo_tools.make_repo_tools(env), **ask_tools.make_ask_tools(env)}


TOOL_SPECS: dict[str, dict[str, Any]] = {
    "list_builds": {"description": LIST_DESCRIPTION, "schema": LIST_SCHEMA,
                    "annotations": ToolAnnotations(title="List code0 builds", read_only_hint=True)},
    "get_status": {"description": STATUS_DESCRIPTION, "schema": STATUS_SCHEMA,
                   "annotations": ToolAnnotations(title="Show a code0 build, change or question",
                                                  read_only_hint=True)},
    "get_build": {"description": GET_DESCRIPTION, "schema": GET_SCHEMA,
                  "annotations": ToolAnnotations(title="Show a code0 build", read_only_hint=True)},
    "start_build": {"description": START_DESCRIPTION, "schema": START_SCHEMA,
                    "annotations": ToolAnnotations(title="Start a code0 build", read_only_hint=False,
                                                   destructive_hint=False, idempotent_hint=False)},
    **repo_tools.TOOL_SPECS,
    **ask_tools.TOOL_SPECS,
}


def _accept_extra_arguments(tool) -> None:
    """The SDK silently drops arguments a function does not declare. Make the tool's argument model keep them and
    hand them to the handler as one dict, ``extra`` (the handler refuses the first one by name). A name the handler
    does declare (``ctx``, ``extra``, ``self``…) is still collected: ``extra`` never comes from a client field."""
    from pydantic import ConfigDict

    base = tool.fn_metadata.arg_model

    class _Args(base):  # type: ignore[valid-type, misc]
        model_config = ConfigDict(extra="allow", arbitrary_types_allowed=True)

        def model_dump_one_level(self) -> dict[str, Any]:
            kwargs = super().model_dump_one_level()
            unknown = dict(self.model_extra or {})
            if "extra" in self.model_fields_set:          # a client's own "extra" argument is an unknown one too
                unknown["extra"] = kwargs.get("extra")
            kwargs["extra"] = unknown
            return kwargs

    _Args.__name__ = base.__name__
    tool.fn_metadata.arg_model = _Args


def build_mcp_server(env: ToolEnv):
    """An ``MCPServer`` with the tools (untyped parameters + explicit input schemas)."""
    from mcp.server.mcpserver import MCPServer
    from mcp.server.mcpserver.tools import Tool

    handlers = make_tools(env)
    tools = []
    for name, fn in handlers.items():
        spec = TOOL_SPECS[name]
        tool = Tool.from_function(fn, name=name, description=spec["description"],
                                  annotations=spec["annotations"], structured_output=False)
        tool.parameters = spec["schema"]
        _accept_extra_arguments(tool)
        tools.append(tool)
    return MCPServer("code0", instructions=INSTRUCTIONS, tools=tools)


__all__ = ["make_tools", "build_mcp_server", "ToolEnv", "TOOL_SPECS", "upsert_person", "check_extra", "INSTRUCTIONS",
           "UNLINKED", "BELOW_EDITOR", "NO_SUCH_BUILD", "IDENTITY_HEADER"]
