"""A tiny in-process GCS JSON-API server for tests (``fake-gcs-server`` is not installed here).

The real ``google-cloud-storage`` client talks to it over HTTP via ``client_options={"api_endpoint":
url}`` + ``AnonymousCredentials``, so the code under test runs the genuine client code paths (multipart
and resumable uploads, media downloads, ``exists``, ``list_blobs`` with paging, ``delete``, generation
preconditions → 412, 404s).

Phase 4 (slice 4B) adds the **XML API with V4 signed URLs** — what the build worker's ``ServiceBucket``
uses with the grants the service's ``GcsBucket.grant`` issues: ``GET``/``PUT /<bucket>/<object>`` with
``X-Goog-Algorithm=GOOG4-RSA-SHA256`` … ``X-Goog-Signature``. The fake verifies like GCS: the canonical
request is rebuilt from the request actually received (method, path, query minus the signature, the
*signed* headers' actual values, ``UNSIGNED-PAYLOAD``), the signature is checked with the public key of
``signing_credentials()`` (RSA-SHA256), ``X-Goog-Date + X-Goog-Expires`` must not have passed (else 400
``ExpiredToken``), a signed ``x-goog-if-generation-match: 0`` makes a PUT create-only (412) and a
signed ``x-goog-content-length-range: lo,hi`` refuses a body outside it (400 ``EntityTooLarge``). Any
unsigned or wrongly signed XML request → 403. ``xml_requests`` records ``(method, object, status)``.

Knobs:
- ``fail_next(n, status=503, methods=None)`` — the next ``n`` matching requests answer ``status``;
- ``page_size`` — max items per list page (exercises ``nextPageToken``);
- ``requests`` — recorded ``(method, path, query)`` tuples;
- ``objects`` — ``{(bucket, name): (data, generation)}``;
- ``rewrites`` / ``rewrite_chunk`` (slice 4D) — server-side copies (``POST …/o/<src>/rewriteTo/b/<b>/o/
  <dest>``, what ``GcsBucket.copy`` uses) are recorded as ``(source, destination, rewriteToken)``;
  ``rewrite_chunk = n`` makes each call copy at most ``n`` bytes and answer ``done: false`` with a
  ``rewriteToken`` until the object is complete, like GCS does for large objects.
"""

from __future__ import annotations

import base64
import struct
import hashlib
import json
import re
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlparse

import google_crc32c


