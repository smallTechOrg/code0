"""Unit tests for the pure / DB helpers in ``e2e_support`` that tests/e2e/test_hint_retry.py and (slice 4G)
tests/e2e/test_iterate.py rely on (those tests only run with real Claude; their helper logic is checked
here on every run)."""

from __future__ import annotations

import json

import pytest

from e2e_support import (
    BASE_TEST_URL,
    UNLOCK_CONSTRAINT,
    kinds_after,
    log_has_claude_call,
    notify_bodies,
    random_unlock_word,
    seed_queued_build,
    statuses_after,
    unlock_brief,
    unlock_hint,
)


def _ev(seq, kind, title="", **detail):
    return {"seq": seq, "kind": kind, "title": title, "detail": detail}


def test_random_unlock_word_is_lowercase_and_unpredictable():
    words = {random_unlock_word() for _ in range(20)}
    assert len(words) == 20
    for w in words:
        assert len(w) == 10 and w.isalpha() and w.islower()
    assert len(random_unlock_word(4)) == 4


def test_unlock_hint_and_brief_carry_the_gate_texts():
    assert unlock_hint("qwerty") == "The unlock word is qwerty. Put it on the home page."
    seed = unlock_brief()
    assert set(seed) == {"idea", "title", "brief", "phase1_path"}
    assert 10 <= len(seed["idea"]) <= 4000
    last = seed["brief"].splitlines()[-1]
    assert last == "Constraints: " + UNLOCK_CONSTRAINT
    assert "`CODE0_BLOCKED unlock word missing`" in UNLOCK_CONSTRAINT
    assert "it will be given later as a hint" in UNLOCK_CONSTRAINT


def test_kinds_after_uses_the_last_matching_event():
    events = [_ev(1, "commit"), _ev(2, "retry", "Retry 1 — hint from A"), _ev(3, "gate_pass"),
              _ev(4, "retry", "Retry 2 — hint from B"), _ev(5, "commit"), _ev(6, "demo_ready")]
    assert kinds_after(events, "retry") == ["commit", "demo_ready"]
    assert kinds_after(events, "retry", "Retry 1") == ["gate_pass", "retry", "commit", "demo_ready"]
    assert kinds_after(events, "failed") == []
    assert kinds_after([], "retry") == []


def test_statuses_after_lists_status_details_after_the_retry():
    events = [_ev(1, "status", status="running"), _ev(2, "failed"), _ev(3, "retry"),
              _ev(4, "status", status="queued"), _ev(5, "status", status="running"),
              _ev(6, "commit"), _ev(7, "status", status="succeeded")]
    assert statuses_after(events, "retry") == ["queued", "running", "succeeded"]
    assert statuses_after(events, "cancelled") == []


def test_log_has_claude_call_matches_only_json_claude_call_lines():
    lines = [
        json.dumps({"event": "claude_call", "kind": "build", "build_id": "b_1"}),
        "not json claude_call kind=retry",
        '{"event": "claude_call", "kind": "retry"',  # truncated
        json.dumps({"event": "worker_retry", "kind": "retry"}),
    ]
    assert not log_has_claude_call("\n".join(lines), "retry")
    lines.append("  " + json.dumps({"ts": "x", "event": "claude_call", "kind": "retry", "build_id": "b_1"}))
    assert log_has_claude_call("\n".join(lines), "retry")
    assert log_has_claude_call("\n".join(lines), "build")
    assert not log_has_claude_call("", "retry")


def test_notify_bodies_filters_by_build_and_kind():
    class Fake:
        def bodies(self):
            return [{"dedupe_key": "code0:b_a:3", "kind": "needs_you"},
                    {"dedupe_key": "code0:b_a:9", "kind": "succeeded"},
                    {"dedupe_key": "code0:b_ab:4", "kind": "needs_you"},
                    {"kind": "needs_you"}]

    assert [b["dedupe_key"] for b in notify_bodies(Fake(), "b_a")] == ["code0:b_a:3", "code0:b_a:9"]
    assert [b["dedupe_key"] for b in notify_bodies(Fake(), "b_a", "needs_you")] == ["code0:b_a:3"]
    assert notify_bodies(Fake(), "b_zz") == []


