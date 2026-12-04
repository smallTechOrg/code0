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
        "dedupe_key": "code0:b_abc:7",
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
