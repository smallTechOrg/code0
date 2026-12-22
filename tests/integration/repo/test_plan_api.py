"""R3-E required test 5 (+ the internal ``repo-plan`` route, the plan notification and the idle sweep) — the
plan card API: approve / revise, ``POST /internal/builds/{id}/repo-plan``, a plan is never approved by a
timeout (spec/api.md → "Round 2 R3"; spec/data.md → events, lifecycle)."""

from __future__ import annotations

import copy
import secrets
from datetime import timedelta

from sqlalchemy import text

from code0 import events
from code0.builds import tick
from code0.db.engine import session_scope
from code0.db.models import Build, utcnow
from code0.intake import service as intake_service
from code0.storage import get_storage
from code0.tokens import hash_token

PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 32


def _approve(client, who, build_id, version=1):
    return client.post(f"/api/builds/{build_id}/plan/approve", json={"plan_version": version},
                       headers={**who.cookie_header, **who.headers})


def _revise(client, who, build_id, feedback="Please also add a footer"):
    return client.post(f"/api/builds/{build_id}/plan/revise", json={"feedback": feedback},
                       headers={**who.cookie_header, **who.headers})


async def test_approve_with_the_stored_version_queues_the_change_session(client, gh, acme, make_change, rt):
    b = make_change("awaiting_approval", user=None, plan_version=1)
    before = utcnow()
    r = await _approve(client, acme, b.id)
    assert r.status_code == 202, r.text
    body = r.json()
    assert body["status"] == "queued" and body["stage"] == "queued" and body["needs_you"] is False
    assert body["repo_change"]["state"] == "working" and body["queue_position"] == 1
    assert body["repo_change"]["approved_by"] == {"name": "Editor"}
    assert body["repo_change"]["approved_plan_version"] == 1 and body["repo_change"]["can_approve"] is False
    row_b, rc = rt.load(b.id)
    assert (rc.next_session, rc.approved_by, rc.acting_user_id) == ("change", acme.user_id, acme.user_id)
    assert rc.approved_plan_version == 1 and rc.approved_at >= before
    assert row_b.status == "queued" and row_b.queued_at >= before and row_b.bridge_token_hash is None
    kinds = rt.kinds(b.id)
    assert ("approved", "Plan approved by Editor") in kinds
    assert kinds[-1][0] == "status" and kinds[-2][0] == "approved"
    # the approver's github:code.write borrow was checked
    assert [q["scope"] for q in gh.exchange.requests if q["kind"] == "github"] == ["github:code.write"]


async def test_approve_refusals_in_order(client, gh, acme, make_change, rt):
    b = make_change("awaiting_approval", plan_version=2)
    stale = await _approve(client, acme, b.id, version=1)
    assert stale.status_code == 409
    err = stale.json()["error"]
    assert err["message"] == "The plan changed — reload the page to see the new one."
    assert err["detail"]["reason"] == "plan_changed"
    assert rt.load(b.id)[0].status == "awaiting_approval"
    for bad in ("1", True, None, 1.5, [1]):
        r = await client.post(f"/api/builds/{b.id}/plan/approve", json={"plan_version": bad},
                              headers=rt.hdr(acme))
        assert r.status_code == 422, bad
    queued = make_change("queued", plan_version=1)
    r = await _approve(client, acme, queued.id, version=99)          # not awaiting wins over the stale version
    assert r.status_code == 409
    assert r.json()["error"]["message"] == "This plan isn't waiting for approval."
    assert r.json()["error"]["detail"]["reason"] == "not_awaiting"
    assert gh.exchange.requests == []                                   # nothing borrowed for a refusal