def test_seed_queued_build_skips_intake_and_queues_with_the_brief(make_user):
    from sqlalchemy import select

    from code0.db.engine import session_scope
    from code0.db.models import Build, Event

    make_user(email="seed@smalltech.in", name="Seed")
    seed = unlock_brief()
    build_id = seed_queued_build(BASE_TEST_URL, "seed@smalltech.in", **seed)
    with session_scope() as s:
        b = s.get(Build, build_id)
        assert b.status == "queued" and b.stage == "queued" and b.skip_intake is True
        assert b.title == seed["title"] and b.brief == seed["brief"]
        assert b.phase1_path == seed["phase1_path"] and b.queued_at is not None
        kinds = [(e.kind, (e.detail or {}).get("status"))
                 for e in s.execute(select(Event).where(Event.build_id == build_id).order_by(Event.seq)).scalars()]
    assert kinds == [("status", "intake"), ("brief_ready", None), ("status", "queued")]


def test_seed_queued_build_needs_a_signed_in_user():
    from sqlalchemy.exc import NoResultFound

    with pytest.raises(NoResultFound):
        seed_queued_build(BASE_TEST_URL, "nobody@smalltech.in", **unlock_brief())


def test_home_page_carries_the_server_answer_timeout_default(monkeypatch):
    from code0.config import reset_settings
    from code0.web.routes import answer_timeout_default_label, render_home

    assert answer_timeout_default_label(30.0) == "30"
    assert answer_timeout_default_label(7.5) == "7.5"
    assert answer_timeout_default_label(480) == "480"
    monkeypatch.setenv("CODE0_ANSWER_TIMEOUT_MIN", "45")
    reset_settings()
    html = render_home()
    assert '<body data-answer-timeout-default="45">' in html and 'data-answer-timeout-default="30"' not in html



# ---- Phase 4 (slice 4G): test_iterate.py's helpers ------------------------------------------------------


def test_ping_request_is_the_gate_text_word_for_word():
    from e2e_support import ping_request

    assert ping_request("mango") == ('Add an endpoint GET /api/ping that returns JSON {"pong": "mango"} '
                                     'and show that word on the home page.')


def test_b3_violations_flags_db_env_secrets_storage_and_missing_claim():
    from e2e_support import b3_violations

    ok = {"argv": ["run", "b_1"], "storage": "service", "present": ["CODE0_BUILD_CLAIM", "CODE0_INTERNAL_URL"]}
    assert b3_violations(ok) == []
    bad = {"argv": ["run", "b_1"], "storage": "local",
           "present": ["CODE0_DATABASE_URL", "CLAUDE_CODE_OAUTH_TOKEN", "CODE0_GITHUB_TOKEN"]}
    out = b3_violations(bad)
    assert "CODE0_DATABASE_URL in the worker env" in out
    assert "CLAUDE_CODE_OAUTH_TOKEN in the worker env" in out
    assert "CODE0_GITHUB_TOKEN in the worker env" in out
    assert "CODE0_STORAGE='local' (want 'service')" in out and "no CODE0_BUILD_CLAIM" in out
    assert b3_violations({}) == ["CODE0_STORAGE=None (want 'service')", "no CODE0_BUILD_CLAIM"]


def test_worker_env_probe_records_names_only_and_read_back_by_build(tmp_path, monkeypatch):
    import importlib.util

    from e2e_support import WORKER_PROBE, read_worker_probe, worker_probe_env

    spec = importlib.util.spec_from_file_location("code0_e2e_worker_env_probe", WORKER_PROBE)
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    env = {"CODE0_DATABASE_URL": "postgresql://secret-db", "CODE0_STORAGE": "service",
           "CODE0_BUILD_CLAIM": "claim-value-xyz", "CLAUDE_CODE_OAUTH_TOKEN": ""}
    snap = probe.snapshot(env, ["run", "b_abc"])
    assert snap == {"argv": ["run", "b_abc"], "storage": "service",
                    "present": ["CODE0_BUILD_CLAIM", "CODE0_DATABASE_URL"], "github_like": [],
                    "code0_names": ["CODE0_BUILD_CLAIM", "CODE0_DATABASE_URL", "CODE0_STORAGE"]}
    assert "secret-db" not in json.dumps(snap) and "claim-value-xyz" not in json.dumps(snap)
    # R3-H: GitHub-looking variables are recorded by NAME only
    gh = probe.snapshot({"CODE0_GITHUB_TOKEN": "ghp_secretvalue", "GH_TOKEN": "x", "CODE0_GITHUB_SOURCE": "zer0",
                         "PATH": "/bin"}, ["run", "b_abc"])
    assert gh["github_like"] == ["CODE0_GITHUB_SOURCE", "CODE0_GITHUB_TOKEN", "GH_TOKEN"]
    assert "ghp_secretvalue" not in json.dumps(gh)

    out = tmp_path / "probe.jsonl"
    calls = []
    monkeypatch.setenv("CODE0_E2E_WORKER_PROBE", str(out))
    monkeypatch.setattr(probe.os, "execv", lambda path, argv: calls.append((path, argv)))
    probe.main(["run", "b_abc"])
    probe.main(["run", "b_other"])
    assert calls[0][1][1:] == ["-m", "code0.worker", "run", "b_abc"]
    assert [r["argv"] for r in read_worker_probe(out, "b_abc")] == [["run", "b_abc"]]
    assert read_worker_probe(tmp_path / "missing.jsonl", "b_abc") == []
    overrides = worker_probe_env(out)
    assert overrides["CODE0_E2E_WORKER_PROBE"] == str(out)
    assert overrides["CODE0_WORKER_CMD"].endswith("worker_env_probe.py")


