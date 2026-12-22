"""A fake Zer0 token-exchange endpoint (zer0 identity.md C.1/C.5; spec/api.md -> "Zer0 token exchange").

``FakeZer0Exchange(client_id="code0", client_secret=..., github=<FakeGitHub|url>, issuer=None, signer=None)``:

- ``POST /oauth2/token`` for the token-exchange grant only (an authorization-code request -> 400
  ``unsupported_grant_type``); ``client_secret_basic`` (``urlenc(id):urlenc(secret)``), else 401
  ``invalid_client``.
- Exchange 1 (``subject_token_type`` jwt -> a delegation ``z0d_...``, ``expires_in`` 43200): the ID token is
  verified with the attached ``FakeIssuer``'s key (``nonce`` present, no ``typ``, ``aud`` = the client;
  each ``jti`` once -> ``invalid_grant`` "The subject token has already been exchanged.").
- Exchange 1 with an MCP identity (R4-B; ``signer=<FakeZer0Signer>``): a ``subject_token`` whose ``typ`` is
  ``zer0-identity`` is verified with the signer's key (no ``nonce``, ``aud`` = the client, unexpired); a
  ``linked`` claim that is not true, or a ``slack:`` subject -> 400 ``invalid_grant`` "This Slack account is not
  linked to Zer0."; each ``jti`` once; the delegation lives ``identity_ttl_s`` (default 1800); the request is
  recorded with ``subject_kind`` ``identity``.
- Exchange 2 (delegation -> a GitHub installation token ``ghs_fake_<tenant>_<n>_<random>``, registered with
  the fake GitHub as (org, permissions per Zer0's scope mapping)): the subject is a ``z0d_...`` this fake
  minted or, with ``accept_dev`` (default), ``dev:<tenant>:<sub>``.
- Every refusal uses Zer0's exact ``error`` / ``error_description`` sentences (spec/architecture.md -> "The
  Zer0 contract"). Order: audience -> scope names -> link enabled -> link scopes -> editor role for write
  scopes -> GitHub connected.

Knobs: ``connected`` (tenant -> org), ``link_scopes`` (tenant -> set; default all four), ``link_enabled``
(tenant -> bool; default True), ``roles`` ((tenant, sub) -> role; default ``editor``), ``fail_next(n, error,
status)``, ``expires_in`` (default 3600), ``delay_s`` (sleep before answering), ``next_account(value)``
(the next github exchange answers this ``github_account``; ``None`` drops it), ``revoke(token)``,
``make_delegation(tenant, sub)`` (a delegation without a sign-in), ``requests`` (kind, subject_kind, tenant,
audience, scope, decision, form_keys, params (no subject_token), basic, query, content_type -- never a
token).

Attached to a ``FakeIssuer`` (``issuer.exchange = fake``) the issuer forwards token-exchange POSTs to
``handle_token``. Standalone mode (``start()``) serves ``POST /oauth2/token``,
``/.well-known/openid-configuration`` (``issuer``, ``token_endpoint``, ``jwks_uri``,
``authorization_endpoint``) and an empty JWKS. CLI: ``python tests/fixtures/fake_zer0_exchange.py --port 0
--client-secret S --github-url URL --connect acme=acme-org [--connect ...]`` prints
``FAKE_ZER0_URL=http://127.0.0.1:<port>``.
"""

from __future__ import annotations

import argparse
import base64
import importlib.util
import json
import secrets
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

import jwt
from jwt.algorithms import RSAAlgorithm

GRANT = "urn:ietf:params:oauth:grant-type:token-exchange"
TYPE_JWT = "urn:ietf:params:oauth:token-type:jwt"
TYPE_DELEGATION = "urn:zer0:params:oauth:token-type:delegation"
TYPE_ACCESS = "urn:ietf:params:oauth:token-type:access_token"
ALL_SCOPES = ("github:read", "github:write", "github:code.write", "github:repo.create")
WRITE_SCOPES = {"github:write", "github:code.write", "github:repo.create"}
DELEGATION_TTL = 43200
_UNSET = object()


def _scope_permissions(scopes) -> dict[str, str]:
    path = Path(__file__).with_name("fake_github.py")
    name = "code0_tests_fake_github"
    module = sys.modules.get(name)
    if module is None:
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return module.permissions_for_scopes(scopes)


