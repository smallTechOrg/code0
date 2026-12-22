"""The Claude login policy — which Claude login a call runs on, and whether it may run at all
(spec/architecture.md → "The Claude login policy").

R2's only policy is ``OwnerFallbackPolicy``: a tenant with its own saved login uses it; every other tenant
(and the owner tenant) uses the **owner login**. Reads at most two ``tenant_settings`` rows and the
settings — never the credential store, never a secret value. Every start path calls ``require_login`` (R2-D).
"""

from __future__ import annotations

from collections.abc import Collection
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Iterator, Literal, Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session

from code0.config import Settings, get_settings
from code0.db.engine import session_scope
from code0.db.models import TenantSettings
from code0.errors import AppError
from code0.logging import get_logger
from code0.tenancy import OWNER_POOL, tenant_pool

log = get_logger("code0.claude")

Kind = Literal["intake", "build", "iterate", "retry", "mcp", "check", "repo", "ask"]
Source = Literal["tenant", "owner", "none"]

NO_LOGIN_MESSAGE = "No Claude login for this team yet — a code0 admin can add one in Settings."
CHECK_SHARED = ("Test login checks your team's own Claude login. Your team uses smallTech's shared "
                "login.")


@dataclass(frozen=True)
class LoginDecision:
    tenant: str
    source: Source               # the tenant's own login | the owner login | nothing usable
    pool: str | None             # OWNER_POOL | tenant_pool(tenant); None <=> source == "none"
    shared: bool                 # source == "owner" and tenant != owner tenant
    allowed: bool
    reason: str | None = None    # the plain sentence when not allowed


@dataclass(frozen=True)
class LoginSummary:
    source: Source               # "tenant" whenever this tenant has its own saved login
    shared: bool
    default_for_others: bool     # tenant == owner tenant


class ClaudeLoginPolicy(Protocol):
    name: str

    def decide(self, tenant: str, kind: Kind, *, session: Session | None = None) -> LoginDecision: ...

    def pools(self, session: Session, tenants: Collection[str]) -> dict[str, str]: ...


@contextmanager
def _use(session: Session | None) -> Iterator[Session]:
    if session is not None:
        yield session
    else:
        with session_scope() as s:
            yield s


def _flag(s: Session, tenant: str) -> bool:
    row = s.get(TenantSettings, tenant)
    return bool(row and row.claude_token_set)


class OwnerFallbackPolicy:
    name = "owner_fallback"

    def __init__(self, settings: Settings | None = None):
        self._settings = settings

    def __repr__(self) -> str:
        return "OwnerFallbackPolicy()"

    def _s(self) -> Settings:
        return self._settings or get_settings()

    def decide(self, tenant: str, kind: Kind, *, session: Session | None = None) -> LoginDecision:
        settings = self._s()
        owner = settings.owner_tenant
        has_store = settings.credentials_store != "env"
        with _use(session) as s:
            # 1. owner login configured?
            token = settings.claude_code_oauth_token
            owner_ok = (settings.is_local or bool(token and token.get_secret_value())
                        or (has_store and _flag(s, owner)))
            # 3. the tenant's own saved login (the owner tenant is always rule 2)
            own = tenant != owner and has_store and _flag(s, tenant)
        if tenant == owner:
            return self._owner(tenant, owner_ok, shared=False)
        if own:
            return LoginDecision(tenant, "tenant", tenant_pool(tenant), False, True)
        if kind == "check" and owner_ok:
            # a team on the shared login may not exercise the owner's login (only when there is one;
            # with no owner login at all the fallback team gets ``none`` like everyone else)
            return LoginDecision(tenant, "owner", OWNER_POOL, True, False, CHECK_SHARED)
        return self._owner(tenant, owner_ok, shared=True)

    @staticmethod
    def _owner(tenant: str, owner_ok: bool, *, shared: bool) -> LoginDecision:
        if owner_ok:
            return LoginDecision(tenant, "owner", OWNER_POOL, shared, True)
        return LoginDecision(tenant, "none", None, False, False, NO_LOGIN_MESSAGE)

    def pools(self, session: Session, tenants: Collection[str]) -> dict[str, str]:
        settings = self._s()
        owner = settings.owner_tenant
        own: set[str] = set()
        candidates = [t for t in set(tenants) if t != owner]
        if candidates and settings.credentials_store != "env":
            own = set(session.execute(
                select(TenantSettings.tenant).where(TenantSettings.tenant.in_(candidates),
                                                    TenantSettings.claude_token_set.is_(True))
            ).scalars())
        return {t: (tenant_pool(t) if t in own else OWNER_POOL) for t in tenants}


_policy: ClaudeLoginPolicy | None = None


def get_policy() -> ClaudeLoginPolicy:
    global _policy
    if _policy is None:
        _policy = OwnerFallbackPolicy()
    return _policy


def set_policy(policy: ClaudeLoginPolicy | None) -> None:
    """Tests: install a policy; ``None`` restores the default."""
    global _policy
    _policy = policy


def reset_policy() -> None:
    set_policy(None)


def require_login(tenant: str, kind: Kind) -> LoginDecision:
    """The decision, or 409 ``conflict`` with its reason (``no_claude_login`` when there is no login at
    all, else ``claude_login_refused``). Never reads a secret."""
    decision = get_policy().decide(tenant, kind)
    if not decision.allowed:
        reason = "no_claude_login" if decision.source == "none" else "claude_login_refused"
        log.info("claude_login_refused", extra={"tenant": tenant, "kind": kind, "reason": reason})
        raise AppError("conflict", decision.reason or NO_LOGIN_MESSAGE, detail={"reason": reason})
    return decision


def describe(tenant: str, *, session: Session | None = None) -> LoginSummary:
    """What the UI shows: ``source`` is ``tenant`` whenever the tenant has its own saved login."""
    settings = get_settings()
    owner = settings.owner_tenant
    with _use(session) as s:
        own = settings.credentials_store != "env" and _flag(s, tenant)
        decision = get_policy().decide(tenant, "build", session=s)
    source: Source = "tenant" if own else decision.source
    return LoginSummary(source=source, shared=decision.shared, default_for_others=tenant == owner)