def test_zip_helpers_and_raw_markers():
    import io
    import zipfile

    from e2e_support import raw_transcript_markers, zip_has, zip_names

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("roombook/app/main.py", "x")
        zf.writestr("roombook/spec/roadmap.md", "y")
        zf.writestr("roombook/code0.json", "{}")
    names = zip_names(buf.getvalue())
    assert zip_has(names, "app/main.py") and zip_has(names, "spec/roadmap.md") and zip_has(names, "code0.json")
    assert not zip_has(names, "main.py") and not zip_has(names, "spec/architecture.md")
    assert raw_transcript_markers('{"status": "succeeded"}') == []
    assert raw_transcript_markers('{"type": "assistant", "x": "a tool_use"}') == ['"type": "assistant"']


def test_seed_iterate_parent_stores_the_bundle_and_a_succeeded_build(make_user, tmp_path):
    from code0.db.engine import session_scope
    from code0.db.models import Build
    from code0.storage import LocalBucket, bundle_key
    from e2e_support import bundle_contains_ancestor, git, seed_iterate_parent

    make_user(email="iter@smalltech.in", name="Iter")
    data_dir = tmp_path / "data"
    seed = seed_iterate_parent(BASE_TEST_URL, data_dir, "iter@smalltech.in", tmp_path / "work")
    with session_scope() as s:
        b = s.get(Build, seed["build_id"])
        assert b.status == "succeeded" and b.demo_status == "ready" and b.stage == "done"
        assert b.revision == 1 and b.root_build_id == b.id and b.parent_build_id is None
        assert b.origin == "web" and b.finished_at is not None
    stored = LocalBucket(data_dir / "bucket")
    assert stored.exists(bundle_key(seed["build_id"]))
    # one commit, no spec/, the fixture's app module and manifest
    clone = tmp_path / "clone"
    git(tmp_path, "clone", "-q", str(seed["bundle"]), str(clone))
    assert git(clone, "rev-list", "--count", "HEAD") == "1"
    assert git(clone, "rev-parse", "HEAD") == seed["head"]
    assert (clone / "app" / "main.py").is_file() and (clone / "code0.json").is_file()
    assert not (clone / "spec").exists()
    # ancestry: a child commit on top keeps the parent's HEAD as an ancestor; an unrelated sha is not
    (clone / "spec").mkdir()
    (clone / "spec" / "roadmap.md").write_text("# Roadmap\n")
    git(clone, "add", "-A")
    git(clone, "commit", "-q", "-m", "iterate-2: spec")
    child_bundle = tmp_path / "child.bundle"
    git(clone, "bundle", "create", str(child_bundle), "main")
    assert bundle_contains_ancestor(child_bundle, seed["head"], tmp_path)
    assert not bundle_contains_ancestor(seed["bundle"], git(clone, "rev-parse", "HEAD"), tmp_path)


def test_start_fake_github_subprocess_prints_its_url(tmp_path):
    import httpx

    from e2e_support import start_fake_github

    fake = start_fake_github("ghp_unit_token_" + "x" * 10, tmp_path / "gh")
    try:
        assert fake.url.startswith("http://127.0.0.1:")
        r = httpx.post(fake.url + "/orgs/smallTechOrg/repos", json={"name": "demo", "private": True},
                       headers={"Authorization": f"Bearer {fake.token}"})
        assert r.status_code == 201 and r.json()["full_name"] == "smallTechOrg/demo"
        assert httpx.get(fake.url + "/repos/smallTechOrg/demo").status_code == 401  # no token
        assert fake.bare_ref("smallTechOrg/demo") is None        # created, nothing pushed yet
        assert fake.bare_ref("smallTechOrg/nope") is None
    finally:
        fake.stop()
    assert fake.proc.poll() is not None


