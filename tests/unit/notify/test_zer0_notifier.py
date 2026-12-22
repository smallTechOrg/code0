"""``Zer0HubNotifier`` against the fake Zer0 notify endpoint: contract body, Basic auth, outcome
mapping (spec/api.md → "Outbound: Zer0 notify"); ``get_notifier`` selection."""

from __future__ import annotations

import base64
import logging
import socket
from datetime import UTC, datetime

import pytest

from code0.config import get_settings, reset_settings
from code0.notify.base import Notification, get_notifier, reset_notifier
from code0.notify.log import LogNotifier, NullNotifier
from code0.notify.zer0 import Zer0HubNotifier, basic_auth

N = Notification(tenant="smalltech", recipient_sub="u_8f3a", kind="needs_you", build_id="b_abc",
                 event_seq=7, title="code0 needs you: Grocery list", text="Questions: Colour?",
                 url="https://c/b/b_abc", demo_url=None,
                 deadline_at=datetime(2026, 12, 4, 15, 10, tzinfo=UTC))


def notifier(fake, secret=None, **kw) -> Zer0HubNotifier:
    return Zer0HubNotifier(fake.url, fake.client_id, secret or fake.client_secret, **kw)


def test_dedupe_key():
    assert N.dedupe_key == "code0:b_abc:7"


def test_contract_body_and_basic_auth(fake_notify):
    result = notifier(fake_notify).send(N)
    assert (result.ok, result.permanent, result.reason) == (True, False, "")
    [req] = fake_notify.requests
    assert req["path"] == "/api/agents/notify"
    assert req["basic"] == ("code0", fake_notify.client_secret)
    assert req["headers"]["Content-Type"] == "application/json"
    assert req["body"] == {
        "v": 1, "agent": "code0", "tenant": "smalltech", "recipient_sub": "u_8f3a",
        "kind": "needs_you", "title": "code0 needs you: Grocery list", "text": "Questions: Colour?",
        "url": "https://c/b/b_abc", "demo_url": None, "deadline_at": "2026-12-04T15:10:00Z",
        "dedupe_key": "code0:b_abc:7", "ref": "b_abc",
    }


def test_basic_auth_url_encodes_like_the_token_endpoint():
    header = basic_auth("code0", "a:b/c d")
    assert base64.b64decode(header.removeprefix("Basic ")).decode() == "code0:a%3Ab%2Fc%20d"


@pytest.mark.parametrize("status,body,ok,permanent,reason", [
    (202, {"delivered": True}, True, False, ""),
    (200, {"delivered": False, "reason": "no_slack_link"}, False, True, "no_slack_link"),
    (200, {"delivered": False, "reason": "<script>bad reason"}, False, True, "not_delivered"),
    (200, {"delivered": False}, False, True, "not_delivered"),
    (200, {"something": "else"}, False, False, "bad_response"),
    (400, {"error": "bad"}, False, True, "http_400"),
    (403, {}, False, True, "http_403"),
    (404, {}, False, True, "http_404"),
    (429, {}, False, False, "http_429"),
    (500, {}, False, False, "http_500"),
    (503, {}, False, False, "http_503"),
])
def test_outcome_mapping(fake_notify, status, body, ok, permanent, reason):
    fake_notify.script([(status, body)])
    r = notifier(fake_notify).send(N)
    assert (r.ok, r.permanent, r.reason) == (ok, permanent, reason)


def test_wrong_secret_is_permanent_401_logged_at_error_without_the_secret(fake_notify, caplog):
    caplog.set_level(logging.DEBUG)
    wrong = "wrong-secret-value-" + "w" * 20
    r = notifier(fake_notify, secret=wrong).send(N)
    assert (r.ok, r.permanent, r.reason) == (False, True, "http_401")
    errors = [rec for rec in caplog.records if rec.levelno >= logging.ERROR]
    assert [rec.getMessage() for rec in errors] == ["notify_unauthorized"]
    assert wrong not in caplog.text and fake_notify.client_secret not in caplog.text
    assert basic_auth("code0", wrong).split()[1] not in caplog.text


