"""Slice 1F gate — headless-browser walks against a live server on port 8011 driven by the fake CLI.

Server: ``python -m code0`` with ``CODE0_DEV_LOGIN=1``, its own database ``code0_1f_e2e_test``, a temp
``CODE0_DATA_DIR`` and ``FAKE_CLAUDE_SCENARIO`` = a temp copy of ``tests/fixtures/intake/e2e/`` plus a
``build.jsonl`` (the happy build stream with an ``ask_user`` "needs you" card spliced in before the
final manifest/commit — it copies and commits the ``mvp_fastapi`` fixture).
"""

from __future__ import annotations

import json
import re
import shlex
import shutil
import sys
from pathlib import Path

import pytest
from playwright.sync_api import Page, expect, sync_playwright

from e2e_support import FIXTURES, db_url, prepare_database, start_server, stop_server, wait_for

pytestmark = pytest.mark.timeout(900)

PORT = 8011
DB_NAME = "code0_1f_e2e_test"
FAKE_CLAUDE_BIN = f"{shlex.quote(sys.executable)} {shlex.quote(str(FIXTURES / 'fake_claude.py'))}"
IDEA = "a booking page for our meeting rooms"
ASK = {"_ask_user": {
    "context": "Need to know who can delete todos",
    "questions": [{"question": "Who may delete a todo?",
                   "options": [{"label": "Anyone", "description": "simplest"},
                               {"label": "Only its creator", "description": "needs names"}],
                   "multi_select": False, "default": ["Anyone"]}]}}
STUB_CHIP = "Coming in a later phase"


def build_scenario(dest: Path) -> Path:
    shutil.copytree(FIXTURES / "intake" / "e2e", dest)
    lines = (FIXTURES / "streams" / "build_happy.jsonl").read_text().splitlines()
    # splice the needs-you question in right after the quality gate, before the manifest is written
    at = next(i for i, ln in enumerate(lines) if '"_write"' in ln and "code0.json" in ln)
    lines.insert(at, json.dumps(ASK))
    (dest / "build.jsonl").write_text("\n".join(lines) + "\n")
    return dest


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    base = tmp_path_factory.mktemp("ui_fake")
    url = db_url(DB_NAME)
    prepare_database(url)
    scenario = build_scenario(base / "scenario")
    srv = start_server(PORT, {
        "CODE0_ENV_FILE": "", "CODE0_DATABASE_URL": url, "CODE0_CLAUDE_BIN": FAKE_CLAUDE_BIN,
        "FAKE_CLAUDE_SCENARIO": str(scenario), "CODE0_INTAKE_MIN_ROUNDS": "1",
        "CODE0_INTAKE_MAX_ROUNDS": "2", "CODE0_SESSION_SECRET": "e2e-secret-" + "y" * 40,
    }, data_dir=base / "data", log_path=base / "server.log")
    yield srv
    stop_server(srv)


@pytest.fixture(scope="module")
def browser():
    with sync_playwright() as p:
        b = p.chromium.launch()
        yield b
        b.close()


@pytest.fixture
def context(browser):
    ctx = browser.new_context(viewport={"width": 1280, "height": 900})
    ctx.set_default_timeout(20_000)
    yield ctx
    ctx.close()


def dev_login(page: Page, base: str, role: str, email: str, name: str) -> None:
    page.goto(base + "/")
    expect(page).to_have_url(re.compile(r"/login\?next=%2F|/login\?next=/"))
    form = page.get_by_test_id("dev-login-form")
    expect(form).to_be_visible()
    page.get_by_test_id("dev-email").fill(email)
    page.get_by_test_id("dev-name").fill(name)
    page.get_by_test_id("dev-role").select_option(role)
    page.get_by_test_id("dev-submit").click()
    expect(page).to_have_url(base + "/")
    expect(page.get_by_test_id("current-user")).to_contain_text(name)


