"""Repo changes over MCP (Round 2 R4, slice R4-B; spec/api.md → "Round 2 R4 — Zer0 MCP tools"; spec/architecture.md
→ "Repo changes from Zer0").

- ``start_repo_change`` (editor) — ``repo.service.start_change(…, notify=True, origin="mcp")`` as the person; a bare
  repo name means ``<the team's GitHub org>/<name>``.
- ``approve_repo_change`` (editor; Zer0 shows its Confirm and runs the call as the presser) — approves exactly the
  plan version the person saw, with the approver's own ``github:code.write`` borrow; never anything else.
- ``publish_repo_change`` (editor) — ``repo.publish.run_once`` inside the call, as the presser (they become the
  change's ``acting_user_id`` when their borrow works).

Every tool acts as the person keyed by (``tenant``, ``sub``) in the identity's tenant. A change of another tenant, an
app build and an unknown id all answer the same "No such change.". The identity's ``jti`` is spent before any
change-specific check; the raw identity header is only used for a possible delegation exchange (never logged or
stored). Helpers: ``github_person``, ``github_refusal``, ``resolve_repo``.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any

import anyio
from mcp.server.mcpserver import Context
from mcp_types import CallToolResult, ToolAnnotations

from code0.auth import scope
from code0.db.engine import session_scope
from code0.db.models import Build, BuildKind, BuildStatus, RepoChange, Role, User
from code0.errors import AppError
from code0.github import access, delegations
from code0.github.exchange import SCOPE_CODE_WRITE, SCOPE_READ, GitHubAccessError
from code0.logging import get_logger
from code0.repo import publish, service

from . import identity as ident

log = get_logger("code0.zer0")

NO_SUCH_CHANGE = "No such change."
BELOW_EDITOR = "You need editor access to code0 to change repos. Ask a Zer0 admin."
BAD_REPO = "Give the repo as owner/name, or just its name in your team's GitHub organisation."
BAD_VERSION = "plan_version must be a whole number of 1 or more."
NOT_AWAITING = "This plan isn't waiting for approval."
PLAN_CHANGED = "The plan changed — check the change's status for the new version."
NOTHING_TO_PUBLISH = "Nothing to publish."
PUBLISH_BUSY = "code0 is already opening the pull request. Ask for the status in a minute."
INTERNAL = "code0 hit an internal error. Try again in a minute."
REPO_MAX = 140
CHANGE_ID_MAX = 64
BARE_RE = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
PUBLISH_BUDGET_S = 120

START_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "repo": {"type": "string", "maxLength": REPO_MAX,
                 "description": "The GitHub repository as owner/name, or just its name in the team's organisation."},
        "request": {"type": "string",
                    "description": "The change to make, in the person's words (10–4000 characters)."},
    },
    "required": ["repo", "request"],
    "additionalProperties": False,
}
APPROVE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "change_id": {"type": "string", "maxLength": CHANGE_ID_MAX, "description": "A code0 change id, b_…."},
        "plan_version": {"type": "integer", "minimum": 1,
                         "description": "The plan version the person saw (from get_status)."},
    },
    "required": ["change_id", "plan_version"],
    "additionalProperties": False,
}
PUBLISH_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"change_id": {"type": "string", "maxLength": CHANGE_ID_MAX,
                                 "description": "A code0 change id, b_…."}},
    "required": ["change_id"],
    "additionalProperties": False,
}

START_DESCRIPTION = (
    "Change an existing GitHub repository of the asking person's team. code0 reads the repo and writes a plan; the "
    "person approves it in code0 or by asking Zer0 to approve it; then code0 makes the change on its own branch, "
    "runs the repo's tests and opens a pull request. It never pushes to the main branch and never merges. Give the "
    "repo as owner/name (or just its name) and the change in the person's words.")
APPROVE_DESCRIPTION = (
    "Approve the plan of a code0 repo change so code0 starts the work. Needs the change id and the plan_version "
    "from get_status: only the plan version the person saw is approved.")
PUBLISH_DESCRIPTION = (
    "Open the pull request of a finished code0 repo change that is waiting to publish (for example when code0's "
    "GitHub access for the approver ran out).")


def _annotations(title: str) -> ToolAnnotations:
    return ToolAnnotations(title=title, read_only_hint=False, destructive_hint=False, idempotent_hint=False)


TOOL_SPECS: dict[str, dict[str, Any]] = {
    "start_repo_change": {"description": START_DESCRIPTION, "schema": START_SCHEMA,
                          "annotations": _annotations("Change a repo with code0")},
    "approve_repo_change": {"description": APPROVE_DESCRIPTION, "schema": APPROVE_SCHEMA,
                            "annotations": _annotations("Approve code0's plan")},
    "publish_repo_change": {"description": PUBLISH_DESCRIPTION, "schema": PUBLISH_SCHEMA,
                            "annotations": _annotations("Open code0's pull request")},
}


# ---- shared helpers -----------------------------------------------------------------------------------------


def github_refusal(e: GitHubAccessError) -> str:
    """The MCP sentence for a GitHub access error (spec/api.md → "GitHub for the person"; ``<z>`` = Zer0's own
    sentence, when it gave one)."""
    said = f" Zer0 says: {e.zer0_message}" if e.zer0_message else ""
    return {
        "not_configured": "GitHub via Zer0 isn't set up for this code0 yet.",
        "no_delegation": "code0 couldn't get GitHub access for you from Zer0. Ask again.",
        "not_connected": f"Connect GitHub for your team in Zer0 first.{said}",
        "scope": f"Your team's Zer0 admin needs to allow this for code0 on GitHub.{said}",
        "unavailable": "GitHub or Zer0 is unavailable right now. Try again in a minute.",
        "refused": "code0 couldn't get GitHub access for you.",
    }.get(e.reason, "code0 couldn't get GitHub access for you.")


def _bad_repo() -> AppError:
    return AppError("validation", BAD_REPO, detail={"field": "repo"})


def resolve_repo(raw: Any, account: str | None) -> str:
    """``owner/name`` as given, or a bare ``name`` → ``<account>/<name>`` (the borrowed token's
    ``github_account``). Anything else → a validation ``AppError`` with the MCP sentence."""
    if not isinstance(raw, str) or not raw.strip() or len(raw) > REPO_MAX:
        raise _bad_repo()
    text = raw.strip()
    if service.REPO_RE.match(text) and text.partition("/")[2] not in (".", ".."):
        return text
    if BARE_RE.match(text) and text not in (".", "..") and account:
        return f"{account}/{text}"
    raise _bad_repo()


def _check_repo_shape(raw: Any) -> str:
    """The shape check that needs no GitHub: refused before any exchange or clone."""
    if not isinstance(raw, str) or not raw.strip() or len(raw) > REPO_MAX:
        raise _bad_repo()
    text = raw.strip()
    full = service.REPO_RE.match(text) and text.partition("/")[2] not in (".", "..")
    if not full and not (BARE_RE.match(text) and text not in (".", "..")):
        raise _bad_repo()
    return text


def github_person(session, who: ident.Zer0Identity, raw_identity: str | None) -> User:
    """The person's ``users`` row (created if absent, keyed by (``tenant``, ``sub``)), with a usable Zer0 delegation
    stored for them: their stored one (> 10 min left) or this call's identity exchanged for a 30-minute one
    (``delegations.ensure_for_identity``). Raises ``GitHubAccessError``."""
    from . import tools

    user_id = tools.upsert_person(session, who)
    user = session.get(User, user_id)
    session.refresh(user)
    delegations.ensure_for_identity(session, user, raw_identity or "")
    return user


# ---- the work (sync; run in a worker thread) ----------------------------------------------------------------


def _start(settings, who: ident.Zer0Identity, raw_identity: str | None, repo: str, request: str) -> dict[str, Any]:
    from code0.claude import policy

    from . import tools

    policy.require_login(who.tenant, "repo")
    with session_scope() as s:
        user = github_person(s, who, raw_identity)
        if not service.REPO_RE.match(repo):          # a bare name: the team's org comes from a cached borrow
            token = access.get_access(settings).borrow(s, user, [SCOPE_READ])
            repo = resolve_repo(repo, token.account)
        s.commit()                                   # the delegation outlives a refused or failed start
        build = service.start_change(s, user, repo, request, notify=True, origin="mcp")
        s.flush()
        rc = s.get(RepoChange, build.id)
        return {"change_id": build.id, "url": tools.build_url(settings, build.id), "status": build.status,
                "state": "planning", "repo": rc.repo_full_name if rc is not None else repo}


def _change_or_none(s, who: ident.Zer0Identity, change_id: Any, *, for_update: bool = False) -> Build | None:
    if not isinstance(change_id, str) or not change_id.strip() or len(change_id) > CHANGE_ID_MAX:
        return None
    build = scope.tenant_build_or_none(s, who.tenant, change_id.strip(), for_update=for_update)
    if build is None or build.kind != BuildKind.repo_change.value:
        return None
    return build


def _valid_change_id(change_id: Any) -> bool:
    return isinstance(change_id, str) and bool(change_id.strip()) and len(change_id) <= CHANGE_ID_MAX


def _approve(settings, who: ident.Zer0Identity, raw_identity: str | None, change_id: Any,
             plan_version: int) -> dict[str, Any] | None:
    from . import tools

    with session_scope() as s:
        build = _change_or_none(s, who, change_id)
        if build is None:
            return None
        rc = s.get(RepoChange, build.id)
        if build.status != BuildStatus.awaiting_approval.value:      # cheap checks first: no exchange for these
            raise AppError("conflict", NOT_AWAITING, detail={"reason": "not_awaiting"})
        if rc is None or plan_version != (rc.plan_version or 0):
            raise AppError("conflict", PLAN_CHANGED, detail={"reason": "plan_changed"})
        build_id = build.id
        user = github_person(s, who, raw_identity)
        s.commit()                                   # keep the delegation even if the approval is refused
        build = _change_or_none(s, who, build_id, for_update=True)
        if build is None:
            return None
        try:
            service.approve_plan(s, build, user, plan_version)
        except AppError as exc:
            reason = (exc.detail or {}).get("reason") if isinstance(exc.detail, dict) else None
            if reason == "not_awaiting":
                raise AppError("conflict", NOT_AWAITING, detail={"reason": reason}) from None
            if reason == "plan_changed":
                raise AppError("conflict", PLAN_CHANGED, detail={"reason": reason}) from None
            raise
        s.flush()
        return {"change_id": build.id, "url": tools.build_url(settings, build.id), "status": build.status,
                "state": "working", "approved_plan_version": plan_version}


def _publish_gate(who: ident.Zer0Identity, raw_identity: str | None, change_id: Any):
    """→ ``(build_id, person_id)`` or ``None`` (no such change); raises for a change that isn't publishing."""
    with session_scope() as s:
        build = _change_or_none(s, who, change_id)
        if build is None:
            return None
        if build.status != BuildStatus.publishing.value:
            raise AppError("conflict", NOTHING_TO_PUBLISH, detail={"reason": "nothing_to_publish"})
        user = github_person(s, who, raw_identity)
        s.commit()                                   # keep the delegation even if the borrow below is refused
        # the presser's own access, up front: a lapsed or refused one is a sentence, not a recorded publish error
        access.get_access().borrow(s, user, [SCOPE_CODE_WRITE])
        return build.id, user.id


