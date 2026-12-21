"""Tenant Claude login logic (spec/api.md → Tenant settings; spec/capabilities/tenant-settings.md).

- The "this team can use Claude" gate is ``claude.policy.require_login`` (R2-D; ``require_claude_login``
  and ``login_source`` are gone).
- ``status`` / ``save_token`` / ``delete_token`` / ``check_login`` — the admin settings API.

The token is accepted only here, stored only through the configured ``TenantCredentialStore`` and never
logged or returned; ``tenant_settings`` keeps the metadata (set, who/when, last "Test login" result —
a fixed sentence, never CLI output).
"""

from __future__ import annotations

import re
import tempfile
import uuid
from datetime import datetime, timedelta
from typing import Any

from code0.claude import cli, onboarding
from code0.timefmt import iso
from code0.claude import policy
from code0.claude.credentials import NoClaudeLogin, get_credential_provider
from code0.claude.policy import NO_LOGIN_MESSAGE  # noqa: F401 — one definition (re-exported)
from code0.config import Settings, get_settings
from code0.db.engine import session_scope
from code0.db.models import TenantSettings, User, utcnow
from code0.errors import AppError
from code0.logging import get_logger
from code0.tenancy import tenant_pool

from .store import CredentialStoreError, get_store

log = get_logger("code0.tenants")

TOKEN_MIN, TOKEN_MAX = 20, 1000
CHECK_PROMPT = "Reply with exactly: OK"
CHECK_TIMEOUT_S = 60.0
CHECK_COOLDOWN = timedelta(seconds=60)
CHECK_OK = "Claude login works"
CHECK_AUTH = ("Claude isn't signed in with this login (the token is invalid, expired or revoked). "
              "Paste a fresh `claude setup-token` value.")
CHECK_NO_ANSWER = "Claude didn't answer"
_AUTH_RE = re.compile(r"(?i)(invalid api key|please run /login|not logged in|invalid bearer|"
                      r"oauth token.*(expired|revoked|invalid)|authentication_error|\b401\b)")


def store_error(e: CredentialStoreError) -> AppError:
    if e.code == "missing_secret":
        return AppError("conflict", e.message,
                        detail={"reason": "missing_secret"})
    return AppError("unavailable", e.message, status=503, detail={"reason": e.code})


# ---- status ----------------------------------------------------------------------------------------


def status(tenant: str, settings: Settings | None = None) -> dict[str, Any]:
    """``{store, source, shared, default_for_others, updated_at, updated_by: {name}|null,
    check: {ok, at, message}|null, problem}`` — never the token. ``problem`` is a plain sentence when the store can't be read (e.g.
    a wrong credentials key) so the admin page can still render and offer "save again"."""
    settings = settings or get_settings()
    with session_scope() as s:
        row = s.get(TenantSettings, tenant)
        by = s.get(User, row.claude_token_updated_by) if row and row.claude_token_updated_by else None
        meta = {
            "set": bool(row and row.claude_token_set),
            "updated_at": iso(row.claude_token_updated_at) if row else None,
            "updated_by": {"name": by.name or by.email} if by is not None else None,
            "check": ({"ok": bool(row.check_ok), "at": iso(row.check_at),
                       "message": row.check_message or ""}
                      if row is not None and row.check_ok is not None else None),
        }
    problem = None
    summary = policy.describe(tenant)
    source = summary.source
    if meta["set"] and settings.credentials_store != "env":
        try:     # can the saved login still be read? (a wrong credentials key → "save again")
            get_credential_provider(settings).env_for_pool(tenant_pool(tenant))
        except CredentialStoreError as e:
            problem = e.message
        except NoClaudeLogin:
            pass
    return {"store": settings.credentials_store, "source": source,
            "shared": summary.shared, "default_for_others": summary.default_for_others,
            "updated_at": meta["updated_at"], "updated_by": meta["updated_by"],
            "check": meta["check"], "problem": problem}


# ---- save / delete ---------------------------------------------------------------------------------


def clean_token(token: Any) -> str:
    """Surrounding whitespace (a pasted newline) is dropped; then 20–1000 chars, none of them
    whitespace. The message never echoes the value."""
    if not isinstance(token, str):
        raise AppError("validation", "Paste the token as text.", detail={"field": "token"})
    token = token.strip()
    if not TOKEN_MIN <= len(token) <= TOKEN_MAX or any(c.isspace() for c in token):
        raise AppError("validation", f"Paste the whole token: {TOKEN_MIN}–{TOKEN_MAX} characters with "
                                     "no spaces or line breaks.",
                       detail={"field": "token", "length": len(token)})
    return token


