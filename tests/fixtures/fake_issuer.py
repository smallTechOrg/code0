"""A real local OIDC provider for tests (zer0/spec/identity.md → "Testing without Zer0").

Runs a ``ThreadingHTTPServer`` on 127.0.0.1 (random port) serving discovery, JWKS, an authorization
endpoint (302 straight back with a one-time code — no Google step) and a token endpoint that checks
``client_secret_basic``, ``redirect_uri`` and PKCE S256 exactly like Zer0, then returns an RS256 ID
token signed with a freshly generated RSA key.

Knobs for edge cases:
- ``claims`` — overrides merged into the next ID token (set a key to ``None`` to drop it);
- ``token_status`` — force the token endpoint to fail with this HTTP status;
- ``sign_with_other_key`` — sign with a key that is NOT in the JWKS (bad signature);
- ``rotate_key()`` — new key + kid; the JWKS then publishes only the new key;
- ``discovery_down`` — discovery answers 500;
- ``exchange`` — an optional ``FakeZer0Exchange``: a token-exchange POST to ``/oauth2/token`` is forwarded
  to it (``exchange.handle_token``) instead of being answered by this issuer;
- counters ``jwks_fetches`` / ``discovery_fetches`` and the recorded ``authorize_params`` /
  ``token_requests``.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, unquote, urlencode, urlsplit

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

CLIENT_ID = "code0"
CLIENT_SECRET = "fake-issuer-client-secret"
TENANT = "smalltech"


def _new_key() -> tuple[Any, str]:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048), "k_" + secrets.token_hex(4)


class FakeIssuer:
    def __init__(self, client_id: str = CLIENT_ID, client_secret: str = CLIENT_SECRET) -> None:
        self.client_id = client_id
        self.client_secret = client_secret
        self.key, self.kid = _new_key()
        self.claims: dict[str, Any] = {}
        self.tenant = TENANT   # the ``tenant`` claim of the next mint() (R2: switch without touching claims)
        self.token_status: int | None = None
        self.sign_with_other_key = False
        self.discovery_down = False
        self.discovery_overrides: dict[str, Any] = {}   # merged into discovery; None drops a key
        self.jwks_override: dict[str, Any] | None = None  # served instead of the real JWKS
        self.exchange_requests: list[dict[str, Any]] = []   # token-exchange POSTs (not in token_requests)
        self.exchange: Any = None   # optional FakeZer0Exchange (R3-C): token-exchange POSTs go to it
        self.jwks_fetches = 0
        self.discovery_fetches = 0
        self.authorize_params: list[dict[str, str]] = []
        self.token_requests: list[dict[str, Any]] = []
        self.subject = "u_" + secrets.token_hex(10)
        self._codes: dict[str, dict[str, str]] = {}
        self._lock = threading.Lock()
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    # ---- lifecycle -------------------------------------------------------------------------
    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def start(self) -> "FakeIssuer":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    def __enter__(self) -> "FakeIssuer":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.stop()

    # ---- keys + tokens ---------------------------------------------------------------------
    def rotate_key(self) -> None:
        with self._lock:
            self.key, self.kid = _new_key()

    def jwks(self) -> dict[str, Any]:
        jwk = json.loads(RSAAlgorithm.to_jwk(self.key.public_key()))
        jwk.update({"kid": self.kid, "use": "sig", "alg": "RS256"})
        return {"keys": [jwk]}

    def mint(self, nonce: str | None = None, **overrides: Any) -> str:
        """An ID token with Zer0's claims (identity.md B.5); overrides win, ``None`` drops a claim.

        Like real Zer0 (IdentityTokens.java), an ID token has NO ``typ`` claim.
        """
        now = int(time.time())
        claims: dict[str, Any] = {
            "iss": self.url, "aud": self.client_id, "sub": self.subject,
            "email": "ana@smalltech.in", "email_verified": True, "name": "Ana Rao",
            "picture": "https://example.test/ana.png", "tenant": self.tenant, "roles": ["editor"],
            "iat": now, "exp": now + 300, "jti": secrets.token_hex(8),
        }
        if nonce is not None:
            claims["nonce"] = nonce
        claims.update(self.claims)
        claims.update(overrides)
        claims = {k: v for k, v in claims.items() if v is not None}
        key, kid = (_new_key()[0], self.kid) if self.sign_with_other_key else (self.key, self.kid)
        return jwt.encode(claims, key, algorithm="RS256", headers={"kid": kid})

    # ---- HTTP ------------------------------------------------------------------------------
    def _handler(self):
        issuer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:  # keep test output quiet
                return

            def _json(self, status: int, body: dict[str, Any]) -> None:
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:  # noqa: N802
                parts = urlsplit(self.path)
                if parts.path == "/.well-known/openid-configuration":
                    issuer.discovery_fetches += 1
                    if issuer.discovery_down:
                        return self._json(500, {"error": "down"})
                    doc = {
                        "issuer": issuer.url,
                        "authorization_endpoint": f"{issuer.url}/oauth2/authorize",
                        "token_endpoint": f"{issuer.url}/oauth2/token",
                        "jwks_uri": f"{issuer.url}/.well-known/jwks.json",
                        "response_types_supported": ["code"],
                        "code_challenge_methods_supported": ["S256"],
                        "token_endpoint_auth_methods_supported": ["client_secret_basic"],
                        "id_token_signing_alg_values_supported": ["RS256"],
                    }
                    doc.update(issuer.discovery_overrides)
                    return self._json(200, {k: v for k, v in doc.items() if v is not None})
                if parts.path == "/.well-known/jwks.json":
                    issuer.jwks_fetches += 1
                    return self._json(200, issuer.jwks_override or issuer.jwks())
                if parts.path == "/oauth2/authorize":
                    params = {k: v[0] for k, v in parse_qs(parts.query).items()}
                    issuer.authorize_params.append(params)
                    code = secrets.token_urlsafe(32)
                    issuer._codes[code] = params
                    target = params["redirect_uri"] + "?" + urlencode(
                        {"code": code, "state": params.get("state", "")})
                    self.send_response(302)
                    self.send_header("Location", target)
                    self.end_headers()
                    return None
                return self._json(404, {"error": "not_found"})

            def do_POST(self) -> None:  # noqa: N802
                if urlsplit(self.path).path != "/oauth2/token":
                    return self._json(404, {"error": "not_found"})
                length = int(self.headers.get("Content-Length") or 0)
                form = {k: v[0] for k, v in parse_qs(self.rfile.read(length).decode()).items()}
                auth = self.headers.get("Authorization", "")
                if form.get("grant_type") == "urn:ietf:params:oauth:grant-type:token-exchange":
                    issuer.exchange_requests.append({"form": form, "authorization": auth})
                    if issuer.exchange is None:
                        return self._json(400, {"error": "unsupported_grant_type"})
                    status, body, headers = issuer.exchange.handle_token(
                        auth, form, content_type=self.headers.get("Content-Type", ""))
                    data = json.dumps(body).encode()
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    for k, v in headers.items():
                        self.send_header(k, v)
                    self.end_headers()
                    self.wfile.write(data)
                    return None
                issuer.token_requests.append({"form": form, "authorization": auth})
                if issuer.token_status is not None:
                    return self._json(issuer.token_status, {"error": "invalid_grant"})
                try:
                    raw = base64.b64decode(auth.removeprefix("Basic ")).decode()
                    cid, secret = (unquote(p) for p in raw.split(":", 1))
                except Exception:  # noqa: BLE001
                    return self._json(401, {"error": "invalid_client"})
                if cid != issuer.client_id or secret != issuer.client_secret:
                    return self._json(401, {"error": "invalid_client"})
                if form.get("grant_type") != "authorization_code":
                    return self._json(400, {"error": "unsupported_grant_type"})
                params = issuer._codes.pop(form.get("code", ""), None)
                if params is None or params.get("redirect_uri") != form.get("redirect_uri"):
                    return self._json(400, {"error": "invalid_grant"})
                digest = hashlib.sha256(form.get("code_verifier", "").encode()).digest()
                challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
                if challenge != params.get("code_challenge"):
                    return self._json(400, {"error": "invalid_grant"})
                token = issuer.mint(nonce=params.get("nonce"))
                return self._json(200, {"access_token": secrets.token_hex(16), "token_type": "Bearer",
                                        "expires_in": 300, "scope": "openid email profile",
                                        "id_token": token})

        return Handler
