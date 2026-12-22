"""A fake Zer0 identity signer for the MCP surface (zer0 ``spec/identity.md`` → §A and "Testing without
Zer0"). Never talks to the real Zer0.

``FakeZer0Signer`` generates an RSA key, serves OIDC discovery and the JWKS from a real local HTTP
server (``ThreadingHTTPServer`` on 127.0.0.1, random port), and mints ``X-Zer0-Identity`` tokens with
Zer0's claims: ``iss``, ``aud`` (= the agent, ``code0``), ``sub``, ``email``, ``name``, ``tenant``,
``roles`` (one element), ``slack_user_id``, ``typ: "zer0-identity"``, ``iat``, ``exp`` (300 s), a fresh
``jti``, and Zer0's extra ``linked`` claim.

- ``mint_identity(**overrides)`` — overrides win; ``None`` drops a claim; ``kid=``/``key=`` choose the
  header kid / signing key (``other_key()`` makes a key that is not in the JWKS);
- ``mint_unlinked(...)`` — Zer0's token for an unlinked Slack user: ``sub = slack:<team>:<user>``,
  ``linked: false``, no ``email``, ``slack_email`` for display;
- ``rotate_key()`` — a new key + kid; the JWKS then publishes only the new key;
- counters ``jwks_fetches`` / ``discovery_fetches``;
- (R4-B) ``exchange=<FakeZer0Exchange>`` (or ``signer.exchange = …``): ``POST /oauth2/token`` is forwarded to it,
  as ``fake_issuer.py`` does, so one URL is both the issuer and the token endpoint; a test-only
  ``GET /_fake/identity?tenant=&role=&sub=&linked=`` (127.0.0.1) answers ``{"identity": <a fresh token>}``.
  CLI: ``python tests/fixtures/fake_zer0_signer.py --port 0 --client-secret S --exchange-github-url URL
  --connect acme=acme-org [--connect …]`` starts the signer with an attached ``FakeZer0Exchange`` and prints
  ``FAKE_ZER0_URL=http://127.0.0.1:<port>``.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import secrets
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

AGENT = "code0"
TENANT = "smalltech"


def other_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


class FakeZer0Signer:
    def __init__(self, agent: str = AGENT, tenant: str = TENANT, exchange: Any = None,
                 port: int = 0) -> None:
        self.agent = agent
        self.tenant = tenant
        self.exchange = exchange     # an optional FakeZer0Exchange: token-exchange POSTs go to it
        self.key = other_key()
        self.kid = "zer0-" + secrets.token_hex(4)
        self.jwks_fetches = 0
        self.discovery_fetches = 0
        # Tests: serve this JSON body as the discovery document instead (e.g. a malformed array).
        self.discovery_override: Any = None
        self._lock = threading.Lock()
        self._server = ThreadingHTTPServer(("127.0.0.1", port), self._handler())
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._stopped = False

    # ---- lifecycle -------------------------------------------------------------------------
    @property
    def url(self) -> str:
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}"

    def start(self) -> "FakeZer0Signer":
        self._thread.start()
        return self

    def stop(self) -> None:
        """Stop serving (idempotent: a test may stop it early to make Zer0 unreachable)."""
        if self._stopped:
            return
        self._stopped = True
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=5)

    def __enter__(self) -> "FakeZer0Signer":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.stop()

    # ---- keys --------------------------------------------------------------------------------
    def rotate_key(self) -> None:
        with self._lock:
            self.key = other_key()
            self.kid = "zer0-" + secrets.token_hex(4)

    def jwks(self) -> dict[str, Any]:
        with self._lock:
            jwk = json.loads(RSAAlgorithm.to_jwk(self.key.public_key()))
            jwk.update({"kid": self.kid, "use": "sig", "alg": "RS256", "kty": "RSA"})
        return {"keys": [jwk]}

    # ---- tokens ------------------------------------------------------------------------------
    def claims(self, sub: str | None = None, role: str | None = "editor", **overrides: Any
               ) -> dict[str, Any]:
        now = int(time.time())
        claims: dict[str, Any] = {
            "iss": self.url, "aud": self.agent, "sub": sub or "u_" + secrets.token_hex(10),
            "email": "ana@smalltech.in", "name": "Ana Rao", "tenant": self.tenant,
            "roles": [role] if role else [], "slack_user_id": "U0ANA",
            "typ": "zer0-identity", "iat": now, "exp": now + 300, "jti": secrets.token_urlsafe(16),
            "linked": True,
        }
        claims.update(overrides)
        return {k: v for k, v in claims.items() if v is not None}

    def mint_identity(self, *, kid: str | None = None, key=None, alg: str = "RS256",
                      **claim_overrides: Any) -> str:
        claims = self.claims(**claim_overrides)
        with self._lock:
            signing_key = key or self.key
            header_kid = kid or self.kid
        return jwt.encode(claims, signing_key, algorithm=alg, headers={"kid": header_kid})

    def mint_unlinked(self, team: str = "T0SMALL", user: str = "U0BOB", role: str = "viewer",
                      **overrides: Any) -> str:
        return self.mint_identity(sub=f"slack:{team}:{user}", role=role, linked=False, email=None,
                                  slack_email="bob@smalltech.in", slack_user_id=user,
                                  name="Bob", **overrides)

    # ---- HTTP ----------------------------------------------------------------------------------
    def _handler(self):
        signer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args) -> None:
                return

            def _json(self, status: int, body: Any) -> None:
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:  # noqa: N802
                path = urlsplit(self.path).path
                if path == "/.well-known/openid-configuration":
                    signer.discovery_fetches += 1
                    if signer.discovery_override is not None:
                        return self._json(200, signer.discovery_override)
                    return self._json(200, {
                        "issuer": signer.url,
                        "authorization_endpoint": f"{signer.url}/oauth2/authorize",
                        "token_endpoint": f"{signer.url}/oauth2/token",
                        "jwks_uri": f"{signer.url}/.well-known/jwks.json",
                        "response_types_supported": ["code"],
                        "id_token_signing_alg_values_supported": ["RS256"],
                    })
                if path == "/.well-known/jwks.json":
                    signer.jwks_fetches += 1
                    return self._json(200, signer.jwks())
                if path == "/_fake/identity" and self.client_address[0] == "127.0.0.1":
                    q = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
                    overrides: dict[str, Any] = {}
                    if q.get("tenant"):
                        overrides["tenant"] = q["tenant"]
                    if q.get("sub"):
                        overrides["sub"] = q["sub"]
                    if "linked" in q:
                        overrides["linked"] = q["linked"].lower() == "true"
                    token = signer.mint_identity(role=q.get("role") or "editor", **overrides)
                    return self._json(200, {"identity": token})
                return self._json(404, {"error": "not_found"})

            def do_POST(self) -> None:  # noqa: N802
                parts = urlsplit(self.path)
                if parts.path != "/oauth2/token" or signer.exchange is None:
                    return self._json(404, {"error": "not_found"})
                length = int(self.headers.get("Content-Length") or 0)
                form = {k: v[0] for k, v in parse_qs(self.rfile.read(length).decode()).items()}
                status, body, headers = signer.exchange.handle_token(
                    self.headers.get("Authorization", ""), form, query=parts.query,
                    content_type=self.headers.get("Content-Type", ""))
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

        return Handler


def _load_exchange_module():
    name = "code0_tests_fake_zer0_exchange"
    module = sys.modules.get(name)
    if module is None:
        spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name("fake_zer0_exchange.py"))
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return module


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="fake Zer0 (identity signer + token exchange) for code0 tests")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--client-id", default=AGENT)
    ap.add_argument("--client-secret", required=True)
    ap.add_argument("--exchange-github-url", default=None)
    ap.add_argument("--connect", action="append", default=[], metavar="tenant=org")
    args = ap.parse_args(argv)
    signer = FakeZer0Signer(agent=args.client_id, port=args.port)
    exchange = _load_exchange_module().FakeZer0Exchange(
        args.client_id, args.client_secret, github=args.exchange_github_url, signer=signer)
    for spec in args.connect:
        tenant, _, org = spec.partition("=")
        exchange.connected[tenant] = org
    signer.exchange = exchange
    signer.start()
    print(f"FAKE_ZER0_URL={signer.url}", flush=True)
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        pass
    finally:
        signer.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