def _require_store(settings: Settings):
    store = get_store(settings)
    if store is None:
        raise AppError("conflict", "This code0 keeps only the owner's Claude login "
                                   "(CODE0_CREDENTIALS_STORE=env) — ask the operator to switch to "
                                   "per-team logins.", detail={"reason": "store_env"})
    return store


def _meta(tenant: str, user_id: uuid.UUID | None, *, is_set: bool) -> None:
    with session_scope() as s:
        row = s.get(TenantSettings, tenant, with_for_update=True)
        if row is None:
            row = TenantSettings(tenant=tenant)
            s.add(row)
        row.claude_token_set = is_set
        row.claude_token_updated_at = utcnow()
        row.claude_token_updated_by = user_id
        row.check_ok = row.check_at = row.check_message = None   # a new login hasn't been tested


def save_token(tenant: str, token: Any, user_id: uuid.UUID | None,
               settings: Settings | None = None) -> dict[str, Any]:
    settings = settings or get_settings()
    token = clean_token(token)
    store = _require_store(settings)
    try:
        store.put(tenant, token)
    except CredentialStoreError as e:
        raise store_error(e) from None
    _meta(tenant, user_id, is_set=True)
    log.info("claude_login_saved", extra={"tenant": tenant, "store": store.name,
                                          "by": str(user_id) if user_id else None})
    return status(tenant, settings)


def delete_token(tenant: str, user_id: uuid.UUID | None,
                 settings: Settings | None = None) -> dict[str, Any]:
    settings = settings or get_settings()
    store = _require_store(settings)
    try:
        store.delete(tenant)
    except CredentialStoreError as e:
        raise store_error(e) from None
    _meta(tenant, user_id, is_set=False)
    log.info("claude_login_removed", extra={"tenant": tenant, "store": store.name,
                                            "by": str(user_id) if user_id else None})
    return status(tenant, settings)


# ---- "Test login" ----------------------------------------------------------------------------------


def _claim_check_slot(tenant: str) -> None:
    """At most one check per tenant per 60 s, across processes (row lock + ``check_at``)."""
    now = utcnow()
    with session_scope() as s:
        row = s.get(TenantSettings, tenant, with_for_update=True)
        if row is None:
            row = TenantSettings(tenant=tenant)
            s.add(row)
        if row.check_at is not None and now - row.check_at < CHECK_COOLDOWN:
            raise AppError("conflict", "Try again in a minute.", detail={"reason": "check_cooldown"})
        row.check_at = now


def _record_check(tenant: str, ok: bool, message: str) -> None:
    with session_scope() as s:
        row = s.get(TenantSettings, tenant, with_for_update=True)
        if row is None:
            row = TenantSettings(tenant=tenant)
            s.add(row)
        row.check_ok = ok
        row.check_at = utcnow()
        row.check_message = message


def check_reply(res: cli.JsonResult) -> tuple[bool, str]:
    """A fixed sentence for the outcome — never the CLI's own text (it could echo the token)."""
    if res.ok and res.result_text.strip():
        return True, CHECK_OK
    text = "\n".join(filter(None, [res.result_text, res.stderr_tail]))
    if res.error not in ("cli_missing", "timeout") and _AUTH_RE.search(text):
        return False, CHECK_AUTH
    return False, CHECK_NO_ANSWER


def check_login(tenant: str, settings: Settings | None = None) -> dict[str, Any]:
    """One ``claude -p "Reply with exactly: OK"`` (kind ``credential_check``, no tools, 60 s) with the
    tenant's credential env — the token travels in the child's env only, never on argv or stdin."""
    settings = settings or get_settings()
    decision = policy.require_login(tenant, "check")   # a shared-login team is refused here (409)
    try:
        cred_env = get_credential_provider(settings).env_for_pool(decision.pool)
    except NoClaudeLogin as e:
        raise AppError("conflict", e.reason, detail={"reason": "no_claude_login"}) from None
    except CredentialStoreError as e:
        raise store_error(e) from None
    _claim_check_slot(tenant)
    env = cli.child_env(tenant, settings, credential_env=cred_env)
    onboarding.ensure_onboarded(env)  # fresh HOME + token alone → "Not logged in" otherwise
    with tempfile.TemporaryDirectory(prefix="code0-credcheck-") as cwd:
        res = cli.run_json(CHECK_PROMPT, argv=cli.intake_argv(settings), cwd=cwd, env=env,
                           kind="credential_check", timeout_s=CHECK_TIMEOUT_S)
    ok, message = check_reply(res)
    _record_check(tenant, ok, message)
    log.info("claude_login_checked", extra={"tenant": tenant, "ok": ok})
    return {"ok": ok, "message": message}