def timeline_item(page: Page, kind: str, text: str):
    return page.locator(f'[data-testid="timeline-item"][data-kind="{kind}"]', has_text=text)


# ---- sign-in page ----------------------------------------------------------------------------------


def test_login_page_dev_box_and_unconfigured_zer0(server, context):
    page = context.new_page()
    page.goto(server.url + "/b/b_doesnotexist")
    expect(page).to_have_url(re.compile(r"/login\?next=/b/b_doesnotexist$"))
    expect(page.get_by_text("smallTech's build agent")).to_be_visible()
    expect(page.get_by_test_id("dev-login-form")).to_contain_text("DEV SIGN-IN — local only")
    expect(page.get_by_test_id("signin-not-configured")).to_have_text("Sign-in is not configured")
    expect(page.get_by_test_id("signin-zer0")).to_be_hidden()
    # the dev form carries next= through; an unknown build then shows a friendly not-found card
    page.get_by_test_id("dev-email").fill("nobody@smalltech.in")
    page.get_by_test_id("dev-submit").click()
    expect(page).to_have_url(server.url + "/b/b_doesnotexist")
    expect(page.get_by_test_id("build-not-found")).to_be_visible()


def test_login_error_shows_only_known_codes(server, context):
    page = context.new_page()
    page.goto(server.url + "/login?error=signin_failed")
    expect(page.get_by_test_id("login-error")).to_have_text("Sign-in didn't complete. Please try again.")
    page.goto(server.url + "/login?error=Your+account+is+locked.+Call+555-0100")
    expect(page.get_by_test_id("login-error")).to_be_hidden()
    assert "555-0100" not in page.content()


# ---- the editor journey ----------------------------------------------------------------------------


