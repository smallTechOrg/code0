"""Retry vs the lineage (Phase 4 spec gap found in the 4D audit, fixed in 4E): ``POST
/api/builds/{id}/retry`` is refused with 409 while another revision of the same lineage
(``root_build_id``) is not terminal — the same rule and message as iterate's. Real app over ASGI, real
Postgres."""

from __future__ import annotations

from datetime import timedelta

import pytest

from code0.db.engine import session_scope
from code0.db.models import Build, utcnow


def _failed(make_build, **fields):
    now = utcnow()
    defaults = dict(status="failed", title="Unlock page", brief="b", failure_kind="agent_blocked",
                    failure_reason="The build agent got stuck: unlock word missing.",
                    started_at=now - timedelta(hours=1), queued_at=now - timedelta(hours=1),
                    finished_at=now - timedelta(minutes=1), stage="phase")
    defaults.update(fields)
    return make_build(**defaults)


def _status(build_id):
    with session_scope() as s:
        return s.get(Build, build_id).status


async def _retry(client, who, build_id):
    return await client.post(f"/api/builds/{build_id}/retry",
                             json={"hint": "The unlock word is mango."},
                             headers=who.cookie_header | who.headers)


@pytest.mark.parametrize("child_status", ["queued", "running", "waiting", "paused"])
async def test_retry_refused_while_another_revision_is_running(client, sign_in, make_build,
                                                               child_status):
    e = sign_in("editor")
    parent = _failed(make_build)
    child = make_build(status=child_status, title="Unlock page", parent_build_id=parent.id,
                       root_build_id=parent.id, revision=2, change_request="add a footer",
                       queued_at=utcnow())
    r = await _retry(client, e, parent.id)
    assert r.status_code == 409, r.text
    err = r.json()["error"]
    assert err["code"] == "conflict"
    assert err["message"] == f"Another revision of this build is still running: {child.id}"
    assert err["detail"] == {"reason": "lineage_busy", "running_revision_id": child.id}
    assert _status(parent.id) == "failed"            # nothing changed


async def test_retry_allowed_when_the_other_revisions_are_terminal(client, sign_in, make_build):
    e = sign_in("editor")
    parent = make_build(status="succeeded", title="Unlock page", finished_at=utcnow())
    child = _failed(make_build, parent_build_id=parent.id, root_build_id=parent.id, revision=2,
                    change_request="add a footer")
    r = await _retry(client, e, child.id)
    assert r.status_code == 202, r.text
    assert r.json()["status"] == "queued" and _status(child.id) == "queued"


async def test_a_running_build_in_another_lineage_does_not_block(client, sign_in, make_build):
    e = sign_in("editor")
    b = _failed(make_build)
    make_build(status="running", title="Something else", queued_at=utcnow())
    r = await _retry(client, e, b.id)
    assert r.status_code == 202, r.text