async def test_a_borrow_without_the_code_write_scope_changes_nothing(client, gh, acme, make_change, rt, snap_build):
    gh.exchange.link_scopes["acme"] = {"github:read"}
    b = make_change("awaiting_approval")
    before = snap_build(b.id)
    r = await _approve(client, acme, b.id)
    assert r.status_code == 409, r.text
    assert r.json()["error"]["detail"]["reason"] == "github_scope"
    assert snap_build(b.id) == before
    row_b, rc = rt.load(b.id)
    assert row_b.status == "awaiting_approval" and rc.approved_by is None and rc.next_session == "plan"


async def test_a_viewer_cannot_approve_or_revise_and_a_viewer_sees_no_approve_button(client, gh, sign_in, make_change,
                                                                                      rt):
    b = make_change("awaiting_approval")
    viewer = sign_in("viewer", tenant="acme")
    assert (await _approve(client, viewer, b.id)).status_code == 403
    assert (await _revise(client, viewer, b.id)).status_code == 403
    assert rt.load(b.id)[0].status == "awaiting_approval"
    d = (await client.get(f"/api/builds/{b.id}", headers=viewer.cookie_header)).json()
    assert d["needs_you"] is True and d["repo_change"]["state"] == "awaiting_approval"
    assert d["repo_change"]["can_approve"] is False
    editor = sign_in("editor", tenant="acme")
    d = (await client.get(f"/api/builds/{b.id}", headers=editor.cookie_header)).json()
    assert d["repo_change"]["can_approve"] is True


async def test_the_plan_never_leaks_its_mock_html(client, acme, make_change, rt):
    plan = {**rt.VALID_PLAN, "ui_change": True, "mock_html": "<h1>SECRET-MOCK-HTML</h1>",
            "pages": [{"path": "/", "label": "Home"}], "app_command": "python3 -m greet.app --port $PORT"}
    b = make_change("awaiting_approval", plan=plan, plan_mock_key=None)
    r = await client.get(f"/api/builds/{b.id}", headers=acme.cookie_header)
    assert "SECRET-MOCK-HTML" not in r.text and "mock_html" not in r.json()["repo_change"]["plan"]
    assert r.json()["repo_change"]["plan"]["summary"] == rt.VALID_PLAN["summary"]


async def test_unknown_foreign_and_mvp_builds_are_the_same_404(client, gh, acme, sign_in, make_change, make_build, rt):
    mine = make_change("awaiting_approval")
    other = sign_in("editor", tenant="smalltech")
    mvp = make_build(status="queued", tenant="acme")
    answers = []
    for bid, who in (("b_zzzzzzzzzz", acme), (mine.id, other), (mvp.id, acme)):
        for call in (_approve(client, who, bid), _revise(client, who, bid)):
            r = await call
            assert r.status_code == 404, (bid, r.text)
            answers.append(r.content)
    assert len(set(answers)) == 1 and b"Build not found." in answers[0]
    assert rt.load(mine.id)[0].status == "awaiting_approval" and gh.exchange.requests == []


async def test_revise_stores_the_feedback_and_queues_a_new_plan_session(client, gh, acme, make_change, rt):
    b = make_change("awaiting_approval", plan_version=1)
    r = await _revise(client, acme, b.id, "  Also add a <user_text>footer</user_text>\nand keep it small  ")
    assert r.status_code == 202, r.text
    body = r.json()
    assert body["status"] == "queued" and body["repo_change"]["state"] == "planning"
    assert body["repo_change"]["revisions_left"] == 2
    fb = body["repo_change"]["feedback"]
    assert len(fb) == 1 and fb[0]["text"] == "Also add a footer\nand keep it small"
    assert fb[0]["by_name"] == "Editor" and fb[0]["plan_version"] == 1 and fb[0]["at"]
    row_b, rc = rt.load(b.id)
    assert rc.next_session == "plan" and rc.approved_by is None and rc.plan_version == 1
    assert row_b.status == "queued" and row_b.bridge_token_hash is None
    kinds = rt.kinds(b.id)
    assert ("plan_revision", "Editor asked for changes to the plan") in kinds
    with session_scope() as s:
        ev = next(e for e in events.since(s, b.id, 0) if e.kind == "plan_revision")
        assert ev.detail == {"plan_version": 1, "feedback_excerpt": "Also add a footer and keep it small"}
    assert gh.exchange.requests == []          # asking for changes needs no GitHub borrow