def test_timeout_is_transient(fake_notify):
    fake_notify.delay_s = 1.0
    r = notifier(fake_notify, timeout_s=0.2).send(N)
    assert (r.ok, r.permanent, r.reason) == (False, False, "timeout")


def test_connection_refused_is_transient_and_never_raises():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    r = Zer0HubNotifier(f"http://127.0.0.1:{port}/api/agents/notify", "code0", "x" * 20).send(N)
    assert (r.ok, r.permanent, r.reason) == (False, False, "connect_error")


def test_repr_hides_the_secret(fake_notify):
    assert fake_notify.client_secret not in repr(notifier(fake_notify))


def test_log_notifier_writes_one_notify_line(caplog):
    caplog.set_level(logging.INFO, logger="code0.notify")
    r = LogNotifier().send(N)
    assert r.ok
    [rec] = [rec for rec in caplog.records if rec.getMessage() == "notify"]
    assert (rec.notifier, rec.kind, rec.build_id, rec.dedupe_key) == ("log", "needs_you", "b_abc",
                                                                      "code0:b_abc:7")


def test_get_notifier_follows_the_setting(monkeypatch, fake_notify):
    assert isinstance(get_notifier(), NullNotifier) and get_notifier().name == "none"
    monkeypatch.setenv("CODE0_NOTIFIER", "log")
    reset_settings()
    assert isinstance(get_notifier(), LogNotifier)
    monkeypatch.setenv("CODE0_NOTIFIER", "zer0")
    monkeypatch.setenv("CODE0_ZER0_NOTIFY_URL", fake_notify.url)
    monkeypatch.setenv("CODE0_ZER0_CLIENT_SECRET", fake_notify.client_secret)
    reset_settings()
    n = get_notifier()
    assert isinstance(n, Zer0HubNotifier) and n.url == fake_notify.url
    assert get_notifier() is n           # cached while the settings are unchanged
    reset_notifier()
    assert get_notifier() is not n


def test_zer0_without_secret_refuses_to_start(monkeypatch):
    monkeypatch.setenv("CODE0_NOTIFIER", "zer0")
    monkeypatch.setenv("CODE0_ZER0_NOTIFY_URL", "http://127.0.0.1:9/api/agents/notify")
    monkeypatch.delenv("CODE0_ZER0_CLIENT_SECRET", raising=False)
    reset_settings()
    with pytest.raises(ValueError, match="CODE0_NOTIFIER=zer0"):
        get_settings()


# ---- F2: a whole send has a wall-clock cap; redirects are never followed ---------------------------


class RawServer:
    """A loopback TCP server answering every connection with ``handler(conn)`` (own thread)."""

    def __init__(self, handler):
        import threading

        self.handler = handler
        self.hits: list[bytes] = []
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.sock.settimeout(0.2)
        self.port = self.sock.getsockname()[1]
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/api/agents/notify"

    def _serve(self):
        import threading

        while not self._stop.is_set():
            try:
                conn, _ = self.sock.accept()
            except OSError:
                continue
            threading.Thread(target=self._one, args=(conn,), daemon=True).start()

    def _one(self, conn):
        with conn:
            conn.settimeout(5)
            data = b""
            try:
                while b"\r\n\r\n" not in data:
                    chunk = conn.recv(65536)
                    if not chunk:
                        return
                    data += chunk
                self.hits.append(data)
                self.handler(conn, self._stop)
            except OSError:
                pass

    def close(self):
        self._stop.set()
        self.sock.close()
        self._thread.join(timeout=5)


def _drip(prefix: bytes, unit: bytes, every_s: float):
    def handler(conn, stop):
        conn.sendall(prefix)
        while not stop.is_set():
            conn.sendall(unit)
            stop.wait(every_s)
    return handler


