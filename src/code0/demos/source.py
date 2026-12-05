"""Where the demos app learns what to serve (Phase 5, B1/B2; spec/architecture.md → Interfaces →
"demos/source.py", "Demos on their own origin").

**5A stub → 5B** (``HttpDemoSource``, ``LocalProcessTokenProvider``, ``GrantedBundleStorage``) and 5D
(``MetadataIdTokenProvider``). The signatures are fixed; the bodies raise ``NotImplementedError`` until
the owning slice replaces them.

DB-free by design: the demos app imports this module and must never load the DB engine or a driver
(``tests/unit/demos/test_demos_no_db.py``, 5B). The service decides what is demoable
(``GET /internal/demos/{id}``); this module only asks it over HTTP.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol

from code0.storage.base import Grant, GrantMethod, StorageError

DemoKind = Literal["main", "partial"]

_PENDING = "Phase 5 stub: implemented by a later slice"


class DemoSourceError(Exception):
    """The service (or the token behind the call) is unreachable → the demos app answers its 503
    "Demos are unavailable right now" page."""


@dataclass(frozen=True)
class DemoTarget:
    """What ``/apps/<build_id>/`` serves now: ``ref`` None = ``main``, else a gated commit's sha
    (``kind="partial"``); ``bundle`` = a short-lived GET grant for the build's code (only when asked)."""
    build_id: str
    ref: str | None
    kind: DemoKind
    bundle: Grant | None


class DemoSource(Protocol):
    async def resolve(self, build_id: str, *, with_bundle: bool) -> DemoTarget | None: ...  # None = no demo


class IdTokenProvider(Protocol):
    async def token(self) -> str: ...  # cached until 5 min before expiry; raises DemoSourceError


class HttpDemoSource:
    """The only production ``DemoSource`` (also used locally, 5B):
    ``GET {internal_url}/internal/demos/{id}?bundle=0|1`` with ``Authorization: Bearer <tokens.token()>``."""

    def __init__(self, internal_url: str, tokens: IdTokenProvider, transport: Any = None):
        self.internal_url = internal_url.rstrip("/")
        self.tokens = tokens
        self.transport = transport

    async def resolve(self, build_id: str, *, with_bundle: bool) -> DemoTarget | None:
        raise NotImplementedError(_PENDING)


class MetadataIdTokenProvider:
    """5D: a Google ID token of the demos service's SA from the Cloud Run metadata server
    (``audience`` = ``CODE0_INTERNAL_URL``; ``GCE_METADATA_HOST``-aware)."""

    def __init__(self, audience: str, transport: Any = None):
        self.audience = audience
        self.transport = transport

    async def token(self) -> str:
        raise NotImplementedError(_PENDING)


class LocalProcessTokenProvider:
    """5B: the per-process random local token (``CODE0_ENV=local``, in-process demos only)."""

    async def token(self) -> str:
        raise NotImplementedError(_PENDING)


class GrantedBundleStorage:
    """``Storage`` adapter over ``target.bundle`` for ``launcher.prepare``: ``get_file(_, dest)``
    downloads the granted bundle (600 s timeout); every other method raises ``StorageError``."""

    def __init__(self, target: DemoTarget, transport: Any = None):
        self.target = target
        self.transport = transport

    def get_file(self, key: str, dest: Path) -> bool:
        raise NotImplementedError(_PENDING)

    def _refuse(self, *_args: Any, **_kwargs: Any) -> Any:
        raise StorageError("the demos app can only download its granted bundle")

    def append_log(self, build_id: str, line: str) -> None:
        self._refuse()

    def flush_log(self, build_id: str | None = None) -> None:
        self._refuse()

    def read_log(self, build_id: str) -> bytes:
        return self._refuse()

    def put_file(self, key: str, src: Path) -> None:
        self._refuse()

    def put_bytes(self, key: str, data: bytes) -> None:
        self._refuse()

    def get_bytes(self, key: str) -> bytes | None:
        return self._refuse()

    def exists(self, key: str) -> bool:
        return self._refuse()

    def grant(self, key: str, method: GrantMethod, *, ttl_s: int, create_only: bool = False) -> Grant:
        return self._refuse()