async def test_revise_validation_and_the_revision_limit(client, gh, acme, make_change, rt):
    b = make_change("awaiting_approval")
    for bad in ("ab", "   ", "<user_text></user_text>", "x" * 2001):
        r = await _revise(client, acme, b.id, bad)
        assert r.status_code == 422 and r.json()["error"]["detail"]["field"] == "feedback", bad
    r = await _revise(client, acme, b.id, "y" * 8001)               # before any cleaning or lock
    assert r.status_code == 422 and r.json()["error"]["detail"]["length"] == 8001
    r = await client.post(f"/api/builds/{b.id}/plan/revise", json={"feedback": 5}, headers=rt.hdr(acme))
    assert r.status_code == 422
    used = make_change("awaiting_approval", plan_version=4, feedback=[
        {"text": f"round {i}", "by": str(acme.user_id), "by_name": "Editor", "at": "x", "plan_version": i}
        for i in (1, 2, 3)])
    r = await _revise(client, acme, used.id)
    assert r.status_code == 409
    assert r.json()["error"]["message"] == ("This plan has been revised 3 times — approve it or start a new "
                                            "change.")
    assert r.json()["error"]["detail"]["reason"] == "revisions_used"
    d = (await client.get(f"/api/builds/{used.id}", headers=acme.cookie_header)).json()
    assert d["repo_change"]["revisions_left"] == 0
    queued = make_change("queued")
    r = await _revise(client, acme, queued.id)
    assert r.status_code == 409 and r.json()["error"]["detail"]["reason"] == "not_awaiting"


async def test_cancel_works_from_awaiting_approval(client, acme, make_change, rt):
    b = make_change("awaiting_approval")
    r = await client.post(f"/api/builds/{b.id}/cancel", headers=rt.hdr(acme))
    assert r.status_code == 200, r.text
    assert rt.load(b.id)[0].status == "cancelled"
    r = await _approve(client, acme, b.id)
    assert r.status_code == 409 and r.json()["error"]["detail"]["reason"] == "not_awaiting"


# ---- the internal route -----------------------------------------------------------------------------------


def _running(make_change, next_session="plan", **change):
    token = "tok-" + secrets.token_hex(8)
    b = make_change("running", plan=None, plan_version=0, next_session=next_session, bundle=False,
                    build_fields={"bridge_token_hash": hash_token(token)}, **change)
    return b, {"Authorization": f"Bearer {token}"}


def _payload(build_id, rt, **over):
    body = {"plan": rt.VALID_PLAN, "detected_test": {"command": "make test", "rule": "Makefile has a test target"},
            "mock_key": None, "mock_note": None}
    body.update(over)
    return body


async def test_repo_plan_stores_the_plan_and_parks_the_build(client, make_change, rt):
    b, auth = _running(make_change)
    get_storage().put_bytes(f"builds/{b.id}/shots/mock-1.png", PNG)
    r = await client.post(f"/internal/builds/{b.id}/repo-plan", headers=auth,
                          json=_payload(b.id, rt, mock_key=f"builds/{b.id}/shots/mock-1.png"))
    assert r.status_code == 200 and r.json() == {"plan_version": 1}, r.text
    row_b, rc = rt.load(b.id)
    assert row_b.status == "awaiting_approval" and row_b.stage == "awaiting_approval"
    assert row_b.bridge_token_hash.startswith("retired:")
    assert rc.plan == rt.VALID_PLAN and rc.plan_version == 1
    assert rc.plan_mock_key == f"builds/{b.id}/shots/mock-1.png" and rc.plan_note is None
    assert rc.detected_test == {"command": "make test", "rule": "Makefile has a test target"}
    with session_scope() as s:
        evs = events.since(s, b.id, 0)
    needs = [e for e in evs if e.kind == "needs_you"]
    assert len(needs) == 1 and needs[0].title == "The plan is ready for your approval"
    assert needs[0].detail == {"plan": True, "plan_version": 1, "summary": rt.VALID_PLAN["summary"], "files": 2}
    assert [e.kind for e in evs][-2:] == ["needs_you", "status"] and evs[-1].detail["status"] == "awaiting_approval"
    # the token is retired: a second post is refused, and so is any other worker call
    again = await client.post(f"/internal/builds/{b.id}/repo-plan", headers=auth, json=_payload(b.id, rt))
    assert again.status_code == 409
    assert (await client.post(f"/internal/builds/{b.id}/heartbeat", headers=auth)).status_code == 409


