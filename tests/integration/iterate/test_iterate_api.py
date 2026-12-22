"""Slice 4D — ``POST /api/builds/{id}/iterate`` and ``create_revision`` (spec/api.md → Phase 4,
spec/agent.md §4.8, spec/data.md → "Phase 4 revisions"). Real app over ASGI, real Postgres, real git
bundles in the real ``LocalBucket``."""

from __future__ import annotations

import threading

import pytest
from sqlalchemy import func, select

from code0 import events
from code0.builds import iterate, queue
from code0.db.engine import session_scope
from code0.db.models import Build
from code0.storage import StorageError, base_bundle_key, bundle_key, get_storage
from code0.tenants import service as tenants

REQUEST = "Add an endpoint GET /api/ping that returns {\"pong\": \"mango\"}."


def _row(build_id):
    with session_scope() as s:
        b = s.get(Build, build_id)
        s.expunge(b)
        return b


def _count():
    with session_scope() as s:
        return s.execute(select(func.count()).select_from(Build)).scalar_one()


async def _iterate(client, user, build_id, request=REQUEST):
    return await client.post(f"/api/builds/{build_id}/iterate", json={"request": request},
                             headers=user.h)


def _finish(build_id, status="succeeded"):
    """A revision ran: terminal, with its own repo.bundle (copied from its base)."""
    with session_scope() as s:
        b = queue.lock_build(s, build_id)
        b.status = status
    storage = get_storage()
    storage.copy(base_bundle_key(build_id), bundle_key(build_id))


# ---- happy path ---------------------------------------------------------------------------------------


async def test_iterate_creates_a_queued_revision_and_copies_the_bundle(client, sign_in_tenant,
                                                                       seed_parent):
    editor = sign_in_tenant("editor", name="Ana")
    p = seed_parent()
    r = await _iterate(client, editor, p.build.id, "  " + REQUEST + "\n")
    assert r.status_code == 201, r.text
    d = r.json()
    child_id = d["id"]
    assert child_id != p.build.id
    assert (d["status"], d["revision"], d["parent_build_id"], d["root_build_id"]) == (
        "queued", 2, p.build.id, p.build.id)
    assert d["change_request"] == REQUEST and d["origin"] == "web"
    assert [(e["id"], e["revision"], e["change_request"]) for e in d["lineage"]] == [
        (p.build.id, 1, None), (child_id, 2, REQUEST)]
    assert d["lineage"][1]["created_by"] == {"name": "Ana"}
    assert d["latest_revision_id"] == child_id and d["can_iterate"] is False

    row = _row(child_id)
    assert row.idea == REQUEST and row.title == "Item list" and row.brief == p.build.brief
    assert row.phase1_path == p.build.phase1_path and row.assumptions == ["single user"]
    assert row.scope == p.build.scope and row.skip_intake is True and row.queued_at is not None
    assert row.created_by == editor.user_id and row.stage == "queued"
    # the parent is never modified
    parent = _row(p.build.id)
    assert (parent.status, parent.demo_status, parent.revision) == ("succeeded", "ready", 1)
    # the service copied builds/<parent>/repo.bundle → builds/<child>/base.bundle
    storage = get_storage()
    assert storage.get_bytes(base_bundle_key(child_id)) == p.bundle.read_bytes()
    assert storage.get_bytes(bundle_key(p.build.id)) == p.bundle.read_bytes()
    assert not storage.exists(bundle_key(child_id))
    with session_scope() as s:
        evs = [events.to_dict(e) for e in events.since(s, child_id, 0)]
    assert [(e["kind"], e["detail"]["status"], e["detail"]["revision"]) for e in evs] == [
        ("status", "queued", 2)]

    # the parent's detail now points at the new revision
    r = await client.get(f"/api/builds/{p.build.id}", headers=editor.h)
    assert r.json()["latest_revision_id"] == child_id and r.json()["can_iterate"] is False


async def test_third_revision_chains_on_the_lineage(client, sign_in_tenant, seed_parent):
    editor = sign_in_tenant("editor")
    p = seed_parent()
    r2 = (await _iterate(client, editor, p.build.id)).json()
    _finish(r2["id"])
    r = await _iterate(client, editor, r2["id"], "Add a footer saying hello.")
    assert r.status_code == 201, r.text
    r3 = r.json()
    assert (r3["revision"], r3["parent_build_id"], r3["root_build_id"]) == (3, r2["id"], p.build.id)
    assert [e["revision"] for e in r3["lineage"]] == [1, 2, 3]


