"""4B audit fix (landed with 4C): ``queue.retry`` clears the failed attempt's retired bridge token, as
``_requeue_for_resume`` does — a retried build carries no bridge token until the next claim mints one,
so the old attempt's token can't even reach ``/finished`` of the re-queued build."""

from __future__ import annotations

from datetime import timedelta

from code0.builds import queue
from code0.db.engine import session_scope
from code0.db.models import Build, utcnow

TOKEN = "old-attempt-token-" + "q" * 30


def _row(build_id) -> Build:
    with session_scope() as s:
        b = s.get(Build, build_id)
        s.expunge(b)
        return b


def _failed_with_retired_token(make_build):
    now = utcnow()
    return make_build(status="failed", title="T", brief="b", failure_kind="crashed",
                      failure_reason="boom", started_at=now - timedelta(hours=1),
                      queued_at=now - timedelta(hours=2), finished_at=now - timedelta(seconds=5),
                      bridge_token_hash=queue.RETIRED_PREFIX + queue.hash_token(TOKEN))


def test_retry_clears_the_retired_bridge_token(make_build):
    b = _failed_with_retired_token(make_build)
    assert _row(b.id).bridge_token_hash.startswith(queue.RETIRED_PREFIX)
    with session_scope() as s:
        queue.retry(s, queue.lock_build(s, b.id), "Use the normal stack.", user_id=None,
                    user_name="Ana")
    row = _row(b.id)
    assert row.status == "queued" and row.bridge_token_hash is None


async def test_old_attempt_token_is_refused_after_retry(client, make_build):
    b = _failed_with_retired_token(make_build)
    with session_scope() as s:
        queue.retry(s, queue.lock_build(s, b.id), "Use the normal stack.", user_id=None,
                    user_name="Ana")
    r = await client.post(f"/internal/builds/{b.id}/finished",
                          headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 401 and r.json()["error"]["code"] == "unauthenticated"