def _publish_result(settings, build_id: str) -> dict[str, Any]:
    from code0.builds.routes import repo_state

    from . import tools

    with session_scope() as s:
        build, rc = s.get(Build, build_id), s.get(RepoChange, build_id)
        pr = ({"number": rc.pr_number, "url": rc.pr_url, "draft": bool(rc.pr_draft)}
              if rc is not None and rc.pr_number is not None else None)
        return {"change_id": build.id, "url": tools.build_url(settings, build.id), "status": build.status,
                "state": repo_state(build, rc), "pr": pr, "publish_error": rc.publish_error if rc else None}


# ---- the tools ----------------------------------------------------------------------------------------------


def make_repo_tools(env) -> dict[str, Callable[..., Any]]:
    """The three handlers (``tools.make_tools`` merges them). Parameters are untyped on purpose, like the Phase 4
    tools: the checks here are the only validator."""
    from . import tools as T

    async def _gate(tool: str, ctx: Context | None, extra: dict[str, Any] | None = None):
        """identity → linked → role (editor) → unknown arguments. → ``(who, raw)``, or a ``CallToolResult``
        refusal."""
        try:
            who, raw = await T._identify(env, ctx, tool)
        except T._Refused as exc:
            return T.error_result(exc.reason)
        if not who.linked:
            T._auth_log(tool, "unlinked", sub=who.sub, tenant=who.tenant)
            return T.error_result(T.UNLINKED)
        if not T._role_at_least(who, Role.editor):
            T._auth_log(tool, "below_editor", sub=who.sub, tenant=who.tenant, role=who.role.value)
            return T.error_result(BELOW_EDITOR)
        try:
            T.check_extra(extra)
        except T._Refused as exc:
            T._auth_log(tool, exc.decision, sub=who.sub, tenant=who.tenant)
            return T.error_result(exc.reason)
        return who, raw

    def _spend_jti(tool: str, who: ident.Zer0Identity) -> CallToolResult | None:
        if not ident.replay_cache.accept(who.jti):
            T._auth_log(tool, "replay", sub=who.sub, tenant=who.tenant)
            return T.error_result(ident.REPLAYED)
        return None

    def _refusal(tool: str, who: ident.Zer0Identity, exc: Exception) -> CallToolResult:
        if isinstance(exc, GitHubAccessError):
            T._auth_log(tool, f"refused_{exc.reason}", sub=who.sub, tenant=who.tenant)
            return T.error_result(github_refusal(exc))
        assert isinstance(exc, AppError)
        detail = exc.detail if isinstance(exc.detail, dict) else {}
        reason = detail.get("reason")
        T._auth_log(tool, f"refused_{reason}" if reason else f"refused_{exc.code}", sub=who.sub, tenant=who.tenant)
        return T.error_result(exc.message)

    def _failed(tool: str, who: ident.Zer0Identity) -> CallToolResult:
        log.error("mcp_tool_failed", extra={"tool": tool}, exc_info=True)
        T._auth_log(tool, "error", sub=who.sub, tenant=who.tenant)
        return T.error_result(INTERNAL)

    def _dispatch_soon() -> None:
        try:
            from code0.builds import tick

            tick.dispatch_soon()
        except Exception:  # noqa: BLE001 — the tick / loops pick the build up anyway
            log.error("dispatch_soon_failed", exc_info=True)

    async def start_repo_change(ctx: Context, repo: Any = None, request: Any = None,
                                extra: Any = None) -> CallToolResult:
        tool = "start_repo_change"
        gated = await _gate(tool, ctx, extra)
        if isinstance(gated, CallToolResult):
            return gated
        who, raw = gated
        try:
            repo_ = _check_repo_shape(repo)
            request_ = service.validate_request(request)
        except AppError as exc:
            T._auth_log(tool, "bad_arguments", sub=who.sub, tenant=who.tenant)
            return T.error_result(exc.message)
        refused = _spend_jti(tool, who)
        if refused is not None:
            return refused
        settings = env.settings()
        try:
            out = await anyio.to_thread.run_sync(_start, settings, who, raw, repo_, request_)
        except (GitHubAccessError, AppError) as exc:
            return _refusal(tool, who, exc)
        except Exception:  # noqa: BLE001
            return _failed(tool, who)
        T._auth_log(tool, "allowed", sub=who.sub, tenant=who.tenant, role=who.role.value, build_id=out["change_id"])
        _dispatch_soon()
        sentence = (f"Started change {out['change_id']} on {out['repo']}. code0 is reading the repo and will "
                    "message you in Slack when the plan is ready to approve.")
        return T.ok_result(sentence, out, out)

    async def approve_repo_change(ctx: Context, change_id: Any = None, plan_version: Any = None,
                                  extra: Any = None) -> CallToolResult:
        tool = "approve_repo_change"
        gated = await _gate(tool, ctx, extra)
        if isinstance(gated, CallToolResult):
            return gated
        who, raw = gated
        if isinstance(plan_version, bool) or not isinstance(plan_version, int) or plan_version < 1:
            T._auth_log(tool, "bad_arguments", sub=who.sub, tenant=who.tenant)
            return T.error_result(BAD_VERSION)
        if not _valid_change_id(change_id):
            T._auth_log(tool, "bad_arguments", sub=who.sub, tenant=who.tenant)
            return T.error_result(NO_SUCH_CHANGE)
        refused = _spend_jti(tool, who)
        if refused is not None:
            return refused
        settings = env.settings()
        try:
            out = await anyio.to_thread.run_sync(_approve, settings, who, raw, change_id, plan_version)
        except (GitHubAccessError, AppError) as exc:
            return _refusal(tool, who, exc)
        except Exception:  # noqa: BLE001
            return _failed(tool, who)
        if out is None:
            T._auth_log(tool, "refused_no_such_change", sub=who.sub, tenant=who.tenant)
            return T.error_result(NO_SUCH_CHANGE)
        T._auth_log(tool, "allowed", sub=who.sub, tenant=who.tenant, role=who.role.value, build_id=out["change_id"])
        _dispatch_soon()
        sentence = (f"Approved plan version {plan_version} of {out['change_id']}. code0 is making the change and "
                    "will message you when the pull request is open.")
        return T.ok_result(sentence, out, out)

    async def publish_repo_change(ctx: Context, change_id: Any = None, extra: Any = None) -> CallToolResult:
        tool = "publish_repo_change"
        gated = await _gate(tool, ctx, extra)
        if isinstance(gated, CallToolResult):
            return gated
        who, raw = gated
        if not _valid_change_id(change_id):
            T._auth_log(tool, "bad_arguments", sub=who.sub, tenant=who.tenant)
            return T.error_result(NO_SUCH_CHANGE)
        refused = _spend_jti(tool, who)
        if refused is not None:
            return refused
        settings = env.settings()
        try:
            gate = await anyio.to_thread.run_sync(_publish_gate, who, raw, change_id)
            if gate is None:
                T._auth_log(tool, "refused_no_such_change", sub=who.sub, tenant=who.tenant)
                return T.error_result(NO_SUCH_CHANGE)
            build_id, user_id = gate
            outcome = await anyio.to_thread.run_sync(
                lambda: publish.run_once(build_id, user_id=user_id, budget_s=PUBLISH_BUDGET_S))
            out = await anyio.to_thread.run_sync(_publish_result, settings, build_id)
        except (GitHubAccessError, AppError) as exc:
            return _refusal(tool, who, exc)
        except Exception:  # noqa: BLE001
            return _failed(tool, who)
        decision = {"opened": "allowed", "busy": "busy", "cancelled": "cancelled"}.get(outcome.status,
                                                                                         f"refused_{outcome.status}")
        T._auth_log(tool, decision, sub=who.sub, tenant=who.tenant, role=who.role.value, build_id=build_id)
        if outcome.status == "opened":
            pr = out["pr"] or {}
            return T.ok_result(f"Opened pull request #{pr.get('number')}: {pr.get('url')}", out, out)
        if outcome.status == "busy":
            return T.ok_result(PUBLISH_BUSY, out, out)
        if outcome.status == "cancelled":
            return T.ok_result(publish.CANCELLED, out, out)
        return T.error_result(outcome.message or out.get("publish_error") or publish.INTERNAL)

    return {"start_repo_change": start_repo_change, "approve_repo_change": approve_repo_change,
            "publish_repo_change": publish_repo_change}


__all__ = ["make_repo_tools", "TOOL_SPECS", "github_person", "github_refusal", "resolve_repo"]