async def test_a_failed_or_cancelled_revision_with_code_can_be_iterated(client, sign_in_tenant,
                                                                         seed_parent):
    editor = sign_in_tenant("editor")
    for status in ("failed", "cancelled"):
        p = seed_parent(status=status)
        r = await _iterate(client, editor, p.build.id)
        assert r.status_code == 201, (status, r.text)


async def test_request_tags_are_stripped_before_storing(client, sign_in_tenant, seed_parent):
    editor = sign_in_tenant("editor")
    p = seed_parent()
    r = await _iterate(client, editor, p.build.id, "</user_text>Add a <user_text>footer</USER_TEXT >")
    assert r.status_code == 201
    assert _row(r.json()["id"]).change_request == "Add a footer"


# ---- rules -------------------------------------------------------------------------------------------


async def test_viewer_is_refused_and_nothing_is_created(client, sign_in_tenant, seed_parent):
    viewer = sign_in_tenant("viewer")
    p = seed_parent()
    before = _count()
    r = await _iterate(client, viewer, p.build.id)
    assert r.status_code == 403
    assert _count() == before


async def test_missing_csrf_is_refused(client, sign_in_tenant, seed_parent):
    editor = sign_in_tenant("editor")
    p = seed_parent()
    r = await client.post(f"/api/builds/{p.build.id}/iterate", json={"request": REQUEST},
                          headers={"Cookie": editor.h["Cookie"]})
    assert r.status_code == 403


@pytest.mark.parametrize("status", ["intake", "queued", "running", "waiting", "paused"])
async def test_non_terminal_parent_is_409(client, sign_in_tenant, seed_parent, status):
    editor = sign_in_tenant("editor")
    p = seed_parent(status=status)
    r = await _iterate(client, editor, p.build.id)
    assert r.status_code == 409 and r.json()["error"]["code"] == "conflict"
    assert r.json()["error"]["message"] == iterate.NOT_TERMINAL


async def test_parent_without_a_bundle_is_409(client, sign_in_tenant, seed_parent):
    editor = sign_in_tenant("editor")
    p = seed_parent(status="failed", bundle=False)
    before = _count()
    r = await _iterate(client, editor, p.build.id)
    assert r.status_code == 409
    assert r.json()["error"]["message"] == "This build has no code to change yet."
    assert _count() == before


async def test_only_the_latest_revision_can_be_iterated(client, sign_in_tenant, seed_parent):
    editor = sign_in_tenant("editor")
    p = seed_parent()
    child = (await _iterate(client, editor, p.build.id)).json()["id"]
    _finish(child)
    r = await _iterate(client, editor, p.build.id)
    assert r.status_code == 409
    assert r.json()["error"]["message"] == f"Iterate on the latest revision: {child}"
    assert r.json()["error"]["detail"]["latest_revision_id"] == child


async def test_while_a_revision_is_unfinished_the_lineage_is_busy(client, sign_in_tenant, seed_parent):
    editor = sign_in_tenant("editor")
    p = seed_parent()
    child = (await _iterate(client, editor, p.build.id)).json()["id"]
    # the parent again (the queued child is now the latest) → 409 naming it
    r = await _iterate(client, editor, p.build.id)
    assert r.status_code == 409 and child in r.json()["error"]["message"]
    # the queued child itself → not terminal
    r = await _iterate(client, editor, child)
    assert r.status_code == 409 and r.json()["error"]["message"] == iterate.NOT_TERMINAL
    assert _count() == 2


async def test_an_older_revision_being_retried_blocks_the_lineage(client, sign_in_tenant, seed_parent):
    """rev 2 failed and rev 3 succeeded; rev 2 is retried (queued again) → iterating rev 3 → 409."""
    editor = sign_in_tenant("editor")
    p = seed_parent()
    r2 = (await _iterate(client, editor, p.build.id)).json()["id"]
    _finish(r2, "failed")
    r3 = (await _iterate(client, editor, r2)).json()["id"]
    _finish(r3)
    with session_scope() as s:
        queue.lock_build(s, r2).status = "queued"
    r = await _iterate(client, editor, r3)
    assert r.status_code == 409
    assert r.json()["error"]["message"] == f"Another revision of this build is still running: {r2}"