def test_editor_walk_idea_to_demo(server, context):
    page = context.new_page()
    base = server.url
    dev_login(page, base, "editor", "eddie@smalltech.in", "Eddie Editor")
    expect(page.get_by_test_id("builds-empty")).to_have_text(
        "No builds yet — describe your first idea above.")
    expect(page.get_by_test_id("claude-status")).to_have_text("Claude ready")

    # validation: too short → inline error, no navigation
    page.get_by_test_id("idea-input").fill("short")
    page.get_by_test_id("start-build").click()
    expect(page.get_by_test_id("idea-error")).to_be_visible()
    expect(page).to_have_url(base + "/")

    page.get_by_test_id("idea-input").fill(IDEA)
    expect(page.get_by_test_id("idea-counter")).to_have_text(f"{len(IDEA)} / 4000")
    expect(page.get_by_test_id("scope-phase1")).to_be_checked()
    page.get_by_test_id("start-build").click()
    expect(page).to_have_url(re.compile(r"/b/b_[a-z0-9]+$"))
    build_id = page.url.rsplit("/", 1)[1]

    # intake round 1 (fake CLI round_1.json)
    card = page.get_by_test_id("needs-you-card")
    expect(card).to_contain_text("Round 1 of the questions", timeout=30_000)
    expect(card.get_by_test_id("card-ack")).to_contain_text("A booking page for meeting rooms")
    expect(card).to_contain_text("suggested")
    expect(card.get_by_test_id("answer-countdown")).to_contain_text("code0 will use the suggested answers")
    expect(page.get_by_test_id("build-status")).to_have_text("Asking you questions")
    # submitting with nothing picked is refused client-side
    card.get_by_test_id("answer-submit").click()
    expect(card.get_by_role("alert")).to_contain_text("Pick at least one option")
    card.locator('[data-testid="option-chip"][data-label="Meeting rooms"]').click()
    card.locator('[data-testid="option-chip"][data-label="Desks"]').click()
    card.locator('[data-testid="option-chip"][data-label="Whole day"]').click()
    card.locator('[data-testid="option-chip"][data-label="30-minute slots"]').click()  # single-select swap
    expect(card.locator('[data-label="Whole day"]')).to_have_attribute("aria-pressed", "false")
    card.get_by_test_id("answer-other").first.fill("Parking spots too")
    card.get_by_test_id("answer-submit").click()

    # brief (max 2 rounds → the brief) then the build
    brief = page.get_by_test_id("brief")
    expect(brief).to_contain_text("RoomBook", timeout=30_000)
    expect(brief).to_contain_text("Phase 1 delivers:")
    expect(brief).to_contain_text("Assumed: Rooms are seeded with three sample rooms")
    expect(page.get_by_test_id("qa-history")).to_contain_text("Meeting rooms, Desks, Other: Parking spots too")
    expect(page.get_by_test_id("qa-history")).to_contain_text("answered by Eddie Editor")

    expect(timeline_item(page, "stage", "Spec written")).to_be_visible(timeout=120_000)
    expect(timeline_item(page, "subagent", "Slice 1")).to_be_visible(timeout=60_000)
    gate = timeline_item(page, "gate_pass", "Gate passed")
    expect(gate.first).to_be_visible(timeout=60_000)
    expect(gate.first).to_contain_text("Tests:")
    expect(timeline_item(page, "commit", "Committed:").first).to_be_visible()

    # the in-build ask_user card
    bcard = page.locator('[data-testid="needs-you-card"][data-source="build"]')
    expect(bcard).to_contain_text("The build needs you", timeout=60_000)
    expect(bcard.get_by_test_id("card-context")).to_have_text("Need to know who can delete todos")
    expect(page.get_by_test_id("build-status")).to_have_text("Needs you")
    expect(timeline_item(page, "needs_you", "The build needs you")).to_be_visible()
    # paired rows fold: the "Waiting for your answer" status row is not shown beside needs_you
    expect(timeline_item(page, "status", "Waiting for your answer")).to_have_count(0)
    expect(page.get_by_test_id("cancel-build")).to_be_visible()
    bcard.locator('[data-testid="option-chip"][data-label="Only its creator"]').click()
    bcard.get_by_test_id("answer-submit").click()
    expect(timeline_item(page, "answered", "Only its creator")).to_be_visible(timeout=30_000)

    # demo verification boots the fixture MVP; then "Demo ready"
    expect(timeline_item(page, "demo_ready", "Demo ready")).to_be_visible(timeout=240_000)
    expect(page.get_by_test_id("build-status")).to_have_text("Demo ready", timeout=30_000)
    expect(page.get_by_test_id("cancel-build")).to_be_hidden()
    expect(page.get_by_test_id("timer-total")).to_have_text(re.compile(r"^\d+(s|m \d\ds|h \d\dm)$"))
    expect(page.get_by_test_id("timer-split")).to_contain_text("active")
    expect(page.get_by_test_id("stage-time-spec")).to_have_text(re.compile(r"\d+s"))
    expect(page.get_by_test_id("stage-done")).to_have_attribute("data-state", "done")
    expect(page.get_by_test_id("stage-phase")).to_have_attribute("data-state", "done")  # slices ran
    expect(page.get_by_test_id("result-ok")).not_to_contain_text("CODE0_DONE")
    expect(page.get_by_test_id("qa-history")).to_contain_text("Only its creator")
    # "Build finished" + "Done" fold into one row
    expect(timeline_item(page, "done", "Build finished")).to_have_count(1)
    expect(timeline_item(page, "status", "Build finished")).to_have_count(0)
    # no duplicated rows after the stream closed/reconnected
    seqs = page.locator('[data-testid="timeline-item"]').evaluate_all("els => els.map(e => e.dataset.seq)")
    assert len(seqs) == len(set(seqs)) and seqs == sorted(seqs, key=int)
    # raw transcript never reaches the page
    assert "PRIVATE-NARRATION" not in page.content() and "SECRET-THINKING" not in page.content()

    # result stubs: visible, disabled, labelled
    for testid in ("stub-export-github", "stub-download-repo"):
        expect(page.get_by_test_id(testid)).to_be_disabled()
    expect(page.get_by_test_id("stub-iterate")).to_contain_text(STUB_CHIP)
    expect(page.get_by_test_id("result-ok")).to_contain_text(STUB_CHIP)

    link = page.get_by_test_id("demo-link")
    expect(link).to_have_attribute("href", f"/apps/{build_id}/")
    with context.expect_page() as popup:
        link.click()
    demo = popup.value
    expect(demo.get_by_text("Fixture FastAPI MVP says hello")).to_be_visible(timeout=120_000)

    # home list now shows the finished build with its demo link
    page.goto(base + "/")
    row = page.locator(f'[data-testid="build-row"][data-id="{build_id}"]')
    expect(row.get_by_test_id("build-row-status")).to_have_text("Demo ready")
    expect(row).to_contain_text("RoomBook")
    expect(row.get_by_test_id("row-demo-link")).to_have_attribute("href", f"/apps/{build_id}/")


