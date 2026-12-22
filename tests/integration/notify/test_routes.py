"""3B API: ``/api/me`` prefs + ``notify_available``, ``PUT /api/me/prefs``, ``POST /api/builds/{id}/notify``,
and ``POST /internal/builds/{id}/finished`` sending the terminal notification before it answers."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from code0 import events
from code0.builds import queue
from code0.db.engine import session_scope
from code0.db.models import Build, BuildStatus, DemoStatus, EventKind, NotificationRow, User, utcnow

TOKEN = "tok-" + "z" * 40


def load(build_id) -> Build:
    with session_scope() as s:
        return s.get(Build, build_id)


def user_row(user_id) -> User:
    with session_scope() as s:
        return s.get(User, user_id)


# ---- /api/me + prefs -----------------------------------------------------------------------------


async def test_me_has_prefs_and_notify_available(client, sign_in, use_notifier):
    e = sign_in("editor")
    body = (await client.get("/api/me", headers=e.cookie_header)).json()
    assert body["prefs"] == {"notify_default": False} and body["notify_available"] is False
    use_notifier("log")
    body = (await client.get("/api/me", headers=e.cookie_header)).json()
    assert body["notify_available"] is True


async def test_put_prefs_round_trip(client, sign_in):
    v = sign_in("viewer")
    r = await client.put("/api/me/prefs", json={"notify_default": True}, headers=v.cookie_header | v.headers)
    assert r.status_code == 200 and r.json() == {"prefs": {"notify_default": True}}
    assert user_row(v.user_id).notify_default is True
    me = (await client.get("/api/me", headers=v.cookie_header)).json()
    assert me["prefs"] == {"notify_default": True}
    r = await client.put("/api/me/prefs", json={"notify_default": False}, headers=v.cookie_header | v.headers)
    assert r.json() == {"prefs": {"notify_default": False}}


@pytest.mark.parametrize("body", [{}, {"notify_default": "yes"}, {"notify_default": 1},
                                  {"notify_default": None}, {"notify_default": True, "x": 1}])
async def test_put_prefs_validation(client, sign_in, body):
    v = sign_in("viewer")
    r = await client.put("/api/me/prefs", json=body, headers=v.cookie_header | v.headers)
    assert r.status_code == 422 and r.json()["error"]["code"] == "validation"
    assert user_row(v.user_id).notify_default is False


async def test_put_prefs_needs_session_and_csrf(client, sign_in):
    assert (await client.put("/api/me/prefs", json={"notify_default": True})).status_code == 401
    v = sign_in("viewer")
    r = await client.put("/api/me/prefs", json={"notify_default": True}, headers=v.cookie_header)
    assert r.status_code == 403 and r.json()["error"]["code"] == "csrf"


# ---- per-build toggle ----------------------------------------------------------------------------


@pytest.fixture
def own_build(make_build, sign_in):
    def _make(role="editor", status="running", **fields):
        me = sign_in(role)
        with session_scope() as s:
            user = s.get(User, me.user_id)
            s.expunge(user)
        b = make_build(status=status, user=user, **fields)
        with session_scope() as s:   # a few events so last_seq > 0
            for i in range(3):
                events.append(s, b.id, EventKind.note, f"note {i}")
        return me, b

    return _make


async def test_creator_toggles_on_sets_cursor_then_off(client, own_build):
    me, b = own_build()
    r = await client.post(f"/api/builds/{b.id}/notify", json={"enabled": True}, headers=me.cookie_header | me.headers)
    assert r.status_code == 200 and r.json() == {"notify": True}
    row = load(b.id)
    assert row.notify and row.notify_cursor == row.last_seq == 3
    # toggling on again keeps the cursor (does not skip events not yet swept)
    with session_scope() as s:
        events.append(s, b.id, EventKind.note, "later")
    await client.post(f"/api/builds/{b.id}/notify", json={"enabled": True}, headers=me.cookie_header | me.headers)
    assert load(b.id).notify_cursor == 3
    r = await client.post(f"/api/builds/{b.id}/notify", json={"enabled": False}, headers=me.cookie_header | me.headers)
    assert r.json() == {"notify": False} and load(b.id).notify is False
    detail = (await client.get(f"/api/builds/{b.id}", headers=me.cookie_header)).json()
    assert detail["notify"] is False


@pytest.mark.parametrize("status", ["intake", "queued", "succeeded", "failed", "cancelled"])
async def test_toggle_allowed_in_any_status(client, own_build, status):
    me, b = own_build(status=status)
    r = await client.post(f"/api/builds/{b.id}/notify", json={"enabled": True}, headers=me.cookie_header | me.headers)
    assert r.status_code == 200 and load(b.id).notify is True


async def test_other_editor_forbidden_admin_allowed(client, own_build, sign_in):
    _, b = own_build()
    other = sign_in("editor")
    r = await client.post(f"/api/builds/{b.id}/notify", json={"enabled": True},
                          headers=other.cookie_header | other.headers)
    assert r.status_code == 403 and r.json()["error"]["code"] == "forbidden"
    assert load(b.id).notify is False
    admin = sign_in("admin")
    r = await client.post(f"/api/builds/{b.id}/notify", json={"enabled": True},
                          headers=admin.cookie_header | admin.headers)
    assert r.status_code == 200 and load(b.id).notify is True


async def test_viewer_creator_cannot_toggle(client, own_build):
    me, b = own_build(role="viewer")
    r = await client.post(f"/api/builds/{b.id}/notify", json={"enabled": True}, headers=me.cookie_header | me.headers)
    assert r.status_code == 403


async def test_toggle_unknown_or_other_tenant_is_404(client, sign_in, make_build, make_user):
    me = sign_in("admin")
    r = await client.post("/api/builds/b_nosuchbuild/notify", json={"enabled": True},
                          headers=me.cookie_header | me.headers)
    assert r.status_code == 404
    stranger = make_user(email="x@other.in", tenant="other")
    b = make_build(user=stranger, tenant="other")
    r = await client.post(f"/api/builds/{b.id}/notify", json={"enabled": True},
                          headers=me.cookie_header | me.headers)
    assert r.status_code == 404 and load(b.id).notify is False


@pytest.mark.parametrize("body", [{}, {"enabled": "true"}, {"enabled": 1}, {"enabled": None}])
async def test_toggle_validation(client, own_build, body):
    me, b = own_build()
    r = await client.post(f"/api/builds/{b.id}/notify", json=body, headers=me.cookie_header | me.headers)
    assert r.status_code == 422 and load(b.id).notify is False


# ---- /finished sweeps before answering -----------------------------------------------------------


async def test_finished_sends_succeeded_before_answering(client, zer0_notify, make_build, make_user):
    user = make_user(email="fin@smalltech.in")
    b = make_build(status="running", user=user, notify=True, title="Grocery list",
                   started_at=utcnow() - timedelta(minutes=5), bridge_token_hash=queue.hash_token(TOKEN))
    with session_scope() as s:       # the worker records success (token retired)
        build = queue.lock_build(s, b.id)
        build.demo_status = DemoStatus.ready.value
        build.finished_at = utcnow()
        queue.retire_token(build)
        events.append(s, b.id, EventKind.demo_ready, "Demo ready", {"url": f"/apps/{b.id}/"})
        queue.set_status(s, build, BuildStatus.succeeded)
        events.append(s, b.id, EventKind.done, "Done", {})
    assert zer0_notify.requests == []
    r = await client.post(f"/internal/builds/{b.id}/finished", headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 200 and r.json() == {"started": 0}
    [body] = zer0_notify.bodies()          # already delivered when the response came back
    assert body["kind"] == "succeeded" and body["recipient_sub"] == user.sub
    with session_scope() as s:
        [row] = s.execute(select(NotificationRow)).scalars().all()
        assert row.status == "sent"
    # a repeat nudge sends nothing new
    r = await client.post(f"/internal/builds/{b.id}/finished", headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 200 and len(zer0_notify.requests) == 1


async def test_finished_answers_even_if_the_sweep_breaks(client, make_build, monkeypatch):
    from code0.notify import outbox

    b = make_build(status="succeeded", finished_at=utcnow(),
                   bridge_token_hash=queue.RETIRED_PREFIX + queue.hash_token(TOKEN))

    def boom(**_):
        raise RuntimeError("db down")

    monkeypatch.setattr(outbox, "sweep", boom)
    r = await client.post(f"/internal/builds/{b.id}/finished", headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 200 and r.json() == {"started": 0}


async def test_finished_with_bad_token_sends_nothing(client, zer0_notify, make_build):
    b = make_build(status="running", notify=True, bridge_token_hash=queue.hash_token(TOKEN))
    with session_scope() as s:
        queue.finish(s, queue.lock_build(s, b.id), BuildStatus.failed, failure_kind="crashed", reason="x")
    r = await client.post(f"/internal/builds/{b.id}/finished", headers={"Authorization": "Bearer wrong"})
    assert r.status_code == 401 and zer0_notify.requests == []


# ---- F3: /finished stays well inside the worker's 10 s timeout ------------------------------------


async def test_finished_with_a_slow_zer0_answers_within_budget_and_sends_the_caller_first(
        client, zer0_notify, make_build, make_user):
    import time

    from code0.builds import internal_routes
    from code0.notify import outbox
    from code0.worker import token as worker_token

    assert internal_routes.NOTIFY_SWEEP_BUDGET_S <= worker_token.NOTIFY_TIMEOUT_S / 2
    # four older due rows of other builds, each answered after 2 s
    for i in range(4):
        u = make_user(email=f"other{i}@smalltech.in")
        other = make_build(status="running", user=u, notify=True, title=f"Other {i}",
                           bridge_token_hash=queue.hash_token(f"tok-other-{i}" + "o" * 30))
        with session_scope() as s:
            queue.finish(s, queue.lock_build(s, other.id), BuildStatus.failed, failure_kind="crashed",
                         reason="x")
    outbox.enqueue_new()
    with session_scope() as s:
        from sqlalchemy import update

        s.execute(update(NotificationRow).values(next_attempt_at=utcnow() - timedelta(minutes=5)))
    user = make_user(email="caller@smalltech.in")
    b = make_build(status="running", user=user, notify=True, title="Grocery list",
                   started_at=utcnow() - timedelta(minutes=5), bridge_token_hash=queue.hash_token(TOKEN))
    with session_scope() as s:
        queue.finish(s, queue.lock_build(s, b.id), BuildStatus.failed, failure_kind="crashed", reason="x")
    zer0_notify.delay_s = 2.0
    t0 = time.monotonic()
    r = await client.post(f"/internal/builds/{b.id}/finished", headers={"Authorization": f"Bearer {TOKEN}"})
    elapsed = time.monotonic() - t0
    assert r.status_code == 200
    assert elapsed < 7.5, elapsed                     # 5 s budget + bookkeeping, far below 10 s
    bodies = zer0_notify.bodies()
    assert bodies[0]["recipient_sub"] == user.sub     # the caller's notification went first
    assert 1 <= len(bodies) <= 3                      # then only what fit into the budget
    with session_scope() as s:
        mine = s.execute(select(NotificationRow).where(NotificationRow.build_id == b.id)).scalar_one()
        assert mine.status == "sent"


async def test_finished_with_a_hanging_zer0_still_answers_in_time(client, zer0_notify, make_build,
                                                                   make_user):
    import time

    user = make_user(email="hang@smalltech.in")
    b = make_build(status="running", user=user, notify=True, title="Grocery list",
                   bridge_token_hash=queue.hash_token(TOKEN))
    with session_scope() as s:
        queue.finish(s, queue.lock_build(s, b.id), BuildStatus.failed, failure_kind="crashed", reason="x")
    zer0_notify.delay_s = 30.0
    t0 = time.monotonic()
    r = await client.post(f"/internal/builds/{b.id}/finished", headers={"Authorization": f"Bearer {TOKEN}"})
    elapsed = time.monotonic() - t0
    assert r.status_code == 200 and elapsed < 7.5, elapsed
    with session_scope() as s:
        row = s.execute(select(NotificationRow).where(NotificationRow.build_id == b.id)).scalar_one()
        assert (row.status, row.attempts, row.last_error) == ("pending", 1, "timeout")   # retried later