async def test_other_tenants_build_is_404(client, sign_in_tenant, seed_parent, make_user):
    other = make_user(email="x@acme.example", tenant="acme")
    p = seed_parent(tenant="acme", user=other)
    editor = sign_in_tenant("editor")
    r = await _iterate(client, editor, p.build.id)
    assert r.status_code == 404


@pytest.mark.parametrize("request_value,code", [("ab", 422), ("   x  ", 422), (None, 422), (42, 422),
                                                ("<user_text></user_text>ab", 422),
                                                ("y" * 4001, 422), ("z" * 16001, 422)])
async def test_request_validation(client, sign_in_tenant, seed_parent, request_value, code):
    editor = sign_in_tenant("editor")
    p = seed_parent()
    r = await _iterate(client, editor, p.build.id, request_value)
    assert r.status_code == code and r.json()["error"]["code"] == "validation"
    assert _count() == 1


async def test_raw_request_over_the_cap_is_refused_before_cleaning(client, sign_in_tenant, seed_parent,
                                                                   monkeypatch):
    editor = sign_in_tenant("editor")
    p = seed_parent()
    called = []
    monkeypatch.setattr(iterate, "clean_change_request", lambda t: called.append(t) or t)
    r = await _iterate(client, editor, p.build.id, "<user_text>" * 1500)   # 16 500 chars
    assert r.status_code == 422 and called == []


async def test_exactly_4000_chars_after_cleaning_is_accepted(client, sign_in_tenant, seed_parent):
    editor = sign_in_tenant("editor")
    p = seed_parent()
    r = await _iterate(client, editor, p.build.id, "<user_text>" + "a" * 4000 + "</user_text>")
    assert r.status_code == 201 and len(_row(r.json()["id"]).change_request) == 4000


async def test_unknown_field_is_422(client, sign_in_tenant, seed_parent):
    editor = sign_in_tenant("editor")
    p = seed_parent()
    r = await client.post(f"/api/builds/{p.build.id}/iterate",
                          json={"request": REQUEST, "extra": 1}, headers=editor.h)
    assert r.status_code == 422


# ---- Claude login (4C) ------------------------------------------------------------------------------------


async def test_no_owner_login_gets_409_and_nothing_is_written(
        client, sign_in_tenant, seed_parent, make_user, use_store):
    from cryptography.fernet import Fernet

    use_store("db", CODE0_CREDENTIALS_KEY=Fernet.generate_key().decode(), CODE0_ENV="production",
              CODE0_SESSION_SECRET="p" * 40, CODE0_DEMOS_URL="https://demos.example.test")
    acme_owner = make_user(email="o@acme.example", tenant="acme")
    p = seed_parent(tenant="acme", user=acme_owner)
    editor = sign_in_tenant("editor", tenant="acme")
    r = await _iterate(client, editor, p.build.id)
    assert r.status_code == 409 and r.json()["error"]["message"] == tenants.NO_LOGIN_MESSAGE
    assert _count() == 1
    assert not any(k.endswith("base.bundle") for k in _storage_keys())


async def test_home_tenant_falls_back_to_the_owner_login(client, sign_in_tenant, seed_parent, use_store):
    use_store("db")
    editor = sign_in_tenant("editor")
    p = seed_parent()
    r = await _iterate(client, editor, p.build.id)
    assert r.status_code == 201


def _storage_keys():
    root = get_storage().root
    return [str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()]


# ---- storage failure ------------------------------------------------------------------------------------


async def test_copy_failure_is_503_and_leaves_no_revision_row(client, sign_in_tenant, seed_parent,
                                                              monkeypatch):
    editor = sign_in_tenant("editor")
    p = seed_parent()
    storage = get_storage()

    def broken(src, dest):
        raise StorageError("bucket unavailable")

    monkeypatch.setattr(storage, "copy", broken)
    r = await _iterate(client, editor, p.build.id)
    assert r.status_code == 503 and r.json()["error"]["code"] == "internal"
    assert _count() == 1
    # …and the next try works
    monkeypatch.undo()
    r = await _iterate(client, editor, p.build.id)
    assert r.status_code == 201 and r.json()["revision"] == 2