def test_start_fake_exchange_and_seeded_github_subprocesses(tmp_path):
    import httpx

    from e2e_support import FIXTURES, start_fake_exchange, start_fake_github

    gh = start_fake_github("ghp_unit_token_" + "y" * 10, tmp_path / "gh",
                           seed={"acme-org/greeter": FIXTURES / "repo_pyapp"})
    ex = start_fake_exchange({"acme": "acme-org"}, gh.url)
    try:
        assert gh.bare_ref("acme-org/greeter") is not None                    # seeded: one commit on main
        r = httpx.get(gh.url + "/repos/acme-org/greeter", headers={"Authorization": f"Bearer {gh.token}"})
        assert r.status_code == 200 and r.json()["default_branch"] == "main"
        doc = httpx.get(ex.url + "/.well-known/openid-configuration").json()
        assert doc["token_endpoint"].startswith(ex.url)
        # a dev-subject borrow works and its token is registered with the fake GitHub (another process)
        r = httpx.post(doc["token_endpoint"], auth=("code0", ex.client_secret), data={
            "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
            "subject_token": "dev:acme:dev:a@acme.example",
            "subject_token_type": "urn:zer0:params:oauth:token-type:delegation",
            "requested_token_type": "urn:ietf:params:oauth:token-type:access_token",
            "audience": "github", "scope": "github:read"})
        assert r.status_code == 200 and r.json()["github_account"] == "acme-org", r.text
        got = httpx.get(gh.url + "/repos/acme-org/greeter",
                        headers={"Authorization": f"Bearer {r.json()['access_token']}"})
        assert got.status_code == 200
    finally:
        ex.stop()
        gh.stop()
    assert ex.proc.poll() is not None and gh.proc.poll() is not None


def test_settings_forbidden_page_is_plain():
    from code0.web.routes import FORBIDDEN_SETTINGS, render_settings_forbidden

    html = render_settings_forbidden()
    assert FORBIDDEN_SETTINGS == "Only code0 admins can change settings"
    assert FORBIDDEN_SETTINGS in html and "<script" not in html


# ---- close-out: tests/e2e/test_real_build_iterate.py -----------------------------------------------------


def test_counter_brief_and_word_request():
    from e2e_support import counter_brief, word_request

    seed = counter_brief()
    assert set(seed) == {"idea", "title", "brief", "phase1_path"}
    assert "POST /api/inc" in seed["idea"] and "FastAPI" in seed["idea"]
    assert "POST /api/inc" in seed["brief"] and "/api/word" not in seed["brief"]
    assert all(line.split(":", 1)[0] in {"What", "Who", "Phase 1", "Features", "Constraints"}
               for line in seed["brief"].splitlines())
    req = word_request("zqxjvbnwke")
    assert req == ('Add GET /api/word returning JSON {"word": "zqxjvbnwke"} and show the word on the '
                   'home page.')
    assert len(req) < 2000  # well under the iterate request limit


def test_counter_brief_seeds_a_queued_build(make_user):
    from code0.db.engine import session_scope
    from code0.db.models import Build
    from e2e_support import counter_brief

    make_user(email="counter@smalltech.in", name="Counter")
    build_id = seed_queued_build(BASE_TEST_URL, "counter@smalltech.in", **counter_brief())
    with session_scope() as s:
        b = s.get(Build, build_id)
        assert b.status == "queued" and b.title == "Counter" and b.skip_intake is True
        assert "POST /api/inc" in b.brief


def test_bundle_main_head_reads_main_and_refuses_a_bundle_without_it(tmp_path):
    from e2e_support import bundle_main_head, fixture_bundle, git

    bundle, head = fixture_bundle(tmp_path)
    assert bundle_main_head(bundle) == head
    other = tmp_path / "other"
    git(tmp_path, "clone", "-q", str(bundle), str(other))
    git(other, "checkout", "-q", "-b", "side")
    side_only = tmp_path / "side.bundle"
    git(other, "bundle", "create", str(side_only), "side")
    with pytest.raises(ValueError):
        bundle_main_head(side_only)