# ---- viewer ----------------------------------------------------------------------------------------


def test_viewer_sees_pages_without_controls(server, context, api_factory):
    editor = api_factory(server.url, "erin@smalltech.in", "editor", "Erin")
    r = editor.post("/api/builds", json={"idea": "a shared grocery list for our flat"})
    assert r.status_code == 201, r.text
    build_id = r.json()["id"]
    wait_for(lambda: any(c["status"] == "pending" for c in editor.get(f"/api/builds/{build_id}").json()["cards"]),
             timeout=30, what="intake card")

    page = context.new_page()
    dev_login(page, server.url, "viewer", "vera@smalltech.in", "Vera Viewer")
    expect(page.get_by_test_id("view-only")).to_have_text("View only")
    expect(page.get_by_test_id("idea-form")).to_have_count(0)
    expect(page.get_by_test_id("start-build")).to_have_count(0)
    expect(page.get_by_test_id("viewer-note")).to_be_visible()
    row = page.locator(f'[data-testid="build-row"][data-id="{build_id}"]')
    expect(row.get_by_test_id("needs-you-dot")).to_be_visible()
    row.get_by_test_id("build-link").click()

    expect(page).to_have_url(f"{server.url}/b/{build_id}")
    card = page.get_by_test_id("needs-you-card")
    expect(card).to_contain_text("Round 1 of the questions")
    expect(card.get_by_test_id("card-readonly")).to_be_visible()
    expect(card.get_by_test_id("answer-submit")).to_have_count(0)
    expect(card.get_by_test_id("answer-default")).to_have_count(0)
    expect(card.get_by_test_id("option-chip").first).to_be_disabled()
    expect(page.get_by_test_id("cancel-build")).to_be_hidden()

    # the API agrees: a viewer's answer is refused
    viewer_api = api_factory(server.url, "vera@smalltech.in", "viewer")
    card_id = next(c["id"] for c in viewer_api.get(f"/api/builds/{build_id}").json()["cards"])
    r = viewer_api.post(f"/api/builds/{build_id}/questions/{card_id}/answer", json={"let_code0_decide": True})
    assert r.status_code == 403

    # the editor's "let code0 decide" + cancel tidy up this build
    assert editor.post(f"/api/builds/{build_id}/cancel").status_code in (200, 202)
    expect(page.get_by_test_id("cancelled")).to_have_text("Cancelled by Erin", timeout=30_000)
    expect(timeline_item(page, "cancelled", "Cancelled by Erin")).to_have_count(1)
    expect(timeline_item(page, "status", "Build cancelled")).to_have_count(0)


# ---- labelled stubs + failure panel ----------------------------------------------------------------