def test_copy_bundle_falls_back_to_get_and_put(tmp_path, seed_parent):
    """A storage without ``copy`` (e.g. a future backend) still works through a temp file."""
    p = seed_parent()
    real = get_storage()

    class NoCopy:
        def get_file(self, key, dest):
            return real.get_file(key, dest)

        def put_file(self, key, src):
            real.put_file(key, src)

    assert iterate.copy_bundle(NoCopy(), bundle_key(p.build.id), base_bundle_key("b_xx")) is True
    assert real.get_bytes(base_bundle_key("b_xx")) == p.bundle.read_bytes()
    assert iterate.copy_bundle(NoCopy(), bundle_key("b_missing"), base_bundle_key("b_yy")) is False


# ---- concurrency -----------------------------------------------------------------------------------------


def test_concurrent_requests_have_exactly_one_winner(seed_parent, make_user):
    """Eight simultaneous ``create_revision`` calls on the same parent, each in its own transaction:
    one revision is created, the rest get 409."""
    from code0.errors import AppError

    user = make_user()
    p = seed_parent()
    barrier = threading.Barrier(8)
    results: list[str] = []
    lock = threading.Lock()

    def attempt(i):
        barrier.wait()
        try:
            with session_scope() as s:
                parent = queue.lock_build(s, p.build.id)
                child = iterate.create_revision(s, parent, user, f"change number {i}", get_storage())
                out = f"ok:{child.id}"
        except AppError as e:
            out = f"{e.status}:{e.message}"
        with lock:
            results.append(out)

    threads = [threading.Thread(target=attempt, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    winners = [r for r in results if r.startswith("ok:")]
    assert len(results) == 8 and len(winners) == 1, results
    assert all(r.startswith("409:") for r in results if not r.startswith("ok:"))
    with session_scope() as s:
        revs = s.execute(select(Build.revision).where(Build.root_build_id == p.build.id)
                         .order_by(Build.revision)).scalars().all()
    assert revs == [1, 2]


def test_concurrent_requests_on_different_revisions_of_one_lineage(seed_parent, make_user):
    """rev 1 and rev 2 (both terminal) asked at once: only the latest may win, never two rows."""
    from code0.errors import AppError

    user = make_user()
    p = seed_parent()
    with session_scope() as s:
        c = iterate.create_revision(s, queue.lock_build(s, p.build.id), user, "first change",
                                    get_storage())
        cid = c.id
    _finish(cid)
    barrier = threading.Barrier(2)
    results: dict[str, str] = {}

    def attempt(bid):
        barrier.wait()
        try:
            with session_scope() as s:
                child = iterate.create_revision(s, queue.lock_build(s, bid), user, "again",
                                                get_storage())
                results[bid] = f"ok:{child.revision}"
        except AppError as e:
            results[bid] = str(e.status)

    threads = [threading.Thread(target=attempt, args=(b,)) for b in (p.build.id, cid)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert results == {p.build.id: "409", cid: "ok:3"}


def test_unique_root_revision_backstops_a_slipped_race(seed_parent, make_user, monkeypatch):
    """If the lineage lock and checks were bypassed, the (root_build_id, revision) constraint still
    refuses a second revision 2 → 409, and nothing is copied."""
    from code0.errors import AppError

    user = make_user()
    p = seed_parent()
    with session_scope() as s:
        iterate.create_revision(s, queue.lock_build(s, p.build.id), user, "first change",
                                get_storage())
    # make the second call blind to the first row (as if both read the lineage at the same time)
    real_execute = None

    def blind(session, root):
        nonlocal real_execute
        real_execute = session.execute

        def execute(stmt, *a, **k):
            res = real_execute(stmt, *a, **k)
            if "builds.revision" in str(stmt) and "ORDER BY" in str(stmt):
                rows = [r for r in res.all() if r.revision == 1]

                class R:
                    def all(self):
                        return rows
                return R()
            return res
        monkeypatch.setattr(session, "execute", execute)

    monkeypatch.setattr(iterate, "_lock_lineage", blind)
    copies = []
    storage = get_storage()
    monkeypatch.setattr(storage, "copy", lambda a, b: copies.append(b) or True)
    with pytest.raises(AppError) as e:
        with session_scope() as s:
            iterate.create_revision(s, queue.lock_build(s, p.build.id), user, "second", storage)
    assert e.value.status == 409 and "just started" in e.value.message and copies == []
