"""5H (L2) — ``POST /api/builds/{id}/retry`` only on the lineage's latest revision: a failed revision
that has a newer revision → 409 ``not_latest`` ("Retry the latest revision: <id>"), checked after
"Only a failed build" and before the retry budget. Real app over ASGI, real Postgres."""

from __future__ import annotations

from datetime import timedelta

from code0.db.engine import session_scope
from code0.db.models import Build, utcnow

HINT = {"hint": "The unlock word is mango."}


def _failed(make_build, **fields):
    now = utcnow()
    defaults = dict(status="failed", title="Unlock page", brief="b", failure_kind="agent_blocked",
                    failure_reason="The build agent got stuck: unlock word missing.",
                    started_at=now - timedelta(hours=1), queued_at=now - timedelta(hours=1),
                    finished_at=now - timedelta(minutes=1), stage="phase")
    defaults.update(fields)
    return make_build(**defaults)


def _row(build_id):
    with session_scope() as s:
        b = s.get(Build, build_id)
        s.expunge(b)
        return b


async def _retry(client, who, build_id):
    return await client.post(f"/api/builds/{build_id}/retry", json=HINT,
                             headers=who.cookie_header | who.headers)


async def test_retry_on_a_failed_non_latest_revision_is_409_not_latest(client, sign_in, make_build):
    e = sign_in("editor")
    r1 = _failed(make_build)
    r2 = _failed(make_build, parent_build_id=r1.id, root_build_id=r1.id, revision=2,
                 change_request="add a footer")
    r = await _retry(client, e, r1.id)
    assert r.status_code == 409, r.text
    err = r.json()["error"]
    assert err["code"] == "conflict"
    assert err["message"] == f"Retry the latest revision: {r2.id}"
    assert err["detail"] == {"reason": "not_latest", "latest_revision_id": r2.id}
    row = _row(r1.id)
    assert (row.status, row.retry_count, row.retry_pending) == ("failed", 0, False)
    # the latest revision itself retries fine
    r = await _retry(client, e, r2.id)
    assert r.status_code == 202, r.text
    assert _row(r2.id).status == "queued"


async def test_not_latest_comes_before_the_retry_budget(client, sign_in, make_build):
    e = sign_in("editor")
    r1 = _failed(make_build, retry_count=3)
    r2 = make_build(status="succeeded", title="Unlock page", parent_build_id=r1.id,
                    root_build_id=r1.id, revision=2, finished_at=utcnow())
    r = await _retry(client, e, r1.id)
    assert r.status_code == 409
    assert r.json()["error"]["detail"] == {"reason": "not_latest", "latest_revision_id": r2.id}


async def test_a_non_failed_old_revision_still_gets_only_a_failed_build(client, sign_in, make_build):
    e = sign_in("editor")
    r1 = make_build(status="succeeded", title="Unlock page", finished_at=utcnow())
    _failed(make_build, parent_build_id=r1.id, root_build_id=r1.id, revision=2)
    r = await _retry(client, e, r1.id)
    assert r.status_code == 409
    assert r.json()["error"]["message"] == "Only a failed build can be retried."


async def test_a_single_failed_build_is_its_own_latest(client, sign_in, make_build):
    e = sign_in("editor")
    b = _failed(make_build)
    r = await _retry(client, e, b.id)
    assert r.status_code == 202, r.text


async def test_retry_forgets_a_no_code_answer(client, sign_in, make_build):
    """A terminal "no code" (``bundle_kind='none'``) is reset on retry: the retry may produce code."""
    e = sign_in("editor")
    b = _failed(make_build, bundle_kind="none")
    r = await _retry(client, e, b.id)
    assert r.status_code == 202, r.text
    assert _row(b.id).bundle_kind is None
