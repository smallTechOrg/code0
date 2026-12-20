"""Slice 3C gate — partial demos against real Postgres, real git bundles and the real fixture MVP.

- the gated-commit query (one indexed SQL statement) agrees with the pure walk on the rule table;
- a build run by the real worker with the fake CLI (``build_partial_fail.jsonl``: gate pass, commit A,
  broken commit B, failure) serves A's page at ``/apps/<id>/`` and BuildDetail ``partial_demo.sha`` = A;
- the partial demo stays served while the build is retried, and is replaced by ``main`` once the build
  succeeds;
- a failed build without a gated commit, or whose gated sha is not in the bundle → 404 "No demo for this
  build";
- ``describe()`` runs no query for non-partial builds and exactly one for a failed build.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
from sqlalchemy import event as sa_event
from sqlalchemy import update

from code0 import events
from code0.builds import queue
from code0.db.engine import get_engine, session_scope
from code0.db.models import Build, utcnow
from code0.demos import partial

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"
STREAMS = FIXTURES / "streams"
FASTAPI_TEXT = "Fixture FastAPI MVP says hello"
RETRIED_TEXT = "Retried grocery MVP says hello"
GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@example.com", "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_CONFIG_NOSYSTEM": "1"}


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True,
                          env={**os.environ, **GIT_ENV}).stdout.strip()


def load(build_id) -> Build:
    with session_scope() as s:
        b = s.get(Build, build_id)
        s.expunge(b)
        return b


def set_fields(build_id, **fields) -> None:
    with session_scope() as s:
        s.execute(update(Build).where(Build.id == build_id).values(**fields))


def add_events(build_id, evs) -> None:
    with session_scope() as s:
        for kind, title, detail in evs:
            events.append(s, build_id, kind, title, detail)


def kill_cli_groups(build_id) -> None:
    import signal

    out = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True).stdout
    for line in out.splitlines():
        if "fake_claude.py" in line and build_id in line:
            try:
                os.killpg(int(line.split()[0]), signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass


# ---- the rule table: SQL == pure walk -------------------------------------------------------------

A, B = "aaaaaaa", "bbbbbbb"
RULES = [
    ([], None),
    ([("gate_pass", "Tests: 5 passed", {}), ("commit", "Committed: phase-1: MVP", {"sha": A})], A),
    ([("commit", "Committed: x", {"sha": A})], None),
    ([("gate_fail", "Tests: 1 failed", {}), ("commit", "Committed: x", {"sha": A})], None),
    ([("gate_pass", "ok", {}), ("gate_fail", "no", {}), ("commit", "Committed: x", {"sha": A})], None),
    ([("gate_pass", "ok", {}), ("commit", "Committed: a", {"sha": A}),
      ("commit", "Committed: b", {"sha": B})], A),
    ([("gate_pass", "ok", {}), ("commit", "Committed: a", {"sha": A}), ("gate_pass", "ok", {}),
      ("commit", "Committed: b", {"sha": B})], B),
    ([("gate_pass", "ok", {}), ("commit", "Committed: a", {"sha": A}), ("gate_fail", "no", {}),
      ("commit", "Committed: b", {"sha": B})], A),
    ([("gate_pass", "ok", {}), ("commit", "Committed: changes saved", {}),
      ("commit", "Committed: a", {"sha": A})], A),
    ([("gate_pass", "ok", {}), ("commit", "Committed: bad", {"sha": "--help"}),
      ("commit", "Committed: a", {"sha": A})], A),
    ([("gate_pass", "ok", {}), ("commit", "Committed: num", {"sha": 1234567}),
      ("commit", "Committed: a", {"sha": A})], A),
    ([("gate_pass", "ok", {}), ("note", "n", {}), ("stage", "s", {"stage": "phase"}),
      ("commit", "Committed: a", {"sha": A}), ("failed", "Failed: x", {})], A),
]


@pytest.mark.parametrize("evs,expected", RULES)
def test_gated_commit_query_matches_the_pure_walk(make_build, evs, expected):
    b = make_build(status="failed")
    other = make_build(status="failed")       # another build's events never leak in
    add_events(other.id, [("gate_pass", "ok", {}), ("commit", "Committed: o", {"sha": "0123abc"})])
    add_events(b.id, evs)
    with session_scope() as s:
        walked = partial.last_gated_commit(events.since(s, b.id, 0))
        queried = partial.gated_commit(s, b.id)
    assert walked == queried
    assert (queried.sha if queried else None) == expected
    if expected == A and queried:
        assert queried.subject in ("phase-1: MVP", "a")


# ---- describe() stays cheap -----------------------------------------------------------------------


class QueryCounter:
    def __init__(self):
        self.n = 0

    def __call__(self, *args, **kwargs):
        self.n += 1


@pytest.mark.parametrize("status,demo_status,retry_count,queries", [
    ("succeeded", "ready", 0, 0), ("running", "none", 0, 0), ("queued", "none", 0, 0),
    ("cancelled", "none", 0, 0), ("intake", "none", 0, 0),
    ("failed", "none", 0, 1), ("running", "none", 1, 1),
])
def test_describe_runs_at_most_one_query(make_build, status, demo_status, retry_count, queries):
    b = make_build(status=status, demo_status=demo_status, retry_count=retry_count)
    add_events(b.id, [("gate_pass", "ok", {}), ("commit", "Committed: a", {"sha": A})])
    counter = QueryCounter()
    with session_scope() as s:
        build = s.get(Build, b.id)
        sa_event.listen(get_engine(), "before_cursor_execute", counter)
        try:
            described = partial.describe(s, build)
        finally:
            sa_event.remove(get_engine(), "before_cursor_execute", counter)
    assert counter.n == queries
    assert (described is not None) == bool(queries)


# ---- the real worker + the fixture stream → served partial demo ----------------------------------


@pytest.fixture
def partial_failed_build(fake_claude, make_build, monkeypatch, tmp_path):
    """Run the real worker (a DB-less subprocess over the internal API of a live service, slice 4B) on
    ``build_partial_fail.jsonl`` → (build, sha A, sha B)."""
    import importlib.util
    import sys

    name = "code0_tests_worker_harness"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, FIXTURES / "worker_harness.py")
        sys.modules[name] = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(sys.modules[name])
    harness = sys.modules[name]

    fake_claude.use(STREAMS / "build_partial_fail.jsonl")
    now = utcnow()
    b = make_build(idea="a shared grocery list: an API and one page", status="running",
                   title="Grocery list", brief="A grocery list: add, list, tick off.",
                   phase1_path="add an item and see it listed", assumptions=["single list"],
                   started_at=now, queued_at=now, heartbeat_at=now, stage="queued", notify=True)
    service = harness.start_live_service(monkeypatch)
    try:
        status = harness.WorkerHarness(service.url, tmp_path / "worker").run(b.id)
        assert status == "failed", harness and status
    finally:
        service.stop()
        kill_cli_groups(b.id)
    with session_scope() as s:
        evs = [events.to_dict(e) for e in events.since(s, b.id, 0)]
    kinds = [e["kind"] for e in evs if e["kind"] in ("gate_pass", "gate_fail", "commit")]
    assert kinds == ["gate_pass", "commit", "commit"]
    shas = [e["detail"]["sha"] for e in evs if e["kind"] == "commit"]
    return load(b.id), shas[0], shas[1]


async def test_failed_build_serves_its_last_gated_commit(h, live, client, sign_in, partial_failed_build):
    demos, manager = live          # Phase 5: the demos app; ``client`` = the service (API)
    b, sha_a, sha_b = partial_failed_build
    assert (b.status, b.failure_kind, b.demo_status) == ("failed", "agent_blocked", "none")
    assert sha_a != sha_b

    url = f"http://127.0.0.1:8002/apps/{b.id}/"   # absolute, on the demos origin
    viewer = sign_in("viewer")
    detail = (await client.get(f"/api/builds/{b.id}", headers=viewer.cookie_header)).json()
    assert detail["partial_demo"] == {"url": url, "sha": sha_a,
                                      "subject": "phase-1: grocery list MVP"}
    assert detail["partial_demo_url"] == url
    [row] = (await client.get("/api/builds", headers=viewer.cookie_header)).json()["builds"]
    assert row["partial_demo_url"] == url

    page = await h.wait_served(demos, f"/apps/{b.id}/", timeout=60)
    assert page.status_code == 200, page.text
    assert FASTAPI_TEXT in page.text                       # commit A, not the broken main (B)
    st = manager.states[b.id]
    assert (st.status, st.ref) == ("running", sha_a)
    assert manager.dir_for(st).name == f"{b.id}@{sha_a}"
    assert git(manager.dir_for(st), "rev-parse", "--short=7", "HEAD") == sha_a

    # the failure notification names the partial demo (same describe())
    from code0.db.models import NotificationRow
    from code0.notify import outbox

    outbox.enqueue_new()
    with session_scope() as s:
        row = s.query(NotificationRow).filter_by(build_id=b.id, kind="failed").one()
        n = outbox.compose(s, row, s.get(Build, b.id))
    assert n.demo_url and n.demo_url.endswith(f"/apps/{b.id}/")
    assert f"A partial demo of the last checked version is at {n.demo_url}." in n.text


async def test_partial_demo_stays_while_retrying_then_main_replaces_it(h, live, partial_failed_build,
                                                                      tmp_path):
    from code0.storage import bundle_key, get_storage

    client, manager = live
    manager.ref_recheck_s = 0
    b, sha_a, _ = partial_failed_build
    assert FASTAPI_TEXT in (await h.wait_served(client, f"/apps/{b.id}/", timeout=60)).text
    pid = manager.states[b.id].proc.popen.pid
    old_dir = manager.dir_for(manager.states[b.id])

    # retried (3D): failed → queued with retry_count 1 → still the same partial demo, no restart
    set_fields(b.id, status="queued", retry_count=1, finished_at=None)
    again = await client.get(f"/apps/{b.id}/", headers={"Accept": "text/html"})
    assert again.status_code == 200 and FASTAPI_TEXT in again.text
    set_fields(b.id, status="running")
    assert FASTAPI_TEXT in (await client.get(f"/apps/{b.id}/", headers={"Accept": "text/html"})).text
    assert manager.states[b.id].proc.popen.pid == pid and manager.start_count[b.id] == 1

    # the retry fixed main and the build succeeded: the next hit stops the partial and starts main
    work = tmp_path / "retry-repo"
    bundle = tmp_path / "in.bundle"
    get_storage().get_file(bundle_key(b.id), bundle)
    git(tmp_path, "clone", "-q", str(bundle), str(work))
    git(work, "checkout", "-q", "main")
    shutil.copy(FIXTURES / "mvp_fastapi" / "app" / "main.py", work / "app" / "main.py")
    main_py = work / "app" / "main.py"
    main_py.write_text(main_py.read_text().replace(FASTAPI_TEXT, RETRIED_TEXT))
    git(work, "commit", "-q", "-am", "phase-2: storage refactor done")
    out = tmp_path / "out.bundle"
    git(work, "bundle", "create", str(out), "--all")
    get_storage().put_file(bundle_key(b.id), out)
    set_fields(b.id, status="succeeded", demo_status="ready", finished_at=utcnow())

    page = await h.wait_served(client, f"/apps/{b.id}/", timeout=60)
    assert page.status_code == 200 and RETRIED_TEXT in page.text and FASTAPI_TEXT not in page.text
    st = manager.states[b.id]
    assert st.ref is None and manager.dir_for(st).name == b.id and manager.start_count[b.id] == 2
    assert not h.group_alive(pid) and not old_dir.exists()
    with session_scope() as s:
        assert partial.describe(s, s.get(Build, b.id)) is None


async def test_failed_build_without_a_gated_commit_has_no_demo(live, client, make_build, make_snapshot,
                                                               sign_in):
    demos, manager = live
    api, client = client, demos
    b = make_build(status="failed", failure_kind="crashed", failure_reason="x")
    repo = make_snapshot("mvp_fastapi", b.id)
    sha = git(repo, "rev-parse", "--short=7", "HEAD")
    add_events(b.id, [("gate_fail", "Tests: 1 failed", {}), ("commit", "Committed: mvp", {"sha": sha})])
    r = await client.get(f"/apps/{b.id}/", headers={"Accept": "text/html"})
    assert r.status_code == 404 and "No demo for this build" in r.text
    assert b.id not in manager.states
    viewer = sign_in("viewer")
    detail = (await api.get(f"/api/builds/{b.id}", headers=viewer.cookie_header)).json()
    assert detail["partial_demo"] is None and detail["partial_demo_url"] is None


async def test_gated_sha_missing_from_the_bundle_has_no_demo(h, live, make_build, make_snapshot):
    client, manager = live
    b = make_build(status="failed", failure_kind="crashed", failure_reason="x")
    make_snapshot("mvp_fastapi", b.id)
    add_events(b.id, [("gate_pass", "ok", {}), ("commit", "Committed: lost", {"sha": "deadbee"})])
    r = await h.wait_served(client, f"/apps/{b.id}/", timeout=30)
    assert r.status_code == 404 and "No demo for this build" in r.text
    assert manager.states[b.id].status == "broken"
    assert not (manager.demos_dir / f"{b.id}@deadbee").exists()


async def test_running_first_attempt_and_cancelled_builds_have_no_demo(live, make_build, make_snapshot):
    client, manager = live
    for status in ("running", "cancelled"):
        b = make_build(status=status)
        repo = make_snapshot("mvp_fastapi", b.id)
        sha = git(repo, "rev-parse", "--short=7", "HEAD")
        add_events(b.id, [("gate_pass", "ok", {}), ("commit", "Committed: mvp", {"sha": sha})])
        r = await client.get(f"/apps/{b.id}/", headers={"Accept": "text/html"})
        assert r.status_code == 404 and "No demo for this build" in r.text
    assert manager.states == {}
