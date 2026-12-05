"""Origin guard on the code0 service (Phase 5, B1; spec/api.md → "Origin guard", spec/architecture.md
→ "Demos on their own origin").

Pure ASGI, before routing: for ``/api/``, ``/internal/`` and non-GET ``/auth/`` requests, refuse with 403
``forbidden`` "This request came from another site." when the browser says the request is cross-site.

**5A stub → 5B**: a pass-through, installed by ``main.py`` outside the body cap and inside the request
log so its refusals are logged as requests.
"""

from __future__ import annotations


class OriginGuardMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        await self.app(scope, receive, send)