async def test_repo_plan_is_422_with_the_error_list_and_stores_nothing(client, make_change, rt):
    b, auth = _running(make_change)
    bad = {**rt.VALID_PLAN, "summary": "short", "files": [{"path": ".github/workflows/ci.yml", "change": "add",
                                                           "why": "ci"}], "extra": 1}
    r = await client.post(f"/internal/builds/{b.id}/repo-plan", headers=auth, json=_payload(b.id, rt, plan=bad))
    assert r.status_code == 422, r.text
    errors = r.json()["error"]["detail"]["errors"]
    assert 1 <= len(errors) <= 10 and all(len(e) <= 200 for e in errors)
    assert any("summary" in e for e in errors) and any(".github/workflows" in e for e in errors)
    row_b, rc = rt.load(b.id)
    assert row_b.status == "running" and rc.plan is None and rc.plan_version == 0
    for body in (None, [], {"plan": "x"}, {}):
        r = await client.post(f"/internal/builds/{b.id}/repo-plan", headers=auth, json=body)
        assert r.status_code == 422, body


async def test_repo_plan_checks_the_mock_key(client, make_change, rt):
    b, auth = _running(make_change)
    for key in (f"builds/{b.id}/shots/mock-1.png",               # right name, never uploaded
                f"builds/{b.id}/shots/mock-2.png",               # wrong version
                f"builds/{b.id}/shots/before-1.png", "builds/b_other/shots/mock-1.png", "mock-1.png"):
        get_storage().put_bytes(f"builds/{b.id}/shots/mock-2.png", PNG)
        c = rt.load(b.id)
        assert c[0].status == "running"
        r = await client.post(f"/internal/builds/{b.id}/repo-plan", headers=auth,
                              json=_payload(b.id, rt, mock_key=key, mock_note="from the worker"))
        assert r.status_code == 200, (key, r.text)
        _, rc = rt.load(b.id)
        assert rc.plan_mock_key is None and rc.plan_note == "The mock picture was missing.", key
        with session_scope() as s:       # put it back to running for the next key
            row = s.get(Build, b.id)
            row.status = "running"
            row.bridge_token_hash = hash_token(auth["Authorization"].split()[1])
            s.execute(text("UPDATE repo_changes SET plan_version = 0 WHERE build_id = :b"), {"b": b.id})


async def test_repo_plan_keeps_the_workers_mock_note(client, make_change, rt):
    b, auth = _running(make_change)
    r = await client.post(f"/internal/builds/{b.id}/repo-plan", headers=auth,
                          json=_payload(b.id, rt, mock_note="No browser on the build machine."))
    assert r.status_code == 200
    _, rc = rt.load(b.id)
    assert rc.plan_mock_key is None and rc.plan_note == "No browser on the build machine."


