"""Tenants and Claude login pools (spec/architecture.md → "Multi-tenant (Round 2 R2)").

A tenant is a Zer0 tenant slug (exactly zer0 ``Roles.validSlug``); code0 keeps no tenant table. A
**pool** is one Claude login: ``owner`` (the owner login, shared by the owner tenant and every tenant
without its own login) or ``tenant:<slug>``.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover
    from code0.config import Settings

SLUG_RE = re.compile(r"[a-z0-9][a-z0-9-]{1,30}")
OWNER_POOL = "owner"
SLUG_HINT = "Enter a team id: 2–31 lowercase letters, digits or dashes, starting with a letter or digit."


def valid_slug(value: object) -> bool:
    """True for a Zer0 tenant slug (2–31 chars: ``[a-z0-9][a-z0-9-]{1,30}``); anything else, False."""
    return isinstance(value, str) and SLUG_RE.fullmatch(value) is not None


def tenant_pool(tenant: str) -> str:
    return "tenant:" + tenant


def owner_tenant(settings: "Settings | None" = None) -> str:
    """The owner tenant (``CODE0_ZER0_TENANT``): the tenant whose Claude login is the owner login."""
    if settings is None:
        from code0.config import get_settings

        settings = get_settings()
    return settings.zer0_tenant