@pytest.mark.parametrize("prefix,unit", [
    # headers arrive at once, then the body drips one byte every 0.1 s: each read is "fast"
    (b"HTTP/1.1 202 Accepted\r\nContent-Type: application/json\r\nContent-Length: 100000\r\n\r\n", b" "),
    # the status line and headers themselves drip (an endless header)
    (b"HTTP/1.1 202 Accepted\r\nX-Slow: ", b"a"),
])
def test_slow_drip_server_is_cut_off_by_the_total_cap(prefix, unit):
    import time

    server = RawServer(_drip(prefix, unit, 0.1))
    try:
        n = Zer0HubNotifier(server.url, "code0", "x" * 20, timeout_s=10.0, total_s=1.0)
        t0 = time.monotonic()
        r = n.send(N)
        elapsed = time.monotonic() - t0
    finally:
        server.close()
    assert (r.ok, r.permanent, r.reason) == (False, False, "timeout")
    assert elapsed < 2.5, elapsed      # per-phase timeout is 10 s; the total cap (1 s) wins
    assert len(server.hits) == 1


def test_max_s_lowers_the_cap_for_one_send():
    import time

    server = RawServer(_drip(b"HTTP/1.1 202 Accepted\r\nX-Slow: ", b"a", 0.1))
    try:
        n = Zer0HubNotifier(server.url, "code0", "x" * 20, total_s=30.0)
        t0 = time.monotonic()
        r = n.send(N, max_s=0.5)
        elapsed = time.monotonic() - t0
    finally:
        server.close()
    assert r.reason == "timeout" and elapsed < 2.0


def test_total_cap_is_below_the_outbox_lease():
    from code0.notify import outbox, zer0

    assert zer0.TOTAL_S < outbox.LEASE_S
    assert Zer0HubNotifier("http://x", "code0", "x" * 20).total_s == zer0.TOTAL_S


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_redirect_is_permanent_and_not_followed(status):
    target = RawServer(lambda conn, stop: conn.sendall(
        b"HTTP/1.1 202 Accepted\r\nContent-Type: application/json\r\nContent-Length: 19\r\n\r\n"
        b'{"delivered": true}'))
    location = target.url.encode()
    redirect = RawServer(lambda conn, stop: conn.sendall(
        b"HTTP/1.1 " + str(status).encode() + b" Moved\r\nLocation: " + location +
        b"\r\nContent-Length: 0\r\n\r\n"))
    secret = "redirect-secret-" + "r" * 20
    try:
        r = Zer0HubNotifier(redirect.url, "code0", secret).send(N)
    finally:
        redirect.close()
        target.close()
    assert (r.ok, r.permanent, r.reason) == (False, True, f"http_{status}")
    assert len(redirect.hits) == 1 and b"authorization: basic" in redirect.hits[0].lower()
    assert target.hits == []           # the credentials never reached the redirect target


def test_oversized_2xx_body_is_a_bad_response():
    body = b'{"delivered": true, "pad": "' + b"x" * 70000 + b'"}'
    server = RawServer(lambda conn, stop: conn.sendall(
        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: " +
        str(len(body)).encode() + b"\r\n\r\n" + body))
    try:
        r = Zer0HubNotifier(server.url, "code0", "x" * 20).send(N)
    finally:
        server.close()
    assert (r.ok, r.permanent, r.reason) == (False, False, "bad_response")


def test_deadline_transport_really_routes_through_the_deadline_backend():
    """``deadline_transport`` swaps httpx's private ``_pool``; if an httpx release renames it, the
    swap would silently become a no-op and the wall-clock cap would vanish. Fail loudly instead."""
    import time

    import httpcore
    import httpx

    from code0.notify.zer0 import _DeadlineBackend, deadline_transport

    transport = deadline_transport(time.monotonic() + 5)
    pool = transport._pool  # noqa: SLF001
    assert isinstance(pool, httpcore.ConnectionPool)
    assert isinstance(pool._network_backend, _DeadlineBackend)  # noqa: SLF001

    # behavioural: an already-expired deadline must stop the request before any byte is sent
    server = RawServer(lambda conn, stop: conn.sendall(
        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 19\r\n\r\n"
        b'{"delivered": true}'))
    try:
        with httpx.Client(transport=deadline_transport(time.monotonic() - 1), trust_env=False) as c:
            with pytest.raises(httpx.ConnectTimeout, match="total send time exceeded"):
                c.post(server.url, json={})
    finally:
        server.close()
    assert server.hits == []