def test_stub_labels_and_failure_panel_escape_server_text(server, context, api_factory):
    from sqlalchemy import create_engine, text

    page = context.new_page()
    dev_login(page, server.url, "editor", "stella@smalltech.in", "Stella")
    for testid in ("stub-slack", "stub-claude-account"):
        stub = page.get_by_test_id(testid)
        expect(stub).to_be_visible()
        expect(stub).to_have_attribute("aria-disabled", "true")
        expect(stub).to_contain_text(STUB_CHIP)
    expect(page.get_by_test_id("stub-claude-account")).to_contain_text("smallTech owner's Claude Pro")
    expect(page.get_by_test_id("stub-slack").locator("input")).to_be_disabled()
    settings = page.get_by_test_id("stub-settings")
    expect(settings).to_have_attribute("aria-disabled", "true")
    expect(settings).to_have_attribute("title", "Claude account: smallTech owner's Claude Pro")

    # a failed build (state set directly in the DB): reason, stage, output tail, hint stub — all as text
    editor = api_factory(server.url, "stella@smalltech.in", "editor", "Stella")
    build_id = editor.post("/api/builds", json={"idea": "a tiny quiz app for the team"}).json()["id"]
    assert editor.post(f"/api/builds/{build_id}/cancel").status_code == 200  # never reaches a worker
    evil = '<img src=x onerror="window.__pwned=1">'
    tail = "\n".join(f"line {i}" for i in range(1, 61)) + "\n" + evil
    engine = create_engine(db_url(DB_NAME))
    with engine.begin() as conn:
        conn.execute(text("UPDATE builds SET status='failed', failure_kind='agent_blocked', "
                          "failure_reason=:r, output_tail=:t, stage='phase' WHERE id=:id"),
                     {"r": "The agent got stuck. " + evil, "t": tail, "id": build_id})
    engine.dispose()
    page.goto(f"{server.url}/b/{build_id}")
    failure = page.get_by_test_id("failure")
    expect(failure.get_by_test_id("failure-reason")).to_have_text("The agent got stuck. " + evil)
    expect(failure.get_by_test_id("output-tail")).to_contain_text(evil)
    tail_text = failure.get_by_test_id("output-tail").inner_text()
    assert "line 20" not in tail_text.split("\n") and "line 60" in tail_text  # ≤ 40 lines
    hint = page.get_by_test_id("stub-hint-retry")
    expect(hint).to_be_disabled()
    expect(failure).to_contain_text(STUB_CHIP)
    assert page.evaluate("window.__pwned") is None
    assert page.locator("img[src=x]").count() == 0
    # finished without ever starting: "Not started" (not "Not started yet")
    expect(page.get_by_test_id("timer-total")).to_have_text("Not started")


# ---- plain HTTP (Phase 1 gate step 2 shape) --------------------------------------------------------


def test_pages_and_static_over_http(server, api_factory):
    import httpx

    with httpx.Client(base_url=server.url, follow_redirects=False) as anon:
        r = anon.get("/")
        assert r.status_code == 302 and r.headers["location"] == "/login?next=/"
        assert anon.get("/b/b_x").headers["location"] == "/login?next=/b/b_x"
        login = anon.get("/login")
        assert login.status_code == 200 and 'data-dev="1"' in login.text and 'data-zer0="0"' in login.text
        for asset, ctype in (("app.css", "text/css"), ("app.js", "javascript"), ("home.js", "javascript"),
                             ("build.js", "javascript"), ("login.js", "javascript")):
            a = anon.get(f"/static/{asset}")
            assert a.status_code == 200 and a.content and ctype in a.headers["content-type"], asset
        assert anon.get("/static/nope.js").status_code == 404
        assert anon.get("/api/builds").status_code == 401
    editor = api_factory(server.url, "gate@smalltech.in", "editor", "Gate")
    home = editor.get("/")
    assert home.status_code == 200 and 'data-testid="idea-form"' in home.text
    assert home.headers["cache-control"] == "no-store"
    assert 'data-testid="timeline"' in editor.get("/b/b_anything").text
