"""BuildSummary / BuildDetail Phase-3 fields (slice 3A; spec/api.md → Builds → "Phase 3 additions")."""

from __future__ import annotations

import uuid

import pytest

from code0.config import reset_settings
from code0.db.engine import session_scope
from code0.db.models import Build

SUMMARY_DEFAULTS = {"notify": False, "retry_count": 0, "partial_demo_url": None}
DETAIL_DEFAULTS = {"answer_timeout_min": 30.0, "answer_timeout_custom": False, "notify": False,
                   "retry_count": 0, "max_retries": 3, "can_retry": False, "hints": [],
                   "partial_demo": None}


def _hdr(who):
    return who.cookie_header


async def _detail(client, who, build_id):
    r = await client.get(f"/api/builds/{build_id}", headers=_hdr(who))
    assert r.status_code == 200, r.text
    return r.json()


async def _summary(client, who, build_id):
    r = await client.get("/api/builds", headers=_hdr(who))
    assert r.status_code == 200, r.text
    return next(b for b in r.json()["builds"] if b["id"] == build_id)


async def test_detail_and_summary_expose_every_phase3_field_with_defaults(client, sign_in,
                                                                         make_build):
    v = sign_in("viewer")
    b = make_build()
    detail = await _detail(client, v, b.id)
    for key, value in (SUMMARY_DEFAULTS | DETAIL_DEFAULTS).items():
        assert key in detail, key
        assert detail[key] == value, (key, detail[key])
    summary = await _summary(client, v, b.id)
    for key, value in SUMMARY_DEFAULTS.items():
        assert summary[key] == value, key
    # Detail-only fields stay off the summary (it stays small for the list page).
    assert not {"hints", "partial_demo", "max_retries", "can_retry"} & set(summary)


async def test_create_response_carries_the_phase3_fields(client, sign_in, monkeypatch):
    from code0.builds import queue

    monkeypatch.setattr(queue, "ON_BUILD_CREATED", [])
    e = sign_in("editor")
    r = await client.post("/api/builds", json={"idea": "a booking page for our meeting rooms"},
                          headers=e.cookie_header | e.headers)
    assert r.status_code == 201, r.text
    for key, value in (SUMMARY_DEFAULTS | DETAIL_DEFAULTS).items():
        assert r.json()[key] == value, key


async def test_custom_values_failed_build_and_hints(client, sign_in, make_build):
    v = sign_in("viewer")
    by = uuid.uuid4()
    hints = [{"hint": "use the normal stack", "by": str(by), "by_name": "Ana",
              "at": "2026-12-01T10:00:00+00:00", "failure_kind": "agent_blocked",
              "failure_reason": "The build agent stopped: COBOL rule"}]
    b = make_build(status="failed", answer_timeout_min=5.0, notify=True, retry_count=1,
                   hints=hints, failure_kind="crashed", failure_reason="It crashed.")
    d = await _detail(client, v, b.id)
    assert (d["answer_timeout_min"], d["answer_timeout_custom"], d["notify"], d["retry_count"]) == \
        (5.0, True, True, 1)
    assert d["can_retry"] is True and d["max_retries"] == 3
    assert d["hints"] == [{"hint": "use the normal stack", "by_name": "Ana",
                           "at": "2026-12-01T10:00:00+00:00", "failure_kind": "agent_blocked",
                           "failure_reason": "The build agent stopped: COBOL rule"}]
    assert str(by) not in str(d)  # the editor's uuid is internal
    s = await _summary(client, v, b.id)
    assert (s["notify"], s["retry_count"], s["partial_demo_url"]) == (True, 1, None)


@pytest.mark.parametrize("status, retry_count, max_retries, can_retry", [
    ("failed", 0, 3, True), ("failed", 2, 3, True), ("failed", 3, 3, False),
    ("failed", 5, 3, False), ("failed", 0, 0, False),
    ("succeeded", 0, 3, False), ("running", 1, 3, False), ("cancelled", 0, 3, False),
])
async def test_can_retry_rule(client, sign_in, make_build, monkeypatch, status, retry_count,
                              max_retries, can_retry):
    monkeypatch.setenv("CODE0_MAX_RETRIES", str(max_retries))
    reset_settings()
    v = sign_in("viewer")
    b = make_build(status=status, retry_count=retry_count)
    d = await _detail(client, v, b.id)
    assert (d["can_retry"], d["max_retries"]) == (can_retry, max_retries)


async def test_effective_timeout_follows_the_setting_when_not_custom(client, sign_in, make_build,
                                                                     monkeypatch):
    monkeypatch.setenv("CODE0_ANSWER_TIMEOUT_MIN", "45")
    reset_settings()
    v = sign_in("viewer")
    plain = make_build()
    custom = make_build(answer_timeout_min=480.0)
    d1, d2 = await _detail(client, v, plain.id), await _detail(client, v, custom.id)
    assert (d1["answer_timeout_min"], d1["answer_timeout_custom"]) == (45.0, False)
    assert (d2["answer_timeout_min"], d2["answer_timeout_custom"]) == (480.0, True)


async def test_partial_demo_fields_come_from_demos_partial_describe(client, sign_in, make_build,
                                                                    monkeypatch):
    """The serialiser takes ``partial_demo`` / ``partial_demo_url`` from ``describe()`` (3C fills it)."""
    from code0.demos import partial

    v = sign_in("viewer")
    b = make_build(status="failed")
    seen: list[str] = []

    def fake_describe(session, build: Build):
        seen.append(build.id)
        return {"url": f"/apps/{build.id}/", "sha": "abc1234", "subject": "phase 1 list page"}

    def fake_describe_from(build: Build, gated):   # 5H (M7): GET /api/builds batches gated commits
        return fake_describe(None, build)

    monkeypatch.setattr(partial, "describe", fake_describe)
    monkeypatch.setattr(partial, "describe_from", fake_describe_from)
    d = await _detail(client, v, b.id)
    assert d["partial_demo"] == {"url": f"/apps/{b.id}/", "sha": "abc1234",
                                 "subject": "phase 1 list page"}
    assert d["partial_demo_url"] == f"/apps/{b.id}/" and d["demo_url"] is None
    s = await _summary(client, v, b.id)
    assert s["partial_demo_url"] == f"/apps/{b.id}/"
    assert b.id in seen


async def test_stub_describe_is_none_and_other_tenant_is_404(client, sign_in, make_build,
                                                             make_user):
    from code0.demos import partial

    other = make_user(email="x@else.in", tenant="elsewhere")
    b = make_build(tenant="elsewhere", user=other, status="failed")
    with session_scope() as s:
        assert partial.describe(s, s.get(Build, b.id)) is None
    v = sign_in("viewer")
    r = await client.get(f"/api/builds/{b.id}", headers=_hdr(v))
    assert r.status_code == 404 and r.json()["error"]["code"] == "not_found"


async def test_malformed_hint_entries_are_skipped(client, sign_in, make_build):
    v = sign_in("viewer")
    b = make_build(status="failed", hints=["not-a-dict", {"hint": "ok", "by_name": "Bo"}])
    d = await _detail(client, v, b.id)
    assert d["hints"] == [{"hint": "ok", "by_name": "Bo", "at": None, "failure_kind": None,
                           "failure_reason": None}]
