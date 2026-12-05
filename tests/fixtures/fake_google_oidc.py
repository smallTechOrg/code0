"""A fake Google for internal-caller tests (Phase 5, slice 5D): Google's JWKS + a Cloud Run metadata
server's ``identity`` endpoint, on one local ``ThreadingHTTPServer`` (127.0.0.1, random port).

- ``GET /oauth2/v3/certs`` — the JWKS (``certs_url``); counts ``certs_fetches``.
- ``GET /computeMetadata/v1/instance/service-accounts/default/identity?audience=…&format=full`` — like
  the metadata server: requires ``Metadata-Flavor: Google`` (403 otherwise), answers a fresh RS256 ID
  token (text/plain) for ``metadata_email`` with ``aud`` = the requested audience. Point
  ``GCE_METADATA_HOST`` at ``metadata_host``. Requests are recorded in ``identity_requests``.

``mint(email, aud, **claims)`` signs a Google-shaped ID token directly (``None`` drops a claim).
Knobs: ``sign_with_other_key`` (a key not in the JWKS), ``rotate_key()`` (new key + kid; the JWKS
publishes only the new one unless ``keep_old=True``), ``identity_status`` (force the identity endpoint to
fail), ``token_ttl_s`` (lifetime of tokens the identity endpoint answers).
"""

from __future__ import annotations

import json
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

GOOGLE_ISSUER = "https://accounts.google.com"
DEMOS_SA = "code0-demos@ai-agent-boilerplate0.iam.gserviceaccount.com"
SCHEDULER_SA = "code0-scheduler@ai-agent-boilerplate0.iam.gserviceaccount.com"
CERTS_PATH = "/oauth2/v3/certs"
IDENTITY_PATH = "/computeMetadata/v1/instance/service-accounts/default/identity"


def _new_key() -> tuple[Any, str]:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048), "g_" + secrets.token_hex(6)


class FakeGoogleOidc:
    def __init__(self, metadata_email: str = DEMOS_SA) -> None:
        self.key, self.kid = _new_key()
        self.other_key, _ = _new_key()
        self.published: dict[str, Any] = {self.kid: self.key}
        self.metadata_email = metadata_email
        self.sign_with_other_key = False
        self.identity_status: int | None = None
        self.token_ttl_s = 3600
        self.certs_fetches = 0
        self.identity_requests: list[dict[str, Any]] = []
        self.minted: list[str] = []
        self._lock = threading.Lock()
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.05},
                                        daemon=True)

    # ---- lifecycle -------------------------------------------------------------------------
    @property
    def metadata_host(self) -> str:
        host, port = self._server.server_address[:2]
        return f"{host}:{port}"

    @property
    def url(self) -> str:
        return f"http://{self.metadata_host}"

    @property
    def certs_url(self) -> str:
        return self.url + CERTS_PATH

    def start(self) -> "FakeGoogleOidc":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    def __enter__(self) -> "FakeGoogleOidc":
        return self.start()

    def __exit__(self, *exc: Any) -> None:
        self.stop()

    # ---- keys and tokens ---------------------------------------------------------------------
    def rotate_key(self, keep_old: bool = False) -> str:
        with self._lock:
            self.key, self.kid = _new_key()
            if not keep_old:
                self.published = {}
            self.published[self.kid] = self.key
        return self.kid

    def jwks(self) -> dict[str, Any]:
        with self._lock:
            keys = []
            for kid, key in self.published.items():
                jwk = json.loads(RSAAlgorithm.to_jwk(key.public_key()))
                jwk.update({"kid": kid, "alg": "RS256", "use": "sig"})
                keys.append(jwk)
        return {"keys": keys}

    def mint(self, email: str | None = DEMOS_SA, aud: Any = "http://testserver", *, kid: str | None = None,
             **claims: Any) -> str:
        now = int(time.time())
        payload: dict[str, Any] = {"iss": GOOGLE_ISSUER, "aud": aud, "azp": "1234567890",
                                   "sub": "1" + secrets.token_hex(8), "email": email,
                                   "email_verified": True, "iat": now, "exp": now + self.token_ttl_s}
        if email is None:
            payload.pop("email")
        for k, v in claims.items():
            if v is None:
                payload.pop(k, None)
            else:
                payload[k] = v
        with self._lock:
            key = self.other_key if self.sign_with_other_key else self.key
            token = jwt.encode(payload, key, algorithm="RS256",
                               headers={"kid": kid if kid is not None else self.kid, "typ": "JWT"})
            self.minted.append(token)
        return token

    # ---- HTTP ----------------------------------------------------------------------------------
    def _handler(self):
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:  # quiet
                pass

            def _send(self, status: int, body: bytes, ctype: str = "application/json") -> None:
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                parts = urlsplit(self.path)
                if parts.path == CERTS_PATH:
                    with fake._lock:
                        fake.certs_fetches += 1
                    self._send(200, json.dumps(fake.jwks()).encode())
                    return
                if parts.path == IDENTITY_PATH:
                    q = {k: v[0] for k, v in parse_qs(parts.query).items()}
                    flavor = self.headers.get("Metadata-Flavor")
                    with fake._lock:
                        fake.identity_requests.append({"params": q, "flavor": flavor})
                    if flavor != "Google":
                        self._send(403, b"Missing Metadata-Flavor:Google header.", "text/plain")
                        return
                    if fake.identity_status is not None:
                        self._send(fake.identity_status, b"unavailable", "text/plain")
                        return
                    if not q.get("audience"):
                        self._send(400, b"non-empty audience parameter required", "text/plain")
                        return
                    token = fake.mint(fake.metadata_email, q["audience"])
                    self._send(200, token.encode(), "text/plain")
                    return
                self._send(404, b"{}")

        return Handler