class FakeZer0Exchange:
    def __init__(self, client_id: str = "code0", client_secret: str = "fake-zer0-exchange-secret",
                 github: Any = None, issuer: Any = None, signer: Any = None) -> None:
        self.client_id = client_id
        self.client_secret = client_secret
        self.github = github            # a FakeGitHub (in-process) or a base URL (separate process)
        self.issuer = issuer            # a FakeIssuer (its key verifies ID tokens)
        self.signer = signer            # a FakeZer0Signer (its key verifies MCP identities)
        self.identity_ttl_s = 1800
        self.accept_dev = True
        self.connected: dict[str, str] = {}
        self.link_scopes: dict[str, set[str]] = {}
        self.link_enabled: dict[str, bool] = {}
        self.roles: dict[tuple[str, str], str] = {}
        self.expires_in = 3600
        self.delay_s = 0.0
        self.requests: list[dict[str, Any]] = []
        self._delegations: dict[str, dict[str, Any]] = {}
        self._seen_jti: set[str] = set()
        self._fail: list[tuple[str, int]] = []
        self._account: list[Any] = []
        self._n = 0
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    # ---- knobs ------------------------------------------------------------------------------------
    def fail_next(self, n: int = 1, error: str = "temporarily_unavailable", status: int = 400) -> None:
        with self._lock:
            self._fail.extend([(error, status)] * n)

    def next_account(self, value: Any) -> None:
        """The next github exchange answers ``github_account = value`` (``None`` drops the key)."""
        with self._lock:
            self._account.append(value)

    def make_delegation(self, tenant: str, sub: str, expires_in: int = DELEGATION_TTL) -> str:
        token = "z0d_" + secrets.token_urlsafe(24)
        with self._lock:
            self._delegations[token] = {"tenant": tenant, "sub": sub,
                                        "expires": time.time() + expires_in}
        return token

    def revoke(self, token: str) -> None:
        with self._lock:
            self._delegations.pop(token, None)

    def tokens_issued(self, tenant: str | None = None) -> list[dict[str, Any]]:
        return [r for r in self.requests
                if r["kind"] == "github" and r["decision"] == "ok"
                and (tenant is None or r["tenant"] == tenant)]

    # ---- lifecycle (standalone mode) --------------------------------------------------------------
    @property
    def url(self) -> str:
        assert self._server is not None, "start() first"
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def start(self, port: int = 0) -> FakeZer0Exchange:
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a) -> None:
                pass

            def _json(self, status: int, body: dict, headers: dict | None = None) -> None:
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:  # noqa: N802
                path = urlsplit(self.path).path
                if path == "/.well-known/openid-configuration":
                    return self._json(200, {"issuer": fake.url, "token_endpoint": f"{fake.url}/oauth2/token",
                                            "jwks_uri": f"{fake.url}/.well-known/jwks.json",
                                            "authorization_endpoint": f"{fake.url}/oauth2/authorize"})
                if path == "/.well-known/jwks.json":
                    return self._json(200, {"keys": []})
                return self._json(404, {"error": "not_found"})

            def do_POST(self) -> None:  # noqa: N802
                parts = urlsplit(self.path)
                if parts.path != "/oauth2/token":
                    return self._json(404, {"error": "not_found"})
                length = int(self.headers.get("Content-Length") or 0)
                form = {k: v[0] for k, v in parse_qs(self.rfile.read(length).decode()).items()}
                status, body, headers = fake.handle_token(
                    self.headers.get("Authorization", ""), form, query=parts.query,
                    content_type=self.headers.get("Content-Type", ""))
                return self._json(status, body, headers)

        self._server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    # ---- the endpoint -----------------------------------------------------------------------------
    @staticmethod
    def _err(status: int, error: str, description: str) -> tuple[int, dict, dict]:
        return status, {"error": error, "error_description": description}, {}

    def _issuer_url(self) -> str:
        if self.issuer is not None:
            return self.issuer.url
        if self.signer is not None:
            return self.signer.url
        return self.url if self._server is not None else "https://zer0.example"

    def handle_token(self, authorization: str, form: dict[str, str], *, query: str = "",
                     content_type: str = "application/x-www-form-urlencoded"
                     ) -> tuple[int, dict[str, Any], dict[str, str]]:
        if self.delay_s:
            time.sleep(self.delay_s)
        rec: dict[str, Any] = {"kind": None, "subject_kind": None, "tenant": None, "audience": form.get("audience"),
                               "scope": form.get("scope"), "decision": None, "form_keys": sorted(form),
                               "params": {k: v for k, v in form.items() if k != "subject_token"},
                               "basic": None, "query": query, "content_type": content_type}
        try:
            raw = base64.b64decode(authorization.removeprefix("Basic ")).decode()
            cid, secret = (unquote(p) for p in raw.split(":", 1))
            rec["basic"] = raw
        except Exception:  # noqa: BLE001
            cid = secret = None
        if cid != self.client_id or secret != self.client_secret:
            return self._done(rec, "invalid_client", self._err(401, "invalid_client",
                                                                "Client authentication failed."))
        if form.get("grant_type") != GRANT:
            return self._done(rec, "unsupported_grant_type", self._err(
                400, "unsupported_grant_type", "Only the token-exchange grant is supported here."))
        with self._lock:
            forced = self._fail.pop(0) if self._fail else None
        if forced is not None:
            error, status = forced
            if 300 <= status < 400:
                return self._done(rec, f"http_{status}", (status, {"error": "moved"},
                                                          {"Location": "http://127.0.0.1:9/elsewhere"}))
            return self._done(rec, error, self._err(status, error, f"Forced failure: {error}."))
        stype = form.get("subject_token_type")
        if stype == TYPE_JWT:
            return self._delegate(rec, form)
        if stype == TYPE_DELEGATION:
            return self._borrow(rec, form)
        return self._done(rec, "invalid_request", self._err(
            400, "invalid_request", "subject_token_type is not supported."))

    def _done(self, rec: dict, decision: str, result: tuple[int, dict, dict]):
        rec["decision"] = decision
        with self._lock:
            self.requests.append(rec)
        return result

    def _delegate(self, rec: dict, form: dict[str, str]):
        rec["kind"], rec["subject_kind"] = "delegation", "jwt"
        if form.get("requested_token_type") != TYPE_DELEGATION or form.get("audience") or form.get("scope"):
            return self._done(rec, "invalid_request", self._err(
                400, "invalid_request", "audience is not allowed when requesting a delegation"))
        if self.signer is not None and self._is_identity(form.get("subject_token", "")):
            rec["subject_kind"] = "identity"
            return self._delegate_identity(rec, form)
        claims = self._verify_id_token(form.get("subject_token", ""))
        if claims is None:
            return self._done(rec, "invalid_grant", self._err(
                400, "invalid_grant", "The subject token is invalid or has expired."))
        jti = claims.get("jti")
        with self._lock:
            if isinstance(jti, str) and jti in self._seen_jti:
                again = True
            else:
                again = False
                if isinstance(jti, str):
                    self._seen_jti.add(jti)
        rec["tenant"] = claims.get("tenant")
        if again:
            return self._done(rec, "invalid_grant", self._err(
                400, "invalid_grant", "The subject token has already been exchanged."))
        token = self.make_delegation(str(claims.get("tenant")), str(claims.get("sub")))
        return self._done(rec, "ok", (200, {"access_token": token, "issued_token_type": TYPE_DELEGATION,
                                            "token_type": "N_A", "expires_in": DELEGATION_TTL}, {}))

    @staticmethod
    def _is_identity(token: str) -> bool:
        try:
            return jwt.decode(token, options={"verify_signature": False}).get("typ") == "zer0-identity"
        except Exception:  # noqa: BLE001
            return False

    def _delegate_identity(self, rec: dict, form: dict[str, str]):
        invalid = self._err(400, "invalid_grant", "The subject token is invalid or has expired.")
        try:
            jwk = self.signer.jwks()["keys"][0]
            key = RSAAlgorithm.from_jwk(json.dumps(jwk))
            claims = jwt.decode(form.get("subject_token", ""), key, algorithms=["RS256"],
                                audience=self.client_id, issuer=self.signer.url, leeway=60,
                                options={"require": ["iss", "aud", "sub", "exp", "iat", "jti"]})
        except Exception:  # noqa: BLE001
            return self._done(rec, "invalid_grant", invalid)
        if claims.get("typ") != "zer0-identity" or "nonce" in claims:
            return self._done(rec, "invalid_grant", invalid)
        rec["tenant"] = claims.get("tenant")
        sub = str(claims.get("sub"))
        if claims.get("linked") is not True or sub.startswith("slack:"):
            return self._done(rec, "invalid_grant", self._err(
                400, "invalid_grant", "This Slack account is not linked to Zer0."))
        jti = claims.get("jti")
        with self._lock:
            again = isinstance(jti, str) and jti in self._seen_jti
            if isinstance(jti, str):
                self._seen_jti.add(jti)
        if again:
            return self._done(rec, "invalid_grant", self._err(
                400, "invalid_grant", "The subject token has already been exchanged."))
        token = self.make_delegation(str(claims.get("tenant")), sub, expires_in=self.identity_ttl_s)
        return self._done(rec, "ok", (200, {"access_token": token, "issued_token_type": TYPE_DELEGATION,
                                            "token_type": "N_A", "expires_in": self.identity_ttl_s}, {}))

    def _verify_id_token(self, token: str) -> dict[str, Any] | None:
        if self.issuer is None:
            return None
        try:
            jwk = self.issuer.jwks()["keys"][0]
            key = RSAAlgorithm.from_jwk(json.dumps(jwk))
            claims = jwt.decode(token, key, algorithms=["RS256"], audience=self.client_id,
                                issuer=self.issuer.url, leeway=60,
                                options={"require": ["iss", "aud", "sub", "exp", "iat"]})
            header = jwt.get_unverified_header(token)
        except Exception:  # noqa: BLE001
            return None
        if "typ" in claims or header.get("typ") not in (None, "JWT") or not claims.get("nonce"):
            return None
        return claims

    def _borrow(self, rec: dict, form: dict[str, str]):
        rec["kind"] = "github"
        subject = form.get("subject_token", "")
        tenant = sub = None
        with self._lock:
            d = self._delegations.get(subject)
        if d is not None:
            rec["subject_kind"] = "delegation"
            if d["expires"] <= time.time():
                d = None
            else:
                tenant, sub = d["tenant"], d["sub"]
        elif self.accept_dev and subject.startswith("dev:") and subject.count(":") >= 2:
            rec["subject_kind"] = "dev"
            tenant, _, sub = subject[4:].partition(":")
            d = {"tenant": tenant, "sub": sub}
        else:
            rec["subject_kind"] = "unknown"
        rec["tenant"] = tenant
        if d is None:
            return self._done(rec, "invalid_grant", self._err(
                400, "invalid_grant", "The delegation has expired or was revoked. Sign in again."))
        if form.get("audience") != "github" or form.get("requested_token_type") != TYPE_ACCESS:
            return self._done(rec, "invalid_request", self._err(
                400, "invalid_request", "Only audience=github access tokens can be requested."))
        scopes = [s for s in form.get("scope", "").split(" ") if s]
        if not scopes or any(s not in ALL_SCOPES for s in scopes):
            bad = next((s for s in scopes if s not in ALL_SCOPES), "")
            return self._done(rec, "invalid_scope", self._err(
                400, "invalid_scope", f"Scope {bad} is not allowed for code0 → github."))
        if not self.link_enabled.get(tenant, True):
            return self._done(rec, "invalid_target", self._err(
                400, "invalid_target", f"code0 is not allowed to use GitHub in {tenant}. Ask a Zer0 "
                f"admin to enable the agent link code0 → github."))
        allowed = self.link_scopes.get(tenant, set(ALL_SCOPES))
        for s in scopes:
            if s not in allowed:
                return self._done(rec, "invalid_scope", self._err(
                    400, "invalid_scope", f"Scope {s} is not allowed for code0 → github."))
        role = self.roles.get((tenant, sub), "editor")
        if WRITE_SCOPES & set(scopes) and role not in ("editor", "admin"):
            return self._done(rec, "invalid_scope", self._err(
                400, "invalid_scope",
                f"{sub} can only read on GitHub: changes need the editor role on code0."))
        org = self.connected.get(tenant)
        if org is None:
            return self._done(rec, "invalid_target", self._err(
                400, "invalid_target", f"GitHub is not connected for {tenant}. Ask a Zer0 admin to "
                f"connect it at {self._issuer_url()}/admin/t/{tenant}/connections."))
        with self._lock:
            self._n += 1
            n = self._n
            override = self._account.pop(0) if self._account else _UNSET
        token = f"ghs_fake_{tenant}_{n}_{secrets.token_hex(6)}"
        self._register_token(token, org, scopes)
        body: dict[str, Any] = {"access_token": token, "issued_token_type": TYPE_ACCESS,
                                "token_type": "Bearer", "expires_in": self.expires_in,
                                "scope": " ".join(scopes), "github_account": org}
        if override is not _UNSET:
            if override is None:
                body.pop("github_account")
            else:
                body["github_account"] = override
        return self._done(rec, "ok", (200, body, {}))

    def _register_token(self, token: str, org: str, scopes: list[str]) -> None:
        perms = _scope_permissions(scopes)
        gh = self.github
        if gh is None:
            return
        if isinstance(gh, str):
            req = urllib.request.Request(
                gh.rstrip("/") + "/_fake/tokens", method="POST",
                data=json.dumps({"token": token, "org": org, "permissions": perms}).encode(),
                headers={"Content-Type": "application/json"})
            urllib.request.urlopen(req, timeout=10).read()   # noqa: S310 — loopback fake
        else:
            gh.grant(token, org, perms)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="fake Zer0 token exchange for code0 tests")
    ap.add_argument("--port", type=int, default=0)
    ap.add_argument("--client-id", default="code0")
    ap.add_argument("--client-secret", required=True)
    ap.add_argument("--github-url", default=None)
    ap.add_argument("--connect", action="append", default=[], metavar="tenant=org")
    args = ap.parse_args(argv)
    fake = FakeZer0Exchange(args.client_id, args.client_secret, github=args.github_url)
    for spec in args.connect:
        tenant, _, org = spec.partition("=")
        fake.connected[tenant] = org
    fake.start(args.port)
    print(f"FAKE_ZER0_URL={fake.url}", flush=True)
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        pass
    finally:
        fake.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
