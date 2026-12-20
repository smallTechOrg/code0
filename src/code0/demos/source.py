"""Where the demos app learns what to serve (Phase 5, B1/B2; spec/architecture.md → Interfaces →
"demos/source.py", "Demos on their own origin").

5B: ``HttpDemoSource``, ``LocalProcessTokenProvider``, ``GrantedBundleStorage``. 5D:
``MetadataIdTokenProvider`` (the Cloud Run demos service's ID token from the metadata server).

DB-free by design: the demos app imports this module and must never load the DB engine or a driver
(``tests/unit/demos/test_demos_no_db.py``, 5B). The service decides what is demoable
(``GET /internal/demos/{id}``); this module only asks it over HTTP.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, Protocol

import httpx

from code0.logging import get_logger
from code0.storage.base import Grant, GrantMethod, StorageError, bundle_key

log = get_logger("code0.demos")

SOURCE_TIMEOUT_S = 10.0         # one call to GET /internal/demos/{id}
BUNDLE_TIMEOUT_S = 600.0        # one bundle download (spec: 600 s)
_SHA_RE = re.compile(r"^[0-9a-fA-F]{4,40}$")

DemoKind = Literal["main", "partial"]

METADATA_HOST = "metadata.google.internal"        # GCE_METADATA_HOST overrides (tests, emulators)
IDENTITY_PATH = "/computeMetadata/v1/instance/service-accounts/default/identity"
METADATA_TIMEOUT_S = 5.0
TOKEN_REFRESH_MARGIN_S = 300                      # refetch 5 min before expiry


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

    def __init__(self, internal_url: str, tokens: IdTokenProvider, transport: Any = None, *,
                 bundle_transport: Any = None):
        self.internal_url = internal_url.rstrip("/")
        self.tokens = tokens
        self.transport = transport                 # async httpx transport for the service call
        self.bundle_transport = bundle_transport   # sync httpx transport for GrantedBundleStorage

    async def resolve(self, build_id: str, *, with_bundle: bool) -> DemoTarget | None:
        """``None`` = no demo now (404). Raises ``DemoSourceError`` when the service can't be asked
        (unreachable, refuses the token, any other answer)."""
        token = await self.tokens.token()
        url = f"{self.internal_url}/internal/demos/{build_id}"
        try:
            async with httpx.AsyncClient(transport=self.transport, timeout=SOURCE_TIMEOUT_S,
                                         follow_redirects=False, trust_env=False) as client:
                r = await client.get(url, params={"bundle": "1" if with_bundle else "0"},
                                     headers={"Authorization": f"Bearer {token}"})
        except httpx.HTTPError as exc:
            log.warning("demo_source", extra={"build_id": build_id, "decision": "unreachable",
                                              "error": type(exc).__name__})
            raise DemoSourceError("the code0 service is unreachable") from exc
        if r.status_code == 404:
            return None
        if r.status_code != 200:
            log.warning("demo_source", extra={"build_id": build_id, "decision": "refused",
                                              "status": r.status_code})
            raise DemoSourceError(f"the code0 service answered {r.status_code}")
        try:
            return parse_target(build_id, r.json())
        except (ValueError, TypeError, KeyError) as exc:
            raise DemoSourceError("the code0 service sent an invalid answer") from exc


class MetadataIdTokenProvider:
    """5D: a Google ID token of the demos service's SA from the Cloud Run metadata server —
    ``GET http://<GCE_METADATA_HOST or metadata.google.internal>/computeMetadata/v1/instance/
    service-accounts/default/identity?audience=<CODE0_INTERNAL_URL>&format=full`` with
    ``Metadata-Flavor: Google`` (minting one's own ID token needs no IAM role and no secret).

    The token is cached until 5 min before its ``exp`` (read from the unverified payload — the service
    verifies it); concurrent callers share one fetch. Any failure → ``DemoSourceError``. The token is
    never logged."""

    def __init__(self, audience: str, transport: Any = None):
        self.audience = audience
        self.transport = transport
        host = (os.environ.get("GCE_METADATA_HOST") or METADATA_HOST).strip().rstrip("/")
        self.url = f"http://{host}{IDENTITY_PATH}"
        self._token: str | None = None
        self._refresh_at = 0.0           # wall clock (exp is wall clock)
        self._lock: asyncio.Lock | None = None

    async def token(self) -> str:
        if self._token is not None and time.time() < self._refresh_at:
            return self._token
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            if self._token is not None and time.time() < self._refresh_at:
                return self._token
            token = await self._fetch()
            exp = _jwt_exp(token)
            if exp is None:
                raise DemoSourceError("the metadata server sent an invalid ID token")
            self._token, self._refresh_at = token, exp - TOKEN_REFRESH_MARGIN_S
            return token

    async def _fetch(self) -> str:
        try:
            async with httpx.AsyncClient(transport=self.transport, timeout=METADATA_TIMEOUT_S,
                                         follow_redirects=False, trust_env=False) as client:
                r = await client.get(self.url, params={"audience": self.audience, "format": "full"},
                                     headers={"Metadata-Flavor": "Google"})
        except httpx.HTTPError as exc:
            log.warning("demo_id_token", extra={"decision": "unreachable", "error": type(exc).__name__})
            raise DemoSourceError("the metadata server is unreachable") from exc
        if r.status_code != 200:
            log.warning("demo_id_token", extra={"decision": "refused", "status": r.status_code})
            raise DemoSourceError(f"the metadata server answered {r.status_code}")
        return r.text.strip()


def _jwt_exp(token: str) -> float | None:
    """``exp`` of a JWT's (unverified) payload, or None when it isn't a JWT with a numeric ``exp``."""
    parts = token.split(".")
    if len(parts) != 3 or not all(parts):
        return None
    try:
        raw = parts[1] + "=" * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(raw.encode("ascii")))
    except (ValueError, UnicodeError):
        return None
    exp = payload.get("exp") if isinstance(payload, dict) else None
    if isinstance(exp, bool) or not isinstance(exp, (int, float)):
        return None
    return float(exp)


class LocalProcessTokenProvider:
    """5B: the per-process random local token (``CODE0_ENV=local``, in-process demos only): the token
    ``auth/google_idtoken`` generates on first use — only the same process can present it."""

    async def token(self) -> str:
        from code0.auth.google_idtoken import local_token

        return local_token()


class GrantedBundleStorage:
    """``Storage`` adapter over ``target.bundle`` for ``launcher.prepare``: ``get_file(_, dest)``
    downloads the granted bundle (600 s timeout); every other method raises ``StorageError``."""

    def __init__(self, target: DemoTarget, transport: Any = None):
        self.target = target
        self.transport = transport

    def get_file(self, key: str, dest: Path) -> bool:
        """Download the granted bundle to ``dest`` (``key`` is ignored: the grant names the object).
        False when the object is missing (404); ``StorageError`` on anything else."""
        grant = self.target.bundle
        if grant is None:
            raise StorageError("no bundle was granted for this demo")
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".part")
        try:
            with httpx.Client(transport=self.transport, timeout=BUNDLE_TIMEOUT_S,
                              follow_redirects=False, trust_env=False) as client:
                with client.stream("GET", grant.url, headers=dict(grant.headers)) as r:
                    if r.status_code == 404:
                        return False
                    if r.status_code != 200:
                        raise StorageError(f"bundle download answered {r.status_code}")
                    with open(tmp, "wb") as f:
                        for chunk in r.iter_bytes():
                            f.write(chunk)
            os.replace(tmp, dest)
            return True
        except httpx.HTTPError as exc:
            raise StorageError(f"bundle download failed ({type(exc).__name__})") from exc
        finally:
            tmp.unlink(missing_ok=True)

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


def parse_target(build_id: str, body: Any) -> DemoTarget:
    """``GET /internal/demos/{id}``'s 200 body → ``DemoTarget`` (``ValueError`` on a bad shape)."""
    if not isinstance(body, dict) or body.get("build_id") != build_id:
        raise ValueError("build id mismatch")
    kind = body.get("kind")
    ref = body.get("ref")
    if kind == "main":
        if ref is not None:
            raise ValueError("main has no ref")
    elif kind == "partial":
        if not isinstance(ref, str) or not _SHA_RE.fullmatch(ref):
            raise ValueError("partial needs a sha")
    else:
        raise ValueError("unknown kind")
    bundle = body.get("bundle")
    grant = None
    if bundle is not None:
        if not isinstance(bundle, dict) or not isinstance(bundle.get("url"), str):
            raise ValueError("bad bundle")
        headers = bundle.get("headers") or {}
        if not isinstance(headers, dict):
            raise ValueError("bad bundle headers")
        try:
            expires = datetime.fromisoformat(str(bundle.get("expires_at")))
        except ValueError:
            expires = datetime.now(UTC) + timedelta(seconds=300)
        grant = Grant(key=bundle_key(build_id), method="GET", url=bundle["url"],
                      headers={str(k): str(v) for k, v in headers.items()}, expires_at=expires,
                      exists=True)
    return DemoTarget(build_id=build_id, ref=ref, kind=kind, bundle=grant)