class FakeGcs:
    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], tuple[bytes, int]] = {}
        self.requests: list[tuple[str, str, dict]] = []
        self.page_size = 1000
        self._gen = 0
        self._fail: list[tuple[int, set[str] | None]] = []
        self._uploads: dict[str, dict] = {}
        self._lock = threading.Lock()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._public_keys: dict[str, object] = {}       # signer e-mail → RSA public key
        self.xml_requests: list[tuple[str, str, int]] = []
        self.rewrites: list[tuple[str, str, str | None]] = []   # (source, destination, token in)
        self.rewrite_chunk = 0                                   # > 0: rewrite answers in pieces

    # ---- lifecycle ------------------------------------------------------------------------------------
    def start(self) -> "FakeGcs":
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):  # quiet
                pass

            def _handle(self):
                fake._dispatch(self)

            do_GET = do_POST = do_PUT = do_DELETE = _handle

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self._thread = threading.Thread(target=self._server.serve_forever,
                                        kwargs={"poll_interval": 0.05}, daemon=True)
        self._thread.start()
        return self

    @property
    def url(self) -> str:
        assert self._server is not None
        return f"http://127.0.0.1:{self._server.server_address[1]}"

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=5)

    def fail_next(self, n: int, status: int = 503, methods: set[str] | None = None) -> None:
        with self._lock:
            self._fail.extend([(status, methods)] * n)

    # ---- V4 signing (XML API) -------------------------------------------------------------------------
    def signing_credentials(self, email: str = "code0-run@test-project.iam.gserviceaccount.com"):
        """Service-account credentials with a fresh RSA key; the fake trusts its public key."""
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from google.oauth2 import service_account

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption()).decode()
        self._public_keys[email] = key.public_key()
        return service_account.Credentials.from_service_account_info({
            "type": "service_account", "project_id": "test-project", "private_key_id": "k1",
            "private_key": pem, "client_email": email, "client_id": "1",
            "token_uri": "https://oauth2.googleapis.com/token"})

    def _verify_v4(self, h: BaseHTTPRequestHandler, raw_path: str, q: dict) -> tuple[int, str]:
        """(0, "") if the signed request is valid, else (status, reason)."""
        import binascii
        from datetime import UTC, datetime, timedelta

        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding
        from urllib.parse import quote as _q

        if q.get("X-Goog-Algorithm") != "GOOG4-RSA-SHA256" or "X-Goog-Signature" not in q:
            return 403, "AccessDenied"
        try:
            email = q["X-Goog-Credential"].split("/", 1)[0]
            date = datetime.strptime(q["X-Goog-Date"], "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
            expires = int(q["X-Goog-Expires"])
            signed = q["X-Goog-SignedHeaders"].split(";")
            signature = binascii.unhexlify(q["X-Goog-Signature"])
        except (KeyError, ValueError, binascii.Error):
            return 400, "InvalidArgument"
        if datetime.now(UTC) > date + timedelta(seconds=expires):
            return 400, "ExpiredToken"
        public = self._public_keys.get(email)
        if public is None:
            return 403, "SignatureDoesNotMatch"
        params = {k: v for k, v in q.items() if k != "X-Goog-Signature"}
        cqs = "&".join(sorted(f"{_q(k, safe='~')}={_q(str(v), safe='~')}" for k, v in params.items()))
        lines = []
        for name in signed:
            value = h.headers.get(name)
            if value is None:
                return 403, "SignatureDoesNotMatch"
            lines.append(f"{name.lower()}:{' '.join(value.split())}")
        canonical = "\n".join([h.command, raw_path, cqs, "\n".join(lines) + "\n",
                               ";".join(signed), "UNSIGNED-PAYLOAD"])
        scope = q["X-Goog-Credential"].split("/", 1)[1]
        to_sign = "\n".join(["GOOG4-RSA-SHA256", q["X-Goog-Date"], scope,
                             hashlib.sha256(canonical.encode()).hexdigest()])
        try:
            public.verify(signature, to_sign.encode(), padding.PKCS1v15(), hashes.SHA256())
        except InvalidSignature:
            return 403, "SignatureDoesNotMatch"
        return 0, ""

    def _xml(self, h: BaseHTTPRequestHandler, raw_path: str, q: dict, body: bytes):
        m = re.fullmatch(r"/([^/]+)/(.+)", raw_path)
        if not m or h.command not in ("GET", "PUT"):
            return 404, _xml_err("NoSuchKey"), {"Content-Type": "application/xml"}
        bucket, name = m.group(1), unquote(m.group(2))
        status, reason = self._verify_v4(h, raw_path, q)
        if status:
            self.xml_requests.append((h.command, name, status))
            return status, _xml_err(reason), {"Content-Type": "application/xml"}
        if h.command == "GET":
            with self._lock:
                obj = self.objects.get((bucket, name))
            if obj is None:
                self.xml_requests.append(("GET", name, 404))
                return 404, _xml_err("NoSuchKey"), {"Content-Type": "application/xml"}
            self.xml_requests.append(("GET", name, 200))
            return 200, obj[0], {"Content-Type": "application/octet-stream",
                                 "x-goog-generation": str(obj[1])}
        rng = h.headers.get("x-goog-content-length-range")
        if rng is not None:                       # (signed: _verify_v4 already checked its value)
            try:
                lo, hi = (int(x) for x in rng.split(","))
            except ValueError:
                return 400, _xml_err("InvalidArgument"), {"Content-Type": "application/xml"}
            if not lo <= len(body) <= hi:
                self.xml_requests.append(("PUT", name, 400))
                return 400, _xml_err("EntityTooLarge"), {"Content-Type": "application/xml"}
        igm = h.headers.get("x-goog-if-generation-match")
        with self._lock:
            cur = self.objects.get((bucket, name))
            if igm is not None and int(igm) != (cur[1] if cur else 0):
                self.xml_requests.append(("PUT", name, 412))
                return 412, _xml_err("PreconditionFailed"), {"Content-Type": "application/xml"}
            self._gen += 1
            self.objects[(bucket, name)] = (body, self._gen)
        self.xml_requests.append(("PUT", name, 200))
        return 200, b"", {"x-goog-generation": str(self._gen)}

    # ---- helpers --------------------------------------------------------------------------------------
    def _resource(self, bucket: str, name: str) -> dict:
        data, gen = self.objects[(bucket, name)]
        return {"kind": "storage#object", "bucket": bucket, "name": name, "size": str(len(data)),
                "generation": str(gen), "metageneration": "1",
                "md5Hash": base64.b64encode(hashlib.md5(data).digest()).decode(),
                "crc32c": _crc(data),
                "id": f"{bucket}/{name}/{gen}"}

    def _store(self, bucket: str, name: str, data: bytes, q: dict) -> tuple[int, dict]:
        with self._lock:
            cur = self.objects.get((bucket, name))
            igm = q.get("ifGenerationMatch")
            if igm is not None and int(igm) != (cur[1] if cur else 0):
                return 412, _err(412, "conditionNotMet")
            self._gen += 1
            self.objects[(bucket, name)] = (data, self._gen)
            return 200, self._resource(bucket, name)

    def _dispatch(self, h: BaseHTTPRequestHandler) -> None:
        u = urlparse(h.path)
        q = {k: v[-1] for k, v in parse_qs(u.query).items()}
        length = int(h.headers.get("Content-Length") or 0)
        body = h.rfile.read(length) if length else b""
        self.requests.append((h.command, u.path, q))
        with self._lock:
            fail = None
            # the client's background bucket-metadata fetch (GET /storage/v1/b/<bucket>) is not an
            # object call under test — never let it consume an injected failure
            bucket_meta = re.fullmatch(r"/storage/v1/b/[^/]+", u.path) is not None
            for i, (status, methods) in enumerate(self._fail):
                if not bucket_meta and (methods is None or h.command in methods):
                    fail = status
                    del self._fail[i]
                    break
        if fail is not None:
            return _send(h, fail, _err(fail, "backendError"))
        try:
            if "X-Goog-Algorithm" in q or "X-Goog-Signature" in q or not (
                    u.path.startswith(("/storage/", "/upload/", "/download/"))):
                status, payload, headers = self._xml(h, u.path, q, body)
            else:
                status, payload, headers = self._route(h, u.path, q, body)
        except KeyError:
            status, payload, headers = 404, _err(404, "notFound"), {}
        _send(h, status, payload, headers)

    def _route(self, h, path: str, q: dict, body: bytes):
        m = re.fullmatch(r"/upload/storage/v1/b/([^/]+)/o", path)
        if m and h.command == "POST":
            bucket = m.group(1)
            kind = q.get("uploadType")
            if kind == "multipart":
                meta, data = _parse_multipart(h.headers["Content-Type"], body)
                return (*self._store(bucket, meta["name"], data, q), {})
            if kind == "media":
                return (*self._store(bucket, q["name"], body, q), {})
            if kind == "resumable":
                meta = json.loads(body or b"{}")
                uid = uuid.uuid4().hex
                self._uploads[uid] = {"bucket": bucket, "name": meta.get("name") or q.get("name"),
                                      "q": q, "data": bytearray()}
                loc = f"{self.url}/upload/storage/v1/b/{bucket}/o?uploadType=resumable&upload_id={uid}"
                return 200, b"", {"Location": loc}
        if m and h.command == "PUT" and q.get("uploadType") == "resumable":
            up = self._uploads[q["upload_id"]]
            up["data"] += body
            rng = h.headers.get("Content-Range", "")
            total = rng.rsplit("/", 1)[-1] if "/" in rng else "*"
            if total != "*" and len(up["data"]) >= int(total):
                del self._uploads[q["upload_id"]]
                return (*self._store(up["bucket"], up["name"], bytes(up["data"]), up["q"]), {})
            return 308, b"", {"Range": f"bytes=0-{len(up['data']) - 1}"}
        m = re.fullmatch(r"/download/storage/v1/b/([^/]+)/o/(.+)", path)
        if m and h.command == "GET":
            bucket, name = m.group(1), unquote(m.group(2))
            data, gen = self.objects[(bucket, name)]
            md5 = base64.b64encode(hashlib.md5(data).digest()).decode()
            return 200, data, {"Content-Type": "application/octet-stream", "x-goog-hash": f"crc32c={_crc(data)},md5={md5}",
                               "x-goog-generation": str(gen)}
        m = re.fullmatch(r"/storage/v1/b/([^/]+)/o/([^/]+)/rewriteTo/b/([^/]+)/o/([^/]+)", path)
        if m and h.command == "POST":
            # server-side copy (slice 4D). ``rewrite_chunk`` > 0 answers in several calls with a
            # ``rewriteToken`` (like GCS for large objects), so the client's token loop is exercised.
            sb, sn, db, dn = m.group(1), unquote(m.group(2)), m.group(3), unquote(m.group(4))
            data, _ = self.objects[(sb, sn)]           # KeyError → 404
            done = len(data)
            if self.rewrite_chunk:
                done = min(len(data), int(q.get("rewriteToken") or 0) + self.rewrite_chunk)
            self.rewrites.append((sn, dn, q.get("rewriteToken")))
            if done < len(data):
                return 200, {"kind": "storage#rewriteResponse", "totalBytesRewritten": str(done),
                             "objectSize": str(len(data)), "done": False,
                             "rewriteToken": str(done)}, {}
            status, resource = self._store(db, dn, data, q)
            if status != 200:
                return status, resource, {}
            return 200, {"kind": "storage#rewriteResponse", "totalBytesRewritten": str(len(data)),
                         "objectSize": str(len(data)), "done": True, "resource": resource}, {}
        m = re.fullmatch(r"/storage/v1/b/([^/]+)/o/(.+)", path)
        if m:
            bucket, name = m.group(1), unquote(m.group(2))
            if h.command == "GET":
                return 200, self._resource(bucket, name), {}
            if h.command == "DELETE":
                with self._lock:
                    del self.objects[(bucket, name)]
                return 204, b"", {}
        m = re.fullmatch(r"/storage/v1/b/([^/]+)/o", path)
        if m and h.command == "GET":
            bucket, prefix = m.group(1), q.get("prefix", "")
            names = sorted(n for (b, n) in self.objects if b == bucket and n.startswith(prefix))
            start = int(q.get("pageToken") or 0)
            page = names[start:start + self.page_size]
            out: dict = {"kind": "storage#objects", "items": [self._resource(bucket, n) for n in page]}
            if start + self.page_size < len(names):
                out["nextPageToken"] = str(start + self.page_size)
            return 200, out, {}
        m = re.fullmatch(r"/storage/v1/b/([^/]+)", path)
        if m and h.command == "GET":
            return 200, {"kind": "storage#bucket", "name": m.group(1), "id": m.group(1),
                         "projectNumber": "0", "location": "US-CENTRAL1"}, {}
        return 404, _err(404, f"no route {h.command} {path}"), {}


def _xml_err(code: str) -> bytes:
    return f"<?xml version='1.0' encoding='UTF-8'?><Error><Code>{code}</Code></Error>".encode()


def _crc(data: bytes) -> str:
    return base64.b64encode(struct.pack(">I", google_crc32c.value(data))).decode()


def _err(code: int, reason: str) -> dict:
    return {"error": {"code": code, "message": reason, "errors": [{"reason": reason, "message": reason}]}}


def _send(h: BaseHTTPRequestHandler, status: int, payload, headers: dict | None = None) -> None:
    data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    h.send_response(status)
    ctype = "application/json" if not isinstance(payload, bytes) else None
    for k, v in (headers or {}).items():
        h.send_header(k, v)
    if ctype and "Content-Type" not in (headers or {}):
        h.send_header("Content-Type", ctype)
    h.send_header("Content-Length", str(len(data)))
    h.end_headers()
    if h.command != "HEAD":
        h.wfile.write(data)


def _parse_multipart(content_type: str, body: bytes) -> tuple[dict, bytes]:
    boundary = re.search(r'boundary="?([^";]+)"?', content_type).group(1).encode()
    parts = [p for p in body.split(b"--" + boundary) if p.strip() not in (b"", b"--")]
    def payload(part: bytes) -> bytes:
        _, _, rest = part.partition(b"\r\n\r\n")
        return rest[:-2] if rest.endswith(b"\r\n") else rest
    meta = json.loads(payload(parts[0]))
    return meta, payload(parts[1])


def object_url(fake: FakeGcs, bucket: str, name: str) -> str:
    return f"{fake.url}/storage/v1/b/{bucket}/o/{quote(name, safe='')}"
