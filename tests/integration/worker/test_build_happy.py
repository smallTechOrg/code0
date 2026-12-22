"""Happy path: the real worker (a subprocess with no database access, over the internal API) drives
the fake CLI replaying build_happy.jsonl, which creates the fixture FastAPI MVP + real commits in the
workspace; the snapshot is uploaded through storage grants and verified for real."""

from __future__ import annotations

import json

import httpx

from code0.storage import bundle_key, get_storage, state_key

PRIVATE = ("SECRET-THINKING", "PRIVATE-NARRATION", "PRIVATE-FILE-CONTENT")


def _kinds(evs):
    out = []
    for e in evs:
        if e["kind"] == "stage":
            out.append(f"stage:{e['detail']['stage']}")
        elif e["kind"] != "status":
            out.append(e["kind"])
    return out


def _subsequence(needle, hay):
    it = iter(hay)
    return all(any(x == y for y in it) for x in needle)


def test_happy_build_succeeds_with_verified_demo(fake_claude, running_build, live_server, sign_in, h,
                                                  settings):
    live = live_server()
    fake_claude.use(h.STREAMS / "build_happy.jsonl")
    b, token = running_build()

    status = h.run_worker(b.id, token)

    assert status == "succeeded", h.last.output[-3000:]
    assert h.last.returncode == 0
    row = h.build_row(b.id)
    assert row.status == "succeeded" and row.demo_status == "ready" and row.stage == "done"
    assert row.result_summary == "CODE0_DONE phase=1"
    assert row.claude_session_id == "fake-session-0001"
    assert row.finished_at is not None and row.bridge_token_hash.startswith("retired:")
    assert row.failure_kind is None and row.output_tail is None

    evs = h.build_events(b.id)
    kinds = _kinds(evs)
    assert _subsequence(["stage:build_started", "stage:spec", "stage:scaffold", "subagent", "gate_pass",
                         "commit", "stage:verify", "demo_ready", "done"], kinds), kinds
    titles = [e["title"] for e in evs]
    for t in ("Build started", "Writing the spec", "Spec written", "Building the skeleton",
              "Tests passed (5)", "Saved progress: FastAPI + SQLite skeleton",
              "Building part 1: Slice 1A: todo API and page", "Checking quality",
              "Checking the work: Gate phase 1",
              "Tests passed (23)", "Run manifest written", "Saved progress: phase-1: todo MVP",
              "0 of 4 steps done", "1 of 4 steps done", "4 of 4 steps done",
              "Build agent finished (1h 12m) — checking the demo", "Demo ready", "Done"):
        assert t in titles, (t, titles)
    demo = next(e for e in evs if e["kind"] == "demo_ready")
    assert demo["detail"]["url"] == f"/apps/{b.id}/"
    assert [e["seq"] for e in evs] == list(range(1, len(evs) + 1))

    # storage: every stream line verbatim, final bundle + state checkpoint
    storage = get_storage()
    raw = storage.read_log(b.id).decode().splitlines()
    assert raw[0].startswith('{"type": "system", "subtype": "init"')
    assert any("SECRET-THINKING" in line for line in raw)  # raw log keeps everything
    assert sum(1 for line in raw if '"type": "result"' in line) == 1
    assert storage.exists(bundle_key(b.id))
    state = json.loads(storage.get_bytes(state_key(b.id)))
    assert state["claude_session_id"] == "fake-session-0001" and state["last_seq"] > 5

    # the CLI call: harness slash line + rendered brief on stdin, build argv
    (call,) = fake_claude.calls()
    assert call["stdin"].splitlines()[0] == "/zero-shot-harness:zero-shot-build"
    assert f"code0 BUILD — build_id {b.id}, scope phase1" in call["stdin"]
    assert "A todo list: add, list, complete." in call["stdin"]
    assert f"/apps/{b.id}/" in call["stdin"] and "Then STOP" in call["stdin"]
    argv = call["argv"]
    assert argv[argv.index("--output-format") + 1] == "stream-json"
    assert argv[argv.index("--disallowedTools") + 1] == "AskUserQuestion"
    assert argv[argv.index("--mcp-config") + 1].endswith(".code0/mcp.json")
    assert "--resume" not in argv

    # nothing private reaches the API or the events stream
    editor = sign_in("viewer")
    with httpx.Client(base_url=live.url, headers=editor.cookie_header, timeout=15) as c:
        detail = c.get(f"/api/builds/{b.id}")
        assert detail.status_code == 200
        assert detail.json()["status"] == "succeeded" and detail.json()["demo_url"] == f"http://127.0.0.1:8002/apps/{b.id}/"  # Phase 5
        sse = c.get(f"/api/builds/{b.id}/events", headers={"Accept": "text/event-stream"})
    for body in (detail.text, sse.text):
        for marker in PRIVATE:
            assert marker not in body
    assert "Demo ready" in sse.text


def test_workspace_repo_is_on_main_with_the_commits(fake_claude, running_build, live_server, h,
                                                    settings, tmp_path):
    import subprocess

    live_server()
    fake_claude.use(h.STREAMS / "build_happy.jsonl")
    b, token = running_build()
    assert h.run_worker(b.id, token, verify=h.VerifyStub([(True, None, "")])) == "succeeded"
    ws = settings.data_path / "workspaces" / b.id
    log = subprocess.run(["git", "log", "--format=%s", "main"], cwd=ws, capture_output=True,
                         text=True).stdout.splitlines()
    assert log == ["phase-1: todo MVP", "scaffold: FastAPI + SQLite skeleton"]
    tracked = subprocess.run(["git", "ls-files"], cwd=ws, capture_output=True, text=True).stdout
    assert "code0.json" in tracked and ".code0/" not in tracked  # mcp.json (token) never committed
    # the bundle restores the same history
    clone = tmp_path / "clone"
    get_storage().get_file(bundle_key(b.id), tmp_path / "r.bundle")
    subprocess.run(["git", "clone", "-q", str(tmp_path / "r.bundle"), str(clone)], check=True)
    assert (clone / "code0.json").is_file()


def test_worker_ran_without_database_or_claude_token(fake_claude, running_build, live_server, h):
    """B3: the worker process had no DB URL / Claude token and reached its build only via the API."""
    live_server()
    fake_claude.use(h.STREAMS / "build_resume_ok.jsonl")
    b, claim = running_build()
    assert h.run_worker(b.id, claim, verify=h.VerifyStub([(True, None, "")])) == "succeeded"
    out = h.last.output
    for marker in ("CODE0_DATABASE_URL", "postgresql", "sqlalchemy"):
        assert marker not in out, marker
    claimed = h.last.log_events("worker_claimed")
    assert claimed == []                                    # service-side log, not the worker's
    calls = [rec for rec in h.last.log_events("claude_call")]
    assert calls and calls[0]["kind"] == "build"
    # the claim code was single use: redeeming it again is refused
    import httpx

    r = httpx.post(f"{h.harness.base_url}/internal/builds/{b.id}/claim",
                   headers={"Authorization": f"Bearer {claim}"}, json={"execution": "local:1"})
    assert r.status_code == 403
