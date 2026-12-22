"""In-build questions: fake CLI → real ask bridge (HTTP mode, over MCP stdio) → real 1D internal API
→ card + waiting → answered via the public API (or timeout → assumed) → tool result → build continues."""

from __future__ import annotations

import json
import threading

import httpx


def _pending_card(build_id):
    from sqlalchemy import select

    from code0.db.engine import session_scope
    from code0.db.models import QuestionCard

    with session_scope() as s:
        card = s.execute(select(QuestionCard).where(QuestionCard.build_id == build_id,
                                                    QuestionCard.status == "pending")).scalar_one_or_none()
        return str(card.id) if card else None


def _tool_result(raw_lines):
    for line in raw_lines:
        ev = json.loads(line)
        if ev.get("type") == "user":
            for block in ev["message"]["content"]:
                if block.get("type") == "tool_result" and block["tool_use_id"].startswith("toolu_fake"):
                    text = block["content"][0]["text"]
                    if text.startswith("{\"answers\""):
                        return json.loads(text), block.get("is_error", False)
    raise AssertionError("no ask_user tool_result in the stream log")


def _raw(build_id):
    from code0.storage import get_storage

    return get_storage().read_log(build_id).decode().splitlines()


def test_question_answered_in_the_ui_flows_back_to_the_agent(fake_claude, running_build, live_server,
                                                              sign_in, h):
    live = live_server()
    fake_claude.use(h.STREAMS / "build_ask.jsonl")
    b, token = running_build()
    result: dict = {}
    t = threading.Thread(target=lambda: result.update(
        status=h.run_worker(b.id, token, verify=h.VerifyStub([(True, None, "")]))))
    t.start()
    try:
        card_id = h.wait_for(lambda: _pending_card(b.id), timeout=30)
        assert h.build_row(b.id).status == "waiting"
        editor = sign_in("editor")
        with httpx.Client(base_url=live.url, headers=editor.cookie_header | editor.headers,
                          timeout=15) as c:
            r = c.post(f"/api/builds/{b.id}/questions/{card_id}/answer",
                       json={"answers": [{"question_id": "q1", "selected": ["Only its creator"]}]})
        assert r.status_code == 200, r.text
    finally:
        t.join(timeout=60)
    assert result["status"] == "succeeded"
    payload, is_error = _tool_result(_raw(b.id))
    assert not is_error
    assert payload == {"answers": [{"question": "Who may delete a todo?", "selected": ["Only its creator"],
                                    "other": None, "assumed": False}], "note": "Answered by Editor"}
    evs = h.build_events(b.id)
    kinds = [e["kind"] for e in evs]
    assert kinds.index("needs_you") < kinds.index("answered") < kinds.index("demo_ready")
    statuses = [e["detail"]["status"] for e in evs if e["kind"] == "status"]
    assert statuses == ["waiting", "running", "succeeded"]
    assert next(e for e in evs if e["kind"] == "needs_you")["title"] == \
        "The build needs you: Need to know who can delete todos"


def test_unanswered_question_times_out_to_the_defaults(fake_claude, running_build, live_server, h,
                                                       monkeypatch):
    from code0.config import reset_settings

    monkeypatch.setenv("CODE0_ANSWER_TIMEOUT_MIN", "0.05")  # 3 s
    reset_settings()
    live_server()
    fake_claude.use(h.STREAMS / "build_ask.jsonl")
    b, token = running_build()
    status = h.run_worker(b.id, token, verify=h.VerifyStub([(True, None, "")]))
    assert status == "succeeded"
    payload, _ = _tool_result(_raw(b.id))
    assert payload["answers"] == [{"question": "Who may delete a todo?", "selected": ["Anyone"],
                                   "other": None, "assumed": True}]
    assert payload["note"] == "Nobody answered in 0.05 min; defaults used"
    evs = h.build_events(b.id)
    assumed = [e for e in evs if e["kind"] == "assumed"]
    assert len(assumed) == 1 and assumed[0]["title"] == "Assumed: Who may delete a todo? → Anyone"
    row = h.build_row(b.id)
    assert "Who may delete a todo? → Anyone" in row.assumptions


def test_bridge_returns_defaults_when_code0_is_unreachable(fake_claude, running_build, monkeypatch, h):
    """No server listening at the bridge's URL: the bridge retries until deadline + grace, then answers
    with the defaults. (The worker itself reaches the live service; the service hands the bridge the
    unreachable ``CODE0_INTERNAL_URL`` through the claim config.)"""
    from code0.config import reset_settings

    monkeypatch.setenv("CODE0_INTERNAL_URL", "http://127.0.0.1:9")  # nothing listens on port 9
    monkeypatch.setenv("CODE0_ANSWER_TIMEOUT_MIN", "0.01")
    monkeypatch.setenv("CODE0_ASKBRIDGE_UNREACHABLE_GRACE_S", "1")
    reset_settings()
    fake_claude.use(h.STREAMS / "build_ask.jsonl")
    b, token = running_build()
    assert h.run_worker(b.id, token, verify=h.VerifyStub([(True, None, "")])) == "succeeded"
    payload, is_error = _tool_result(_raw(b.id))
    assert not is_error and payload["note"] == "code0 was unreachable; defaults used"
    assert payload["answers"][0]["selected"] == ["Anyone"] and payload["answers"][0]["assumed"] is True