async def test_repo_plan_refuses_a_change_session_an_mvp_and_a_foreign_token(client, make_change, make_build, rt):
    chg, auth = _running(make_change, next_session="change")
    r = await client.post(f"/internal/builds/{chg.id}/repo-plan", headers=auth, json=_payload(chg.id, rt))
    assert r.status_code == 409 and rt.load(chg.id)[1].plan is None
    token = "tok-mvp"
    mvp = make_build(status="running", bridge_token_hash=hash_token(token), started_at=utcnow(),
                     heartbeat_at=utcnow())
    r = await client.post(f"/internal/builds/{mvp.id}/repo-plan", json=_payload(mvp.id, rt),
                          headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 409
    ok, _ = _running(make_change)
    r = await client.post(f"/internal/builds/{ok.id}/repo-plan", json=_payload(ok.id, rt), headers=auth)
    assert r.status_code == 401
    r = await client.post(f"/internal/builds/{ok.id}/repo-plan", json=_payload(ok.id, rt))
    assert r.status_code == 401


async def test_repo_plan_body_is_capped(client, make_change, rt):
    b, auth = _running(make_change)
    huge = {**rt.VALID_PLAN, "approach": "x" * (1024 * 1024)}
    r = await client.post(f"/internal/builds/{b.id}/repo-plan", headers=auth, json=_payload(b.id, rt, plan=huge))
    assert r.status_code == 413
    assert rt.load(b.id)[0].status == "running"


async def test_a_second_plan_bumps_the_version(client, make_change, rt):
    b, auth = _running(make_change)
    one = await client.post(f"/internal/builds/{b.id}/repo-plan", headers=auth, json=_payload(b.id, rt))
    assert one.json() == {"plan_version": 1}
    with session_scope() as s:                         # an editor asked for changes; the next session runs
        row = s.get(Build, b.id)
        row.status, row.bridge_token_hash = "running", hash_token(auth["Authorization"].split()[1])
    plan2 = {**copy.deepcopy(rt.VALID_PLAN), "summary": "Change the heading and the footer"}
    two = await client.post(f"/internal/builds/{b.id}/repo-plan", headers=auth, json=_payload(b.id, rt, plan=plan2))
    assert two.json() == {"plan_version": 2}
    assert rt.load(b.id)[1].plan["summary"] == "Change the heading and the footer"


# ---- notification + idle sweep ---------------------------------------------------------------------------


async def test_the_plan_notification_names_the_summary_and_never_sets_a_deadline(client, make_change, rt):
    from code0.notify import outbox

    b, auth = _running(make_change)
    with session_scope() as s:
        s.get(Build, b.id).notify = True
    r = await client.post(f"/internal/builds/{b.id}/repo-plan", headers=auth, json=_payload(b.id, rt))
    assert r.status_code == 200
    outbox.enqueue_build(b.id)                                # needs_you is a trigger, the status event not
    with session_scope() as s:
        from sqlalchemy import select

        from code0.db.models import NotificationRow

        rows = list(s.execute(select(NotificationRow).where(NotificationRow.build_id == b.id)).scalars())
        assert [x.kind for x in rows] == ["needs_you"]
        n = outbox.compose(s, rows[0], s.get(Build, b.id))
    assert n.title == "code0 needs your approval: acme-org/greeter: heading"
    assert n.text.startswith(f"{rt.VALID_PLAN['summary']} (plan version 1, 2 files).\nFiles: ")
    for f in rt.VALID_PLAN["files"]:
        assert f"{f['path']} ({f['change']})" in n.text
    assert n.text.endswith(f"(plan {b.id}). code0 never approves a plan by itself.")
    assert n.action == {"tool": "approve_repo_change", "label": "Approve plan",
                        "args": {"change_id": b.id, "plan_version": 1}}
    assert n.deadline_at is None and n.url.endswith(f"/b/{b.id}")


def test_plan_message_text_is_clipped_and_plain():
    from code0.notify import messages

    title, text = messages.plan_ready("t" * 400, "line one\n\x00line two " + "w" * 400, version=2, files=3,
                                      build_id="b_aaaaaaaaaa")
    assert title.startswith("code0 needs your approval: ") and len(title) <= messages.TITLE_MAX
    assert "\n" not in text.split(" (plan version")[0] and len(text.split(" (plan version")[0]) <= 300
    assert text.endswith("code0 never approves a plan by itself.")


def _age(build_id, days):
    with session_scope() as s:
        s.execute(text("UPDATE builds SET updated_at = :t WHERE id = :b"),
                  {"t": utcnow() - timedelta(days=days), "b": build_id})


async def test_an_unapproved_plan_is_cancelled_by_the_idle_sweep_never_approved(make_change, rt):
    fresh = make_change("awaiting_approval")
    waiting = make_change("awaiting_approval")
    stale = make_change("awaiting_approval")
    _age(waiting.id, 6.5)
    _age(stale.id, 7.5)
    done = intake_service.cancel_idle()
    assert done == [stale.id]
    for b, status in ((fresh, "awaiting_approval"), (waiting, "awaiting_approval"), (stale, "cancelled")):
        row_b, rc = rt.load(b.id)
        assert row_b.status == status and rc.approved_by is None and rc.next_session == "plan", b.id
    row_b, _ = rt.load(stale.id)
    assert row_b.finished_at is not None
    kinds = rt.kinds(stale.id)
    assert ("cancelled", "Cancelled — nobody approved the plan for 7 days") in kinds
    assert not any(k == "approved" for k, _ in kinds)
    with session_scope() as s:
        titles = [e.title for e in events.since(s, stale.id, 0) if e.kind == "status"]
    assert titles[-1] == "Cancelled — nobody approved the plan for 7 days"


async def test_the_hourly_tick_runs_the_plan_idle_sweep(make_change, rt):
    stale = make_change("awaiting_approval")
    quiet = make_change("awaiting_approval")
    _age(stale.id, 8)
    result = tick.run_tick(budget_s=10, wait_intake=False, hourly=True)
    assert result.cancelled_idle == 1
    assert rt.load(stale.id)[0].status == "cancelled" and rt.load(quiet.id)[0].status == "awaiting_approval"


async def test_an_awaiting_plan_with_a_pending_ui_is_never_approved_by_any_tick(make_change, rt):
    b = make_change("awaiting_approval")
    _age(b.id, 3)
    for _ in range(3):
        tick.run_tick(budget_s=10, wait_intake=False, hourly=True)
    row_b, rc = rt.load(b.id)
    assert row_b.status == "awaiting_approval" and rc.approved_by is None and rc.next_session == "plan"


# ---- the worker's /finished nudge after the plan --------------------------------------------------------------


async def test_finished_accepts_the_retired_token_of_a_parked_plan_for_an_hour(client, make_change, rt):
    b, auth = _running(make_change)
    r = await client.post(f"/internal/builds/{b.id}/repo-plan", headers=auth, json=_payload(b.id, rt))
    assert r.status_code == 200
    ok = await client.post(f"/internal/builds/{b.id}/finished", headers=auth)
    assert ok.status_code == 200 and set(ok.json()) == {"started"}
    _age(b.id, 0.1)                                               # 2.4 h after the park: the window is over
    late = await client.post(f"/internal/builds/{b.id}/finished", headers=auth)
    assert late.status_code == 401
    wrong = await client.post(f"/internal/builds/{b.id}/finished", headers={"Authorization": "Bearer nope"})
    assert wrong.status_code == 401


def test_the_worker_nudges_after_parking_a_plan_but_not_while_running():
    import httpx

    from code0.worker import token

    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, json={"started": 0})

    transport = httpx.MockTransport(handler)
    assert token.notify_finished("b_x", "tok", "awaiting_approval", transport=transport) is True
    assert token.notify_finished("b_x", "tok", "publishing", transport=transport) is True
    assert token.notify_finished("b_x", "tok", "running", transport=transport) is False
    assert calls == ["/internal/builds/b_x/finished"] * 2
