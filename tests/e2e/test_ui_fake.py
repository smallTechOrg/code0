"""Slice 1F gate (+ slice 3E: Phase 3 gate step 3) — headless-browser walks against live servers driven by
the fake CLI: port 8011 (Phases 1–2, ``CODE0_NOTIFIER=none``) and port 8014 (Phase 3: ``CODE0_NOTIFIER=zer0``
pointed at ``tests/fixtures/fake_zer0_notify.py``, own database ``code0_3e_e2e_test``, the retry's
``--resume`` answered by ``retry_success.jsonl``; the second build swaps the scenario's ``build.jsonl`` for
``build_partial_fail.jsonl``).

Slice 4G (Phase 4 gate step 3) adds port 8015: own database ``code0_4g_e2e_test``, ``fake_github.py`` as a
subprocess (``CODE0_GITHUB_TOKEN`` + ``CODE0_GITHUB_API_URL``), ``CODE0_CREDENTIALS_STORE=db`` with a fresh
``CODE0_CREDENTIALS_KEY``, and every worker started through ``worker_env_probe.py`` (B3: no DB env,
``CODE0_STORAGE=service``). The revision's build swaps the scenario's ``build.jsonl`` for
``streams/iterate_happy.jsonl`` (commits ``iterate-2: …``).

Server: ``python -m code0`` with ``CODE0_DEV_LOGIN=1``, its own database ``code0_1f_e2e_test``, a temp
``CODE0_DATA_DIR`` and ``FAKE_CLAUDE_SCENARIO`` = a temp copy of ``tests/fixtures/intake/e2e/`` plus a
``build.jsonl`` (the happy build stream with an ``ask_user`` "needs you" card spliced in before the
final manifest/commit — it copies and commits the ``mvp_fastapi`` fixture).

UI polish round 1 (spec/ui.md) adds, on the port-8011 server: a 375×800 and 1280×900 walk over every page
(no sideways scroll, ≥ 44 px primary controls, radio/checkbox rows that don't wrap), a keyboard-only
answer card, the tab-title prefix and Now line for every status, the HTML 404 page, the failure panel
order, contrast tokens and the focus ring via computed style, and the in-place builds list. Build states
for those are written straight into the database (``seed_build``); ``CODE0_UI_SHOTS_DIR`` saves
screenshots of each.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import sys
from pathlib import Path

import pytest
from playwright.sync_api import Page, expect, sync_playwright

from e2e_support import (
    TERMINAL_STATUSES,
    Api,
    FIXTURES,
    b3_violations,
    db_url,
    load_fake_notify,
    log_has_claude_call,
    notify_bodies,
    prepare_database,
    read_events,
    read_worker_probe,
    seed_iterate_parent,
    start_fake_exchange,
    start_fake_github,
    start_server,
    stop_server,
    wait_for,
    worker_probe_env,
    zip_has,
    zip_names,
)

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
        "CODE0_NOTIFIER": "none",  # Slack notifications off: the idea form explains why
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


def dev_login(page: Page, base: str, role: str, email: str, name: str, tenant: str = "") -> None:
    page.goto(base + "/")
    expect(page).to_have_url(base + "/")                       # Round 2 R1: signed-out "/" is the landing
    expect(page.get_by_test_id("landing")).to_be_visible()
    form = page.get_by_test_id("dev-login-form")
    expect(form).to_be_visible()
    page.get_by_test_id("dev-email").fill(email)
    page.get_by_test_id("dev-name").fill(name)
    page.get_by_test_id("dev-role").select_option(role)
    if tenant:      # Round 2 R2-F: the dev form's Team field (empty = the owner tenant)
        page.get_by_test_id("dev-tenant").fill(tenant)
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
    expect(page.get_by_test_id("signin-not-configured")).to_have_text(
        "Sign-in isn't set up on this code0 yet. Ask the code0 owner.")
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

    expect(page.get_by_test_id("idea-input")).to_have_attribute("aria-invalid", "true")
    expect(page.get_by_test_id("idea-hint")).to_have_text("At least 10 characters.")  # only while too short
    page.get_by_test_id("idea-input").fill(IDEA)
    expect(page.get_by_test_id("idea-hint")).to_be_hidden()
    expect(page.get_by_test_id("idea-counter")).to_be_hidden()      # only above 3,500 characters
    expect(page.get_by_test_id("scope")).to_contain_text("How much should code0 build?")
    expect(page.get_by_test_id("scope")).to_contain_text("A first working demo (recommended, ~20 min)")
    expect(page.get_by_test_id("start-build")).to_have_text("Start build")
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
    # M5: the suggested options start selected (multi: aria-pressed; single: role=radio aria-checked)
    expect(card.locator('[data-label="Meeting rooms"]')).to_have_attribute("aria-pressed", "true")
    expect(card.locator('[data-label="30-minute slots"]')).to_have_attribute("aria-checked", "true")
    expect(card.locator('[data-label="30-minute slots"]')).to_have_attribute("role", "radio")
    expect(card.locator('[role="radiogroup"]')).to_have_count(1)
    expect(card.locator('.badge')).to_have_count(0)                  # L2: no extra "Needs you" badge
    # un-ticking the only pick leaves a question unanswered: refused client-side, marked and focused
    card.locator('[data-testid="option-chip"][data-label="Meeting rooms"]').click()
    card.get_by_test_id("answer-submit").click()
    expect(card.get_by_test_id("answer-error")).to_contain_text("Pick an option or type your own")
    expect(card.locator('[role="group"]')).to_have_attribute("aria-invalid", "true")
    expect(card.get_by_test_id("question-error").first).to_have_text("Pick an option or type your own.")
    expect(card.locator('[data-label="Meeting rooms"]')).to_be_focused()
    card.locator('[data-testid="option-chip"][data-label="Meeting rooms"]').click()
    expect(card.get_by_test_id("question-error").first).to_be_hidden()
    card.locator('[data-testid="option-chip"][data-label="Desks"]').click()
    card.locator('[data-testid="option-chip"][data-label="Whole day"]').click()
    expect(card.locator('[data-label="30-minute slots"]')).to_have_attribute("aria-checked", "false")
    card.locator('[data-testid="option-chip"][data-label="30-minute slots"]').click()  # single-select swap
    expect(card.locator('[data-label="Whole day"]')).to_have_attribute("aria-checked", "false")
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
    # H8: plain titles — "Building part 1", "Tests passed (5)", "Saved progress: …"; no jargon labels
    expect(timeline_item(page, "subagent", "Building part 1")).to_be_attached(timeout=60_000)
    gate = timeline_item(page, "gate_pass", "Tests passed (")
    expect(gate.first).to_be_attached(timeout=60_000)
    expect(gate.first.locator(".t-title")).to_have_attribute("title", re.compile(r"^Check: .*pytest"))
    expect(timeline_item(page, "commit", "Saved progress").first).to_be_attached()
    for jargon in ("Gate passed", "Slice 1:", "Committed:", "Review:"):
        expect(page.get_by_test_id("timeline")).not_to_contain_text(jargon)

    # the in-build ask_user card
    bcard = page.locator('[data-testid="needs-you-card"][data-source="build"]')
    expect(bcard).to_contain_text("The build needs you", timeout=60_000)
    expect(bcard.get_by_test_id("card-context")).to_have_text("Need to know who can delete todos")
    expect(page.get_by_test_id("build-status")).to_have_text("Needs you")
    expect(page.get_by_test_id("now-line")).to_have_text("code0 is waiting for your answer below.")
    expect(page).to_have_title(re.compile(r"^\(!\) Needs you — RoomBook — code0$"))
    expect(timeline_item(page, "needs_you", "The build needs you")).to_be_visible()
    # the quiet manifest note is never shown (it may arrive later; checked again at the end)
    # paired rows fold: the "Waiting for your answer" status row is not shown beside needs_you
    expect(timeline_item(page, "status", "Waiting for your answer")).to_have_count(0)
    expect(page.get_by_test_id("cancel-build")).to_be_visible()
    bcard.locator('[data-testid="option-chip"][data-label="Only its creator"]').click()
    bcard.get_by_test_id("answer-submit").click()
    expect(timeline_item(page, "answered", "Only its creator")).to_be_visible(timeout=30_000)

    # demo verification boots the fixture MVP; then "Demo ready"
    expect(timeline_item(page, "demo_ready", "Demo ready")).to_be_attached(timeout=240_000)
    expect(page.get_by_test_id("build-status")).to_have_text("Demo ready", timeout=30_000)
    expect(page.get_by_test_id("cancel-build")).to_be_hidden()
    expect(page.get_by_test_id("timer-total")).to_have_text(re.compile(r"^\d+(s|m \d\ds|h \d\dm)$"))
    expect(page.get_by_test_id("timer-split")).to_be_hidden()     # M13: never paused → no split
    expect(page.get_by_test_id("now-line")).to_be_hidden()
    expect(page).to_have_title("✓ Demo ready — RoomBook — code0")
    expect(timeline_item(page, "note", "Run manifest written")).to_have_count(0)
    # H2: finished → the result first, the highlights collapsed under the code actions
    expect(page.get_by_test_id("highlights-toggle")).to_have_attribute("aria-expanded", "false")
    order = page.evaluate("""() => [...document.getElementById('build-root').children].filter(n => !n.hidden)
                                       .map(n => n.id)""")
    assert order.index("result") < order.index("living") < order.index("highlights") < order.index("brief"), order
    page.get_by_test_id("highlights-toggle").click()
    expect(timeline_item(page, "demo_ready", "Demo ready")).to_be_visible()
    expect(page.get_by_test_id("stage-time-spec")).to_have_text(re.compile(r"\d+s"))
    expect(page.get_by_test_id("stage-done")).to_have_attribute("data-state", "done")
    expect(page.get_by_test_id("stage-phase")).to_have_attribute("data-state", "done")  # slices ran
    expect(page.get_by_test_id("result-ok")).not_to_contain_text("CODE0_DONE")
    # M14: no clipboard → a read-only, preselected field with the link (never the URL as button text)
    page.evaluate("() => Object.defineProperty(navigator, 'clipboard', {value: undefined, configurable: true})")
    page.get_by_test_id("copy-demo-link").click()
    expect(page.get_by_test_id("copy-demo-link")).to_have_text("Copy link")
    fallback = page.get_by_test_id("copy-demo-url")
    expect(fallback).to_have_value(f"{server.demos_url}/apps/{build_id}/")  # Phase 5: the absolute demos URL
    expect(fallback).to_be_focused()
    expect(page.get_by_test_id("copy-demo-fallback")).to_contain_text("Copy it from here")
    assert fallback.evaluate("n => n.readOnly && n.selectionEnd - n.selectionStart === n.value.length")
    expect(page.get_by_test_id("qa-history")).to_contain_text("Only its creator")
    # "Build finished" + "Done" fold into one row
    expect(timeline_item(page, "done", "Build finished")).to_have_count(1)
    expect(timeline_item(page, "status", "Build finished")).to_have_count(0)
    # no duplicated rows after the stream closed/reconnected
    seqs = page.locator('[data-testid="timeline-item"]').evaluate_all("els => els.map(e => e.dataset.seq)")
    assert len(seqs) == len(set(seqs)) and seqs == sorted(seqs, key=int)
    # raw transcript never reaches the page
    assert "PRIVATE-NARRATION" not in page.content() and "SECRET-THINKING" not in page.content()

    # Phase 4: the result's code actions are real (no labelled stubs left); this server has no
    # GitHub connection, so the export button says why it is off
    living = page.get_by_test_id("living")
    expect(living.get_by_test_id("download-repo")).to_have_attribute("href", f"/api/builds/{build_id}/download.zip")
    expect(living).to_contain_text("Get the code")
    expect(living).to_contain_text("Ask for a change")
    expect(living.get_by_test_id("export-github")).to_have_count(0)  # L3: a muted line, not a disabled button
    expect(living.get_by_test_id("export-unavailable")).to_have_text("Connect GitHub for your team in Zer0 to export.")
    expect(living.get_by_test_id("iterate-input")).to_be_visible()
    expect(living.get_by_test_id("iterate-history")).to_contain_text(IDEA)
    expect(page.get_by_test_id("revision-label")).to_be_hidden()  # an original build: no revision line
    expect(page.locator(".chip-stub")).to_have_count(0)
    assert STUB_CHIP not in page.content()

    link = page.get_by_test_id("demo-link")
    expect(link).to_have_attribute("href", f"{server.demos_url}/apps/{build_id}/")  # Phase 5: demos origin
    with context.expect_page() as popup:
        link.click()
    demo = popup.value
    expect(demo.get_by_text("Fixture FastAPI MVP says hello")).to_be_visible(timeout=120_000)

    # home list now shows the finished build with its demo link
    page.goto(base + "/")
    row = page.locator(f'[data-testid="build-row"][data-id="{build_id}"]')
    expect(row.get_by_test_id("build-row-status")).to_have_text("Demo ready")
    expect(row).to_contain_text("RoomBook")
    expect(row.get_by_test_id("row-demo-link")).to_have_attribute("href", f"{server.demos_url}/apps/{build_id}/")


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
    expect(card.locator('[aria-pressed="true"], [aria-checked="true"]')).to_have_count(0)  # no preselection
    expect(page.get_by_test_id("cancel-build")).to_be_hidden()
    expect(page.get_by_test_id("now-line")).to_have_text("code0 is waiting for an editor to answer below.")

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


def test_home_cards_and_failure_panel_escape_server_text(server, context, api_factory):
    from sqlalchemy import create_engine, text

    page = context.new_page()
    dev_login(page, server.url, "editor", "stella@smalltech.in", "Stella")
    # Phase 4: the Claude account card is plain information (no stub); only admins get Settings
    account = page.get_by_test_id("claude-account")
    expect(account).to_be_visible()
    expect(account).to_contain_text("A code0 admin manages it.")
    expect(account).not_to_contain_text(STUB_CHIP)
    expect(page.get_by_test_id("stub-claude-account")).to_have_count(0)
    expect(page.get_by_test_id("stub-settings")).to_have_count(0)
    expect(page.get_by_test_id("settings-link")).to_have_count(0)
    expect(page.locator(".chip-stub")).to_have_count(0)
    # Phase 3: "Notify me in Slack" is real — with CODE0_NOTIFIER=none it is off, with the plain reason
    # (a real state, not a "Coming in a later phase" stub)
    expect(page.get_by_test_id("stub-slack")).to_have_count(0)
    expect(page.get_by_test_id("notify-slack")).to_be_disabled()
    expect(page.get_by_test_id("notify-slack")).not_to_be_checked()
    expect(page.get_by_test_id("notify-unavailable")).to_have_text(
        "Slack notifications aren't switched on for code0 yet")
    expect(page.get_by_test_id("notify-slack-label")).not_to_contain_text(STUB_CHIP)
    timeout = page.get_by_test_id("answer-timeout")
    expect(timeout.locator("option")).to_have_text(
        ["5 min", "15 min", "30 min (default)", "1 h", "2 h", "4 h", "8 h"])
    expect(timeout).to_have_value("")

    # a failed build (state set directly in the DB): reason, stage, output tail, hint history — all text
    editor = api_factory(server.url, "stella@smalltech.in", "editor", "Stella")
    build_id = editor.post("/api/builds", json={"idea": "a tiny quiz app for the team"}).json()["id"]
    assert editor.post(f"/api/builds/{build_id}/cancel").status_code == 200  # never reaches a worker
    evil = '<img src=x onerror="window.__pwned=1">'
    tail = "\n".join(f"line {i}" for i in range(1, 61)) + "\n" + evil
    hints = [{"hint": f"Try again {evil}", "by": None, "by_name": f"Mallory {evil}",
              "at": "2026-12-01T10:00:00+00:00", "failure_kind": "agent_blocked",
              "failure_reason": f"Stuck on {evil}"}]
    engine = create_engine(db_url(DB_NAME))
    with engine.begin() as conn:
        conn.execute(text("UPDATE builds SET status='failed', failure_kind='agent_blocked', "
                          "failure_reason=:r, output_tail=:t, stage='phase', retry_count=1, "
                          "hints=CAST(:h AS jsonb) WHERE id=:id"),
                     {"r": "The agent got stuck. " + evil, "t": tail, "h": json.dumps(hints), "id": build_id})
    engine.dispose()
    page.goto(f"{server.url}/b/{build_id}")
    failure = page.get_by_test_id("failure")
    expect(failure.get_by_test_id("failure-reason")).to_have_text("The agent got stuck. " + evil)
    # H11 — failure panel order: reason → what you can do → (collapsed) technical details
    expect(failure.locator("h2")).to_have_text("This build didn't finish")
    tech = failure.get_by_test_id("failure-tech")
    assert tech.evaluate("d => d.open") is False
    expect(failure.get_by_test_id("output-tail")).to_be_hidden()
    order = failure.evaluate("f => [...f.querySelectorAll('[data-testid]')].map(n => n.dataset.testid)")
    assert order.index("failure-reason") < order.index("failure-stage") < order.index("failure-actions") \
        < order.index("hint-retry") < order.index("failure-new-build") < order.index("failure-tech"), order
    expect(tech.locator("summary")).to_have_text("Technical details (last output)")
    tech.locator("summary").click()
    expect(failure.get_by_test_id("output-tail")).to_be_visible()
    expect(failure.get_by_test_id("output-tail")).to_contain_text(evil)
    tail_text = failure.get_by_test_id("output-tail").inner_text()
    assert "line 20" not in tail_text.split("\n") and "line 60" in tail_text  # ≤ 40 lines
    # the hint stub became the real form (editor, retries left); no partial demo without a gated commit
    expect(page.get_by_test_id("stub-hint-retry")).to_have_count(0)
    expect(failure.get_by_test_id("partial-demo")).to_have_count(0)
    expect(failure.get_by_test_id("hint-attempt")).to_have_text("Retry 2 of 3")
    expect(failure.get_by_test_id("hint-input")).to_be_visible()
    # client-side length check: nothing is sent
    failure.get_by_test_id("hint-input").fill("  x ")
    failure.get_by_test_id("hint-submit").click()
    expect(failure.get_by_test_id("hint-error")).to_have_text("Write a hint of 3 to 2000 characters.")
    # hint history: user text rendered as text
    entry = failure.get_by_test_id("hint-entry")
    expect(entry.get_by_test_id("hint-text")).to_have_text(f"Try again {evil}")
    expect(entry).to_contain_text(f"Mallory {evil}")
    expect(entry.get_by_test_id("hint-failure")).to_have_text(f"Failed: Stuck on {evil}")
    assert page.evaluate("window.__pwned") is None
    assert page.locator("img[src=x]").count() == 0
    # finished without ever starting: "Not started" (not "Not started yet")
    expect(page.get_by_test_id("timer-total")).to_have_text("Not started")
    expect(page.get_by_test_id("failure-stage")).to_have_text("It stopped while: building the app")
    # the build page's notification line explains notifications are off
    expect(page.get_by_test_id("notify-unavailable")).to_have_text(
        "Slack notifications aren't switched on for code0 yet")
    expect(page.get_by_test_id("notify-toggle")).to_have_count(0)
    expect(page.get_by_test_id("answer-timeout-info")).to_have_text("Decides after 30 min if nobody answers")

    # no repo.bundle → no Download / Export / Iterate section
    expect(page.get_by_test_id("living")).to_be_hidden()
    expect(page.get_by_test_id("download-repo")).to_have_count(0)

    # Phase 4: a revision of this build (row written directly): the revision line, the parent link and the
    # chat history — the change request rendered as text
    from sqlalchemy.orm import Session

    from code0.db.models import Build, new_build_id

    child_id = new_build_id()
    engine = create_engine(db_url(DB_NAME))
    with Session(engine) as db, db.begin():
        parent = db.get(Build, build_id)
        db.add(Build(id=child_id, tenant=parent.tenant, created_by=parent.created_by,
                     idea=f"Make it pink {evil}", scope=parent.scope, skip_intake=True, status="cancelled",
                     stage=parent.stage, title="Quiz", root_build_id=build_id, parent_build_id=build_id,
                     revision=2, change_request=f"Make it pink {evil}", origin="mcp"))
    engine.dispose()
    page.goto(f"{server.url}/b/{child_id}")
    expect(page.get_by_test_id("revision-label")).to_have_text("Revision 2 · ← Revision 1")   # M3
    expect(page.get_by_test_id("revision-parent-link")).to_have_attribute("href", f"/b/{build_id}")
    expect(page.get_by_test_id("revision-request")).to_have_text(f"“Make it pink {evil}”")
    expect(page.get_by_test_id("origin-slack")).to_have_text("Started from Slack")
    entry = page.locator('[data-testid="iterate-entry"][data-revision="2"]')
    expect(entry.get_by_test_id("iterate-entry-text")).to_have_text(f"Make it pink {evil}")
    expect(page.locator('[data-testid="iterate-entry"][data-revision="1"]')).to_contain_text(
        "a tiny quiz app for the team")
    expect(page.get_by_test_id("iterate-unavailable")).to_have_text("This build has no code to change yet")
    assert page.evaluate("window.__pwned") is None
    assert page.locator("img[src=x]").count() == 0
    page.goto(f"{server.url}/")
    row = page.locator(f'[data-testid="build-row"][data-id="{child_id}"]')
    expect(row.get_by_test_id("row-revision")).to_have_text("rev 2")
    expect(row.get_by_test_id("row-slack")).to_have_attribute("title", "Started from Slack")
    page.goto(f"{server.url}/b/{build_id}")

    # retries used up → the plain reason and no form
    engine = create_engine(db_url(DB_NAME))
    with engine.begin() as conn:
        conn.execute(text("UPDATE builds SET retry_count=3 WHERE id=:id"), {"id": build_id})
    engine.dispose()
    page.reload()
    expect(page.get_by_test_id("hint-retry-unavailable")).to_have_text(
        "This build has used its 3 retries — start a new build")
    expect(page.get_by_test_id("hint-input")).to_have_count(0)
    expect(page.get_by_test_id("hint-submit")).to_have_count(0)


# ---- plain HTTP (Phase 1 gate step 2 shape) --------------------------------------------------------


def test_pages_and_static_over_http(server, api_factory):
    import httpx

    with httpx.Client(base_url=server.url, follow_redirects=False) as anon:
        r = anon.get("/")
        assert r.status_code == 200 and 'data-testid="landing"' in r.text   # R1-L: no redirect
        assert 'data-testid="idea-form"' not in r.text and r.headers["cache-control"] == "no-store"
        assert anon.get("/b/b_x").headers["location"] == "/login?next=/b/b_x"
        login = anon.get("/login")
        assert login.status_code == 200 and 'data-dev="1"' in login.text and 'data-zer0="0"' in login.text
        assert anon.get("/settings").headers["location"] == "/login?next=/settings"
        for asset, ctype in (("app.css", "text/css"), ("app.js", "javascript"), ("home.js", "javascript"),
                             ("build.js", "javascript"), ("login.js", "javascript"),
                             ("settings.js", "javascript")):
            a = anon.get(f"/static/{asset}")
            assert a.status_code == 200 and a.content and ctype in a.headers["content-type"], asset
        assert anon.get("/static/nope.js").status_code == 404
        assert anon.get("/api/builds").status_code == 401
    editor = api_factory(server.url, "gate@smalltech.in", "editor", "Gate")
    home = editor.get("/")
    assert home.status_code == 200 and 'data-testid="idea-form"' in home.text
    assert re.search(r'src="/static/app\.js\?v=[0-9a-f]{10}"', home.text)   # L6: versioned assets
    assert 'data-answer-timeout-default="30"' in home.text  # Phase 3: the select's "(default)" choice
    assert home.headers["cache-control"] == "no-store"
    assert 'data-testid="timeline"' in editor.get("/b/b_anything").text
    # Phase 4: /settings is admins-only — others get the plain 403 page
    for role in ("editor", "viewer"):
        who = editor if role == "editor" else api_factory(server.url, "v-gate@smalltech.in", "viewer", "V")
        r = who.get("/settings")
        assert r.status_code == 403 and "Only code0 admins can change settings" in r.text
        assert 'data-testid="claude-login"' not in r.text
    admin = api_factory(server.url, "admin-gate@smalltech.in", "admin", "Adm")
    r = admin.get("/settings")
    assert r.status_code == 200 and 'data-testid="claude-login"' in r.text
    assert r.headers["cache-control"] == "no-store"
    for path in ("/", "/b/b_anything", "/settings", "/login"):
        assert STUB_CHIP not in admin.get(path).text, path


# ---- UI polish round 1 (L11): phone layout, keyboard answers, tab titles, Now line, 404, contrast -----
#
# The build states below are written straight into this server's database (like the failure test
# above): no worker runs them. A seeded running/waiting/paused build holds the tenant's slot, so each
# test cancels what it seeded before it ends. ``CODE0_UI_SHOTS_DIR=<dir>`` also saves a screenshot of
# every state at 375×800 and 1280×900 (a review aid; off by default).

SHOTS_DIR = os.environ.get("CODE0_UI_SHOTS_DIR")
POLLY = ("polly@smalltech.in", "Polly Polish")
SEEDED: list[str] = []

STORY = [  # (seconds ago, kind, title, detail) — what a real build's highlights look like
    (1500, "status", "Asking a few questions about the idea", {"status": "intake"}),
    (1380, "status", "Queued", {"status": "queued"}),
    (1370, "status", "Building", {"status": "running"}),
    (1369, "stage", "Build started", {"stage": "build_started"}),
    (1360, "stage", "Writing the spec", {"stage": "spec"}),
    (1200, "stage", "Spec written", {"stage": "spec", "milestone": "spec_written"}),
    (1190, "stage", "Building the skeleton", {"stage": "scaffold"}),
    (1000, "gate_pass", "Tests passed (5)", {"passed": 5, "command": "uv run pytest -q"}),
    (990, "commit", "Saved progress: FastAPI + SQLite skeleton",
     {"sha": "abc1234", "subject": "scaffold: FastAPI + SQLite skeleton"}),
    (989, "stage", "Skeleton built", {"stage": "scaffold", "milestone": "skeleton_built"}),
    (980, "stage", "Building phase 1", {"stage": "phase", "phase": 1}),
    (970, "subagent", "Building part 1: rooms list and booking form", {"agent": "code-generator", "slice": 1}),
    (600, "gate_fail", "Tests failed (2 of 14) — code0 is fixing them",
     {"failed": 2, "passed": 12, "command": "uv run pytest -q"}),
    (500, "gate_pass", "Tests passed (14)", {"passed": 14, "command": "uv run pytest -q"}),
    (450, "note", "Run manifest written", {"milestone": "manifest"}),
]
QUESTION = {"id": "q1", "text": "Who may cancel a booking?", "multi": False,
            "options": [{"label": "Anyone", "description": "simplest", "default": True},
                        {"label": "Only its creator", "description": "needs names", "default": False}]}


def _engine():
    from sqlalchemy import create_engine

    return create_engine(db_url(DB_NAME))


def seed_build(status: str, *, title: str = "Room booking", story=STORY, last_event_ago: int | None = 12,
               cards: tuple = (), **fields) -> str:
    """A build row + highlights + cards in ``status``, created by Polly (signed in once via the API)."""
    from datetime import timedelta

    from sqlalchemy import select
    from sqlalchemy.orm import Session

    from code0.db.models import Build, Event, QuestionCard, User, new_build_id, utcnow

    now = utcnow()
    engine = _engine()
    with Session(engine) as db, db.begin():
        user = db.execute(select(User).where(User.sub == f"dev:{POLLY[0]}")).scalar_one()
        bid = new_build_id()
        values = dict(id=bid, tenant=user.tenant, created_by=user.id, root_build_id=bid,
                      idea="A booking page for our meeting rooms with a weekly calendar view",
                      scope="phase1", skip_intake=True, status=status, stage="phase", title=title,
                      brief="A simple booking page: pick a room, a day and a slot.\nNo login: names only.",
                      assumptions=["Rooms are seeded with three sample rooms"],
                      created_at=now - timedelta(seconds=1600), queued_at=now - timedelta(seconds=1380),
                      started_at=now - timedelta(seconds=1370), heartbeat_at=now)
        values.update(fields)
        db.add(Build(**values))
        db.flush()
        rows = list(story)
        if last_event_ago is not None:
            rows.append((last_event_ago, "progress", "3 of 5 steps done",
                         {"done": 3, "total": 5, "current": "Checking the booking rules"}))
        for seq, (ago, kind, ev_title, detail) in enumerate(rows, start=1):
            db.add(Event(build_id=bid, seq=seq, kind=kind, title=ev_title, detail=detail,
                         created_at=now - timedelta(seconds=ago)))
        db.get(Build, bid).last_seq = len(rows)
        for card in cards:
            db.add(QuestionCard(build_id=bid, deadline_at=now + timedelta(minutes=30), **card))
    engine.dispose()
    SEEDED.append(bid)
    return bid


def cancel_seeded() -> None:
    from sqlalchemy import text

    if not SEEDED:
        return
    engine = _engine()
    with engine.begin() as conn:
        conn.execute(text("UPDATE builds SET status='cancelled', finished_at=now() "
                          "WHERE id = ANY(:ids) AND status NOT IN ('succeeded','failed','cancelled')"),
                     {"ids": list(SEEDED)})
        conn.execute(text("UPDATE question_cards SET status='cancelled' WHERE build_id = ANY(:ids) "
                          "AND status='pending'"), {"ids": list(SEEDED)})
    engine.dispose()
    SEEDED.clear()


def page_for(browser, server, role: str, email: str, name: str, viewport: dict) -> Page:
    ctx = browser.new_context(viewport=viewport)
    ctx.set_default_timeout(20_000)
    page = ctx.new_page()
    dev_login(page, server.url, role, email, name)
    return page


def shot(page: Page, name: str) -> None:
    if SHOTS_DIR:
        Path(SHOTS_DIR).mkdir(parents=True, exist_ok=True)
        page.wait_for_timeout(300)
        page.screenshot(path=str(Path(SHOTS_DIR) / f"{name}.png"), full_page=True)


@pytest.fixture
def polly(server, api_factory):
    api = api_factory(server.url, POLLY[0], "editor", POLLY[1])   # creates the user row the seeds use
    yield api
    cancel_seeded()


def seed_states() -> dict[str, str]:
    """Every build-page state the review looks at: running, waiting with a card, failed, succeeded."""
    from datetime import timedelta

    from code0.db.models import utcnow

    now = utcnow()
    tail = "\n".join(f"collected test {i}" for i in range(1, 30)) + "\nFAILED tests/test_rooms.py::test_overlap"
    return {
        "running": seed_build("running", title="Room booking"),
        "waiting": seed_build("waiting", title="Desk planner", cards=(
            {"source": "build", "context": "Bookings can overlap when two people book at once.",
             "questions": [QUESTION]},)),
        "failed": seed_build("failed", title="Team quiz", finished_at=now - timedelta(seconds=60),
                             failure_kind="agent_blocked", output_tail=tail,
                             failure_reason="The build agent got stuck: the booking rules contradict each other."),
        "succeeded": seed_build("succeeded", title="Lunch orders", finished_at=now - timedelta(seconds=30),
                                demo_status="ready", stage="done",
                                result_summary="A lunch order page: pick a dish, see today's list."),
    }


PRIMARY = (".btn:not(.btn-small), textarea, select, input[type=text], input[type=email], input[type=password], "
           "input:not([type]), .radio, .check, .back-link, details > summary, .disclosure-btn, .chip, "
           ".filter span, .pill-btn, .logo, .build-link")

LAYOUT_PROBE = """(sel) => {
  const visible = (n) => { const r = n.getBoundingClientRect(); const s = getComputedStyle(n);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden'; };
  const small = [...document.querySelectorAll(sel)].filter(visible)
    .map(n => ({what: (n.dataset.testid || n.className || n.tagName) + ' ' + (n.textContent || '').trim().slice(0, 30),
                h: n.getBoundingClientRect().height}))
    .filter(x => x.h < 43.5);
  const smallButtons = [...document.querySelectorAll('.btn-small')].filter(visible)
    .map(n => n.getBoundingClientRect().height).filter(h => h < 35.5);
  const wrapped = [...document.querySelectorAll('.check, .radio')].filter(visible).filter(row => {
    const box = row.querySelector('input'); const text = row.querySelector('span');
    if (!box || !text) return true;
    const b = box.getBoundingClientRect(), t = text.getBoundingClientRect();
    return Math.abs(t.top - row.getBoundingClientRect().top) > 14 || t.left < b.right;
  }).map(r => r.textContent.trim().slice(0, 40));
  return {scrollWidth: document.documentElement.scrollWidth, innerWidth: window.innerWidth,
          small, smallButtons, wrapped};
}"""


def assert_phone_layout(page: Page, what: str) -> None:
    res = page.evaluate(LAYOUT_PROBE, PRIMARY)
    assert res["scrollWidth"] <= res["innerWidth"], (what, res["scrollWidth"], res["innerWidth"])
    assert res["small"] == [], (what, res["small"])
    assert res["smallButtons"] == [], (what, res["smallButtons"])
    assert res["wrapped"] == [], (what, res["wrapped"])


def assert_topbar_one_row(page: Page, what: str) -> None:
    """Round 2 (9): the top bar never wraps to a second row (on a phone the user name is hidden)."""
    expect(page.get_by_test_id("sign-out")).to_be_visible()
    boxes = page.evaluate("""() => [...document.getElementById('topbar').children]
      .map(n => n.getBoundingClientRect()).filter(r => r.width > 0 && r.height > 0)
      .map(r => [r.top, r.bottom, r.left, r.right])""")
    # one row: every visible item overlaps every other vertically
    assert max(b[0] for b in boxes) < min(b[1] for b in boxes), (what, boxes)
    if page.viewport_size["width"] < 600:
        expect(page.get_by_test_id("current-user")).to_be_hidden()
    else:
        expect(page.get_by_test_id("current-user")).to_be_visible()


def assert_visual_home(page: Page, never_started: str, needs_you: str) -> None:
    """Round 2 (9): no "· 0s" for a build that never started; the needs-you dot is the badge's amber."""
    never = page.locator(f'[data-testid="build-row"][data-id="{never_started}"]')
    expect(never.get_by_test_id("row-elapsed")).to_have_text("")
    for text in page.get_by_test_id("row-elapsed").all_text_contents():
        assert text != " · 0s", text
    row = page.locator(f'[data-testid="build-row"][data-id="{needs_you}"]')
    dot = row.get_by_test_id("needs-you-dot")
    expect(dot).to_be_visible()
    badge = row.get_by_test_id("build-row-status")
    expect(badge).to_have_text("Needs you")
    r, g, b = (int(x) for x in re.findall(r"\d+", dot.evaluate("n => getComputedStyle(n).backgroundColor"))[:3])
    assert r > g > b and 0.45 <= g / r <= 0.75 and r >= 150, ("not amber", r, g, b)   # amber, not red (#b3261e)


def assert_rail_note_not_cut(page: Page) -> None:
    """Round 2 (9): the Building step's note ("3 of 5 steps done") wraps instead of being cut."""
    note = page.get_by_test_id("stage-phase").locator(".rail-note")
    expect(note).to_have_text("3 of 5 steps done")
    cut = note.evaluate("n => n.scrollWidth > n.clientWidth + 1 || getComputedStyle(n).whiteSpace === 'nowrap'")
    assert cut is False


def assert_timeline_top_fades(page: Page) -> None:
    """Round 2 (9): the inner-scrolling timeline fades its top edge once scrolled (no half-cut row)."""
    timeline = page.get_by_test_id("timeline")
    overflow = timeline.evaluate("n => n.scrollHeight > n.clientHeight + 2")
    assert overflow, "the seeded running build should overflow 60vh at 1280×900"
    expect(timeline).to_have_class(re.compile(r"\bscrolled\b"))          # auto-scrolled to the newest
    assert timeline.evaluate("n => getComputedStyle(n).maskImage || getComputedStyle(n).webkitMaskImage") \
        not in ("", "none")
    timeline.evaluate("n => { n.scrollTop = 0; n.dispatchEvent(new Event('scroll')); }")
    expect(timeline).not_to_have_class(re.compile(r"\bscrolled\b"))
    timeline.evaluate("n => { n.scrollTop = n.scrollHeight; n.dispatchEvent(new Event('scroll')); }")
    expect(timeline).to_have_class(re.compile(r"\bscrolled\b"))


@pytest.mark.parametrize("viewport", [{"width": 375, "height": 800}, {"width": 1280, "height": 900}],
                         ids=["phone", "desktop"])
def test_every_page_fits_the_viewport(server, browser, polly, viewport):
    """L11/H5/H10/M1: no sideways scroll, ≥ 44 px primary controls, radio/checkbox rows that don't wrap."""
    phone = viewport["width"] < 600
    tag = "375" if phone else "1280"
    states = seed_states()
    never = seed_build("cancelled", title="Never started", started_at=None, queued_at=None, story=STORY[:1],
                       last_event_ago=None, finished_at=None)
    page = page_for(browser, server, "editor", POLLY[0], POLLY[1], viewport)
    try:
        expect(page.get_by_test_id("build-row").first).to_be_visible()
        assert_visual_home(page, never, states["waiting"])
        assert_topbar_one_row(page, "home")
        if phone:
            # M8: with builds in the list the form hides behind "+ New build"
            expect(page.get_by_test_id("idea-form")).to_be_hidden()
            assert_phone_layout(page, "home (form collapsed)")
            shot(page, f"home-{tag}")
            page.get_by_test_id("new-build-toggle").click()
            expect(page.get_by_test_id("idea-form")).to_be_visible()
            expect(page.get_by_test_id("idea-input")).to_be_focused()
        else:
            shot(page, f"home-{tag}")
        assert_phone_layout(page, "home")
        expect(page.get_by_test_id("needs-you-strip")).to_contain_text("Desk planner is waiting for your answer")
        for state, bid in states.items():
            page.goto(f"{server.url}/b/{bid}")
            expect(page.get_by_test_id("build-status")).to_be_visible()
            expect(page.get_by_test_id("timeline-item").first).to_be_attached()
            if state == "waiting":
                expect(page.get_by_test_id("needs-you-card")).to_be_visible()
            if phone:
                expect(page.get_by_test_id("rail-summary")).to_be_visible()   # M1: the compact rail
                expect(page.get_by_test_id("stage-phase").locator(".rail-label")).to_have_css("position", "absolute")
            else:
                expect(page.get_by_test_id("rail-summary")).to_be_hidden()
            assert_phone_layout(page, state)
            assert_topbar_one_row(page, state)
            if state == "running" and not phone:
                assert_rail_note_not_cut(page)
                assert_timeline_top_fades(page)
            shot(page, f"build-{state}-{tag}")
        if phone:
            # H1: title → "[Building] 18m 20s" on one line → meta
            page.goto(f"{server.url}/b/{states['running']}")
            expect(page.get_by_test_id("build-head")).to_be_visible()      # #build-root shown before measuring
            expect(page.get_by_test_id("timer-total")).to_be_visible()
            title = page.get_by_test_id("build-title").bounding_box()
            badge = page.get_by_test_id("build-status").bounding_box()
            timer = page.get_by_test_id("timer-total").bounding_box()
            meta = page.get_by_test_id("build-meta").bounding_box()
            assert title["y"] < badge["y"] < meta["y"], (title, badge, meta)
            assert abs((badge["y"] + badge["height"] / 2) - (timer["y"] + timer["height"] / 2)) < 12
            assert badge["y"] < title["y"] + title["height"] + 60
            expect(page.get_by_test_id("rail-summary")).to_have_text(re.compile(r"^Step 5 of 7 · Building · \d"))
            # H7: on a phone the newest 8 highlights show + "Show all N highlights"
            more = page.get_by_test_id("timeline-more")
            expect(more).to_have_text(re.compile(r"^Show all \d+ highlights$"))
            expect(page.locator('[data-testid="timeline-item"]:visible')).to_have_count(8)
            more.click()
            expect(more).to_have_text("Show only the latest 8")
            assert page.locator('[data-testid="timeline-item"]:visible').count() > 8
            assert_phone_layout(page, "running, all highlights")
        page.goto(f"{server.url}/settings")      # an editor: the 403 page
        assert_phone_layout(page, "forbidden")
        shot(page, f"forbidden-{tag}")
        page.goto(f"{server.url}/no-such-page")
        expect(page.get_by_test_id("not-found-page")).to_be_visible()
        assert_phone_layout(page, "404")
        shot(page, f"notfound-{tag}")
    finally:
        page.context.close()
    # round 2 (10): a viewer on a build page (no Cancel, no answer controls, the "View only" badge)
    viewer = page_for(browser, server, "viewer", "vic-ui@smalltech.in", "Vic Viewer", viewport)
    try:
        for state in ("running", "waiting"):
            viewer.goto(f"{server.url}/b/{states[state]}")
            expect(viewer.get_by_test_id("view-only")).to_be_visible()
            expect(viewer.get_by_test_id("timeline-item").first).to_be_attached()
            expect(viewer.get_by_test_id("cancel-build")).to_be_hidden()
            if state == "waiting":
                expect(viewer.get_by_test_id("now-text")).to_have_text(
                    "code0 is waiting for an editor to answer below.")
            assert_phone_layout(viewer, f"viewer {state}")
            assert_topbar_one_row(viewer, f"viewer {state}")
            shot(viewer, f"build-{state}-viewer-{tag}")
    finally:
        viewer.context.close()
    # settings (admin) and sign-in
    admin = page_for(browser, server, "admin", "ada-ui@smalltech.in", "Ada Admin", viewport)
    try:
        admin.goto(f"{server.url}/settings")
        expect(admin.get_by_test_id("claude-login-source")).to_be_visible()
        assert_phone_layout(admin, "settings")
        assert_topbar_one_row(admin, "settings")
        # round 2 (9): env store — no save form, no Remove, and no empty ruled row under "Test login"
        expect(admin.get_by_test_id("claude-token-form")).to_be_hidden()
        current = admin.get_by_test_id("claude-current")
        expect(current).to_be_visible()
        expect(current).to_have_css("border-bottom-width", "0px")
        shot(admin, f"settings-{tag}")
        admin.get_by_test_id("sign-out").click()
        expect(admin.get_by_test_id("dev-login-form")).to_be_visible()
        assert_phone_layout(admin, "login")
        shot(admin, f"login-{tag}")
    finally:
        admin.context.close()


def test_keyboard_only_answer_card(server, browser, api_factory):
    """L11/M4: Tab between questions, arrows inside a single-select group, Enter to send."""
    editor = api_factory(server.url, "kim@smalltech.in", "editor", "Kim Keys")
    build_id = editor.post("/api/builds", json={"idea": "a booking page for the meeting rooms"}).json()["id"]
    page = page_for(browser, server, "editor", "kim@smalltech.in", "Kim Keys", {"width": 1280, "height": 900})
    try:
        page.goto(f"{server.url}/b/{build_id}")
        card = page.get_by_test_id("needs-you-card")
        expect(card).to_contain_text("Round 1 of the questions", timeout=30_000)
        card.locator(".needs-title").focus()

        def focused() -> dict:
            return page.evaluate("() => ({label: document.activeElement.dataset.label || null, "
                                 "testid: document.activeElement.dataset.testid || null, "
                                 "role: document.activeElement.getAttribute('role')})")

        page.keyboard.press("Tab")
        assert focused()["label"] == "Meeting rooms"           # multi-select: every chip is a tab stop
        page.keyboard.press("Tab")
        assert focused()["label"] == "Desks"
        page.keyboard.press("Enter")
        expect(card.locator('[data-label="Desks"]')).to_have_attribute("aria-pressed", "true")
        page.keyboard.press("Tab")
        assert focused()["label"] == "Equipment"
        page.keyboard.press("Tab")
        assert focused()["testid"] == "answer-other"
        page.keyboard.press("Tab")                               # single-select: ONE tab stop, the checked one
        assert focused() == {"label": "30-minute slots", "testid": "option-chip", "role": "radio"}
        page.keyboard.press("ArrowRight")
        assert focused()["label"] == "Free start and end"
        expect(card.locator('[data-label="Free start and end"]')).to_have_attribute("aria-checked", "true")
        page.keyboard.press("ArrowRight")
        page.keyboard.press("ArrowRight")                        # wraps around to the first
        assert focused()["label"] == "30-minute slots"
        page.keyboard.press("ArrowLeft")
        assert focused()["label"] == "Whole day"
        expect(card.locator('[data-label="30-minute slots"]')).to_have_attribute("aria-checked", "false")
        tabindexes = card.locator('[role="radio"]').evaluate_all("els => els.map(e => e.tabIndex)")
        assert sorted(tabindexes) == [-1, -1, 0]
        page.keyboard.press("Tab")
        assert focused()["testid"] == "answer-other"
        page.keyboard.press("Tab")
        assert focused()["testid"] == "answer-submit"
        page.keyboard.press("Enter")
        expect(card.get_by_test_id("answer-sent")).to_be_visible()

        def answered():
            cards = editor.get(f"/api/builds/{build_id}").json()["cards"]
            return next((c for c in cards if c["round"] == 1 and c["status"] == "answered"), None)

        got = wait_for(answered, timeout=20, what="round 1 answered")
        by_q = {a["question_id"]: sorted(a["selected"]) for a in got["answers"]}
        assert by_q == {"q1": ["Desks", "Meeting rooms"], "q2": ["Whole day"]}, by_q
        # M12: focus moved on — to the next card's heading or the build title
        expect(page.locator(":focus")).to_have_attribute("tabindex", "-1")
    finally:
        page.context.close()
        editor.post(f"/api/builds/{build_id}/cancel")


def test_tab_titles_and_now_line_per_status(server, browser, polly):
    """H3 + H4: the Now line's sentence and the tab-title prefix for every status."""
    from datetime import timedelta

    from code0.db.models import utcnow

    now = utcnow()
    cases = []
    run = seed_build("running", title="Room booking")
    cases.append((run, "running", r"^Room booking — code0$",
                  r"^Working on: Checking the booking rules \(3 of 5 steps done\)\. Nothing needed from you — you can close this page and come "
                  r"back later\.$"))
    stale = seed_build("running", title="Quiet one", last_event_ago=None, heartbeat_at=now)
    cases.append((stale, "running", r"^Quiet one — code0$",
                  r"^No news for \d+ min — code0 is still working \(long steps like running tests can be quiet\)\.$"))
    wait = seed_build("waiting", title="Desk planner", cards=(
        {"source": "build", "context": "Need a rule", "questions": [QUESTION]},))
    cases.append((wait, "waiting", r"^\(!\) Needs you — Desk planner — code0$",
                  r"^code0 is waiting for your answer below\.$"))
    paused = seed_build("paused", title="Paused one", paused_until=now + timedelta(hours=2))
    cases.append((paused, "paused", r"^⏸ Paused — Paused one — code0$",
                  r"^Claude's usage limit was reached\. code0 carries on by itself at about .*\d:\d\d.* — "
                  r"nothing to do\.$"))
    queued = seed_build("queued", title="Next one", started_at=None, story=STORY[:2], last_event_ago=None)
    cases.append((queued, "queued", r"^Next one — code0$",
                  r"^Waiting for a free slot — yours is next\. It starts automatically\.$"))
    intake = seed_build("intake", title=None, started_at=None, story=STORY[:1], last_event_ago=None, cards=(
        {"source": "intake", "round": 1, "ack": "Let's pin it down.", "questions": [QUESTION]},))
    cases.append((intake, "intake", r"^\(!\) Needs you — New idea — code0$",
                  r"^code0 is waiting for your answer below\.$"))
    failed = seed_build("failed", title="Broken one", finished_at=now, failure_reason="It got stuck.")
    cases.append((failed, "failed", r"^✗ Failed — Broken one — code0$", None))
    done = seed_build("succeeded", title="Done one", finished_at=now, demo_status="ready", stage="done")
    cases.append((done, "succeeded", r"^✓ Demo ready — Done one — code0$", None))

    page = page_for(browser, server, "editor", POLLY[0], POLLY[1], {"width": 1280, "height": 900})
    try:
        expect(page).to_have_title(re.compile(r"^\(2\) code0$"))   # two builds need someone
        icon = page.locator('link[rel="icon"]')
        expect(icon).to_have_attribute("data-tone", "amber")
        for bid, status, title, now_line in cases:
            page.goto(f"{server.url}/b/{bid}")
            expect(page.get_by_test_id("build-status")).to_be_visible()
            expect(page).to_have_title(re.compile(title))
            line = page.get_by_test_id("now-line")
            if now_line is None:
                expect(line).to_be_hidden()
            else:
                expect(line).to_be_visible()
                expect(line).to_have_attribute("data-status", status)
                expect(page.get_by_test_id("now-text")).to_have_text(re.compile(now_line))
                # round 2 (3): the visible sentence is not a live region; the sr-only announcer is,
                # and it stays empty on load (the page is not a change)
                expect(page.get_by_test_id("now-text")).not_to_have_attribute("role", "status")
                expect(page.get_by_test_id("now-announcer")).to_have_attribute("role", "status")
                expect(page.get_by_test_id("now-announcer")).to_have_text("")
        page.goto(f"{server.url}/b/{run}")
        expect(page.get_by_test_id("now-updated")).to_have_text(re.compile(r"^ Updated (\d+s ago|just now)\.$"))
        expect(page.locator('link[rel="icon"]')).to_have_attribute("data-tone", "base")
        page.goto(f"{server.url}/b/{failed}")
        expect(page.locator('link[rel="icon"]')).to_have_attribute("data-tone", "red")
    finally:
        page.context.close()


def test_now_line_announces_only_when_its_tone_changes(server, browser, polly):
    """Round 2 (3): a screen reader hears the Now line once per tone/status change — not every progress
    step, not every minute of "No news for N min"."""
    bid = seed_build("running", title="Quiet later")
    ctx = browser.new_context(viewport={"width": 1280, "height": 900})
    ctx.set_default_timeout(20_000)
    page = ctx.new_page()
    try:
        dev_login(page, server.url, "editor", POLLY[0], POLLY[1])
        page.clock.install()
        page.goto(f"{server.url}/b/{bid}")
        text, announcer = page.get_by_test_id("now-text"), page.get_by_test_id("now-announcer")
        expect(text).to_have_text(re.compile(r"^Working on: Checking the booking rules"))
        page.clock.run_for(5_000)                       # ticks re-render the same sentence: silent
        expect(announcer).to_have_text("")
        page.clock.run_for(200_000)                     # > 3 min without news → the tone changes once
        expect(text).to_have_text(re.compile(r"^No news for 3 min — "))
        expect(announcer).to_have_text(re.compile(r"^No news for 3 min — code0 is still working"))
        page.clock.run_for(130_000)                     # the minute count moves on: shown, not announced
        expect(text).to_have_text(re.compile(r"^No news for 5 min — "))
        expect(announcer).to_have_text(re.compile(r"^No news for 3 min — "))
    finally:
        ctx.close()


def test_not_found_html_page(server, context, api_factory):
    """M11: an unknown page is a styled HTML 404 with a way home; /api keeps its JSON envelope."""
    page = context.new_page()
    resp = page.goto(f"{server.url}/this/does/not/exist")
    assert resp.status == 404
    expect(page.get_by_test_id("not-found-page")).to_contain_text("This page doesn't exist")
    expect(page).to_have_title("Page not found — code0")
    page.get_by_test_id("not-found-home").click()
    expect(page).to_have_url(server.url + "/")               # signed out → home is the landing page
    expect(page.get_by_test_id("landing-hero")).to_be_visible()
    api = api_factory(server.url, "nf@smalltech.in", "viewer", "NF")
    r = api.get("/api/nope", headers={"Accept": "text/html"})
    assert r.status_code == 404 and r.json()["error"]["code"] == "not_found"


def _contrast_js() -> str:
    return """([fg, bg]) => {
      const rgb = (s) => s.match(/\\d+(\\.\\d+)?/g).slice(0, 3).map(Number);
      const lum = (c) => { const [r, g, b] = c.map(v => { v /= 255;
        return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4); });
        return 0.2126 * r + 0.7152 * g + 0.0722 * b; };
      const a = lum(rgb(fg)), b = lum(rgb(bg));
      return (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05);
    }"""


def test_contrast_tokens_and_focus_ring(server, browser, polly):
    """H9: green badges ≥ 4.5:1, field borders ≥ 3:1, a visible 2px accent focus ring; M2: only the dot pulses."""
    done = seed_build("succeeded", title="Contrast check", finished_at=None, demo_status="ready", stage="done")
    run = seed_build("running", title="Pulse check")
    page = page_for(browser, server, "editor", POLLY[0], POLLY[1], {"width": 1280, "height": 900})
    try:
        badge = page.locator(f'[data-testid="build-row"][data-id="{done}"] [data-testid="build-row-status"]')
        expect(badge).to_have_text("Demo ready")
        colours = badge.evaluate("n => [getComputedStyle(n).color, getComputedStyle(n).backgroundColor]")
        assert page.evaluate(_contrast_js(), colours) >= 4.5, colours
        field = page.get_by_test_id("idea-input")
        border = field.evaluate("n => [getComputedStyle(n).borderTopColor, getComputedStyle(n).backgroundColor]")
        assert page.evaluate(_contrast_js(), border) >= 3.0, border
        page.get_by_test_id("idea-input").focus()
        page.keyboard.press("Tab")                               # keyboard focus → :focus-visible
        ring = page.evaluate("() => { const s = getComputedStyle(document.activeElement); "
                             "return [s.outlineStyle, s.outlineWidth, s.outlineColor, s.outlineOffset]; }")
        assert ring[0] == "solid" and ring[1] == "2px" and ring[3] == "2px", ring
        page_bg = page.evaluate("() => getComputedStyle(document.documentElement).backgroundColor")
        assert page.evaluate(_contrast_js(), [ring[2], page_bg]) >= 3.0, (ring, page_bg)
        page.goto(f"{server.url}/b/{run}")
        current = page.locator('[data-testid="stage-phase"]')
        expect(current).to_have_attribute("data-state", "current")
        assert current.evaluate("n => getComputedStyle(n).animationName") in ("", "none")  # the box doesn't fade
        dot = current.locator(".rail-label").evaluate("n => getComputedStyle(n, '::before').animationName")
        assert dot == "pulse", dot
    finally:
        page.context.close()
    # prefers-reduced-motion: no pulse at all
    ctx = browser.new_context(viewport={"width": 1280, "height": 900}, reduced_motion="reduce")
    try:
        page = ctx.new_page()
        dev_login(page, server.url, "editor", POLLY[0], POLLY[1])
        page.goto(f"{server.url}/b/{run}")
        dot = page.locator('[data-testid="stage-phase"] .rail-label').evaluate(
            "n => getComputedStyle(n, '::before').animationName")
        assert dot in ("", "none"), dot
    finally:
        ctx.close()


def test_home_patches_rows_in_place_and_announces_changes(server, browser, polly):
    """H6: the 5 s poll keeps unchanged rows (same DOM node, focus kept); only changes are announced."""
    from sqlalchemy import text

    bid = seed_build("running", title="Steady one")
    page = page_for(browser, server, "editor", POLLY[0], POLLY[1], {"width": 1280, "height": 900})
    try:
        row = page.locator(f'[data-testid="build-row"][data-id="{bid}"]')
        expect(row).to_be_visible()
        expect(page.get_by_test_id("builds-list")).not_to_have_attribute("aria-live", re.compile(".*"))
        row.evaluate("n => { n.dataset.marker = 'same-node'; }")
        row.get_by_test_id("build-link").focus()
        page.wait_for_timeout(5500)                              # one poll later
        expect(row).to_have_attribute("data-marker", "same-node")
        expect(row.get_by_test_id("build-link")).to_be_focused()
        expect(page.get_by_test_id("builds-announcer")).to_have_text("")
        engine = _engine()
        with engine.begin() as conn:
            conn.execute(text("UPDATE builds SET status='failed', finished_at=now(), failure_reason='x' "
                              "WHERE id=:id"), {"id": bid})
        engine.dispose()
        expect(page.get_by_test_id("builds-announcer")).to_have_text("‘Steady one’ failed.", timeout=15_000)
        expect(row.get_by_test_id("build-row-status")).to_have_text("Failed")
        # filters: Mine / Needs me
        page.get_by_test_id("filter-needs").check()
        expect(page.locator(f'[data-testid="build-row"][data-id="{bid}"]')).to_have_count(0)
        page.get_by_test_id("filter-mine").check()
        expect(page.locator(f'[data-testid="build-row"][data-id="{bid}"]')).to_have_count(1)
    finally:
        page.context.close()


# ---- Phase 5 (5B, B1 regression): a demo page can never act with the visitor's code0 session --------


def test_spy_demo_cannot_use_the_code0_session(server, context, api_factory, tmp_path):
    """A signed-in visitor opens the ``mvp_spy`` demo through its BuildSummary ``demo_url``: the page
    runs on the demos origin, its credentialed fetch of code0's ``/api/me`` fails (the origin guard
    refuses it, and CORS hides the answer), its same-origin ``/api/me`` is the demos app's 404, and the
    document carries the sandbox CSP."""
    from urllib.parse import urlsplit

    email = "spy-visitor@smalltech.in"
    page = context.new_page()
    dev_login(page, server.url, "editor", email, "Visitor")
    seeded = seed_iterate_parent(db_url(DB_NAME), server.data_dir, email, tmp_path / "spy",
                                 fixture="mvp_spy", title="Spy MVP", idea="a page that spies")
    build_id = seeded["build_id"]
    api = api_factory(server.url, email, "editor", "Visitor")
    demo_url = api.get(f"/api/builds/{build_id}").json()["demo_url"]
    assert demo_url == f"{server.demos_url}/apps/{build_id}/"
    code0_origin = server.url
    assert urlsplit(demo_url).netloc != urlsplit(code0_origin).netloc

    # the build page's "Open demo" points at the demos origin
    page.goto(f"{server.url}/b/{build_id}")
    expect(page.get_by_test_id("demo-link")).to_have_attribute("href", demo_url)

    # open the demo (same browser context: the code0 session cookie is in the jar)
    assert any(c["name"] == "code0_session" for c in context.cookies())
    demo = context.new_page()
    target = f"{demo_url}?code0={code0_origin}"
    # navigate ONCE: the first answer may be the "Starting demo…" page, which refreshes itself
    # (Refresh header + meta refresh) until the MVP is up — a second goto would collide with that
    # refresh ("navigation interrupted by another navigation"). Wait for the MVP, then reload it to
    # read the MVP response's own headers.
    demo.goto(target)
    expect(demo.get_by_text("Spy MVP")).to_be_visible(timeout=180_000)
    response = demo.reload()
    assert response is not None and response.status == 200, demo.content()[:500]
    assert urlsplit(demo.url).netloc == urlsplit(server.demos_url).netloc, demo.url
    csp = response.headers.get("content-security-policy", "")
    assert "sandbox" in csp and "allow-scripts" in csp, csp

    expect(demo.get_by_test_id("spy-origin")).to_have_text(server.demos_url)
    assert demo.evaluate("location.origin") != code0_origin
    expect(demo.get_by_test_id("spy-cross")).not_to_have_text("pending", timeout=30_000)
    expect(demo.get_by_test_id("spy-same")).not_to_have_text("pending", timeout=30_000)
    cross = demo.get_by_test_id("spy-cross").inner_text()
    assert cross.startswith("failed:"), cross              # no readable answer at all
    assert "csrf_token" not in demo.content() and api.me["csrf_token"] not in demo.content()
    expect(demo.get_by_test_id("spy-same")).to_have_text("status 404")
    # the request did reach code0 and the origin guard refused it
    wait_for(lambda: "origin_refused" in server.log_text(), timeout=10, what="origin_refused log line")
    demo.close()
    page.close()


# ---- Phase 3 gate step 3: away mode + recovery (own server: CODE0_NOTIFIER=zer0 → fake endpoint) ------

PORT_P3 = 8014
DB_NAME_P3 = "code0_3e_e2e_test"
HINT = "Skip the paid database add-on — keep the simple storage you already have."


@pytest.fixture(scope="module")
def notify_fake():
    with load_fake_notify().FakeZer0Notify() as fake:
        yield fake


@pytest.fixture(scope="module")
def server3(tmp_path_factory, notify_fake):
    base = tmp_path_factory.mktemp("ui_fake_p3")
    url = db_url(DB_NAME_P3)
    prepare_database(url)
    scenario = build_scenario(base / "scenario")
    srv = start_server(PORT_P3, {
        "CODE0_ENV_FILE": "", "CODE0_DATABASE_URL": url, "CODE0_CLAUDE_BIN": FAKE_CLAUDE_BIN,
        "FAKE_CLAUDE_SCENARIO": str(scenario),
        # the retry runs `--resume <session>`: the session transcript the fake CLI keeps lives here
        "FAKE_CLAUDE_SCENARIO_RESUME": str(FIXTURES / "streams" / "retry_success.jsonl"),
        "CLAUDE_CONFIG_DIR": str(base / "claude-config"),
        "CODE0_INTAKE_MIN_ROUNDS": "1", "CODE0_INTAKE_MAX_ROUNDS": "2",
        "CODE0_SESSION_SECRET": "e2e-secret-" + "z" * 40,
        "CODE0_NOTIFIER": "zer0", "CODE0_ZER0_NOTIFY_URL": notify_fake.url,
        "CODE0_ZER0_CLIENT_SECRET": notify_fake.client_secret,
    }, data_dir=base / "data", log_path=base / "server.log")
    srv.scenario = scenario
    yield srv
    stop_server(srv)


def _api_card(api, build_id: str, card_id: str) -> dict:
    return next(c for c in api.get(f"/api/builds/{build_id}").json()["cards"] if c["id"] == card_id)


def test_phase3_walk_notify_timeout_partial_demo_hint_retry(server3, notify_fake, context, browser,
                                                            api_factory):
    from datetime import datetime

    base = server3.url
    email, name = "nora@smalltech.in", "Nora Notify"
    page = context.new_page()
    dev_login(page, base, "editor", email, name)
    api = api_factory(base, email, "editor", name)
    assert api.me["notify_available"] is True and api.me["prefs"]["notify_default"] is False

    # ---- build 1: "Notify me in Slack" + "decide for me after 5 minutes" ------------------------
    expect(page.get_by_test_id("notify-unavailable")).to_be_hidden()
    box = page.get_by_test_id("notify-slack")
    expect(box).to_be_enabled()
    expect(box).not_to_be_checked()
    box.check()
    page.get_by_test_id("answer-timeout").select_option("5")
    page.get_by_test_id("skip-intake").check()
    page.get_by_test_id("idea-input").fill(IDEA)
    page.get_by_test_id("start-build").click()
    expect(page).to_have_url(re.compile(r"/b/b_[a-z0-9]+$"))
    b1 = page.url.rsplit("/", 1)[1]
    detail = api.get(f"/api/builds/{b1}").json()
    assert detail["notify"] is True and detail["answer_timeout_min"] == 5
    assert detail["answer_timeout_custom"] is True
    expect(page.get_by_test_id("answer-timeout-info")).to_have_text("Decides after 5 min if nobody answers")
    expect(page.get_by_test_id("notify-toggle")).to_be_checked()

    # the needs-you card: its countdown deadline is 5 min after the card's creation
    bcard = page.locator('[data-testid="needs-you-card"][data-source="build"]')
    expect(bcard).to_contain_text("The build needs you", timeout=180_000)
    countdown = bcard.get_by_test_id("answer-countdown")
    expect(countdown).to_contain_text(re.compile(
        r"If nobody answers by .+, code0 will use the suggested answers \(in [45]m \d\ds\)\."))
    card_id = bcard.get_attribute("data-card-id")
    card = _api_card(api, b1, card_id)
    shown = datetime.fromisoformat(countdown.get_attribute("data-deadline"))
    created = datetime.fromisoformat(card["created_at"])
    assert abs((shown - created).total_seconds() - 300) < 1, (card["created_at"], card["deadline_at"])

    # the fake Zer0 endpoint got exactly one needs_you for the dev user's sub
    needs = wait_for(lambda: notify_bodies(notify_fake, b1, "needs_you"), timeout=30, what="needs_you notify")
    assert len(needs) == 1
    assert needs[0]["recipient_sub"] == f"dev:{email}" and needs[0]["agent"] == notify_fake.client_id
    assert needs[0]["url"].endswith(f"/b/{b1}") and needs[0]["deadline_at"]
    sent_deadline = datetime.fromisoformat(needs[0]["deadline_at"])  # whole seconds in the body
    assert abs((sent_deadline - datetime.fromisoformat(card["deadline_at"])).total_seconds()) < 1

    bcard.locator('[data-testid="option-chip"][data-label="Only its creator"]').click()
    bcard.get_by_test_id("answer-submit").click()
    expect(timeline_item(page, "demo_ready", "Demo ready")).to_be_attached(timeout=240_000)
    expect(page.get_by_test_id("build-status")).to_have_text("Demo ready", timeout=30_000)
    done = wait_for(lambda: notify_bodies(notify_fake, b1, "succeeded"), timeout=30, what="succeeded notify")
    assert len(done) == 1 and done[0]["recipient_sub"] == f"dev:{email}"
    assert done[0]["demo_url"] and done[0]["demo_url"].endswith(f"/apps/{b1}/")
    assert len(notify_bodies(notify_fake, b1, "needs_you")) == 1  # never twice

    # Phase 4: no labelled stubs remain — Download / Export (off: no token here) / Iterate are real
    expect(page.get_by_test_id("download-repo")).to_be_visible()
    expect(page.get_by_test_id("export-unavailable")).to_have_text("Connect GitHub for your team in Zer0 to export.")
    expect(page.get_by_test_id("iterate-input")).to_be_enabled()
    expect(page.get_by_test_id("settings-link")).to_have_count(0)  # an editor
    expect(page.locator(".chip-stub")).to_have_count(0)

    # ---- build 2: gate pass, commit, broken commit, failure → partial demo → hint & retry ------
    (server3.scenario / "build.jsonl").write_text(
        (FIXTURES / "streams" / "build_partial_fail.jsonl").read_text())
    page.goto(base + "/")
    expect(page.get_by_test_id("notify-slack")).to_be_checked()  # the last choice is remembered
    expect(page.get_by_test_id("answer-timeout")).to_have_value("")
    page.get_by_test_id("skip-intake").check()
    page.get_by_test_id("idea-input").fill("a shared grocery list for our flat")
    page.get_by_test_id("start-build").click()
    expect(page).to_have_url(re.compile(r"/b/b_[a-z0-9]+$"))
    b2 = page.url.rsplit("/", 1)[1]
    assert b2 != b1
    failure = page.get_by_test_id("failure")
    expect(failure.get_by_test_id("failure-reason")).to_have_text(
        "The build agent got stuck: the storage refactor needs a paid database add-on.", timeout=180_000)
    expect(page.get_by_test_id("build-status")).to_have_text("Failed")
    partial = failure.get_by_test_id("partial-demo")
    expect(partial).to_contain_text("The last version that passed its checks is still available.")
    sha = api.get(f"/api/builds/{b2}").json()["partial_demo"]["sha"]
    # round 2 (4): plain words, the subject without its "phase-1:" prefix
    expect(partial.get_by_test_id("partial-demo-commit")).to_have_text(
        f"Saved version {sha[:7]} — grocery list MVP. Later work is missing from it.")
    link = partial.get_by_test_id("partial-demo-link")
    expect(link).to_have_text("Open partial demo")
    expect(link).to_have_attribute("href", f"{server3.demos_url}/apps/{b2}/")
    with context.expect_page() as popup:
        link.click()
    demo = popup.value
    expect(demo.get_by_text("Fixture FastAPI MVP says hello")).to_be_visible(timeout=120_000)
    demo.close()

    # the creator's notify switch (inside "Notifications & away settings"): off and on again
    page.get_by_test_id("build-prefs").locator("summary").click()
    toggle = page.get_by_test_id("notify-toggle")
    expect(toggle).to_be_checked()
    toggle.click()
    expect(toggle).not_to_be_checked()
    wait_for(lambda: api.get(f"/api/builds/{b2}").json()["notify"] is False, timeout=10, what="notify off")
    toggle.click()
    expect(toggle).to_be_checked()
    wait_for(lambda: api.get(f"/api/builds/{b2}").json()["notify"] is True, timeout=10, what="notify on")

    # the home list: "Partial demo" on the failed row
    home = context.new_page()
    home.goto(base + "/")
    row = home.locator(f'[data-testid="build-row"][data-id="{b2}"]')
    expect(row.get_by_test_id("row-partial-demo")).to_have_attribute("href", f"{server3.demos_url}/apps/{b2}/")
    home.close()

    # ---- a viewer: sees the failure + partial demo, no retry / notify / answer controls --------
    vctx = browser.new_context(viewport={"width": 1280, "height": 900})
    vctx.set_default_timeout(20_000)
    try:
        vpage = vctx.new_page()
        dev_login(vpage, base, "viewer", "vic@smalltech.in", "Vic Viewer")
        vpage.goto(f"{base}/b/{b2}")
        vfail = vpage.get_by_test_id("failure")
        expect(vfail.get_by_test_id("partial-demo-link")).to_be_visible()
        expect(vfail.get_by_test_id("hint-retry-viewer")).to_be_visible()
        for testid in ("hint-input", "hint-submit", "notify-toggle", "answer-submit"):
            expect(vpage.get_by_test_id(testid)).to_have_count(0)
        expect(vpage.get_by_test_id("cancel-build")).to_be_hidden()
        expect(vpage.get_by_test_id("notify-owner")).to_have_text(f"Notifications go to {name}")
        vpage.goto(f"{base}/b/{b1}")
        expect(vpage.get_by_test_id("result-ok")).to_be_visible()
        expect(vpage.get_by_test_id("notify-toggle")).to_have_count(0)
        # Phase 4: a viewer may download, but gets no export / iterate controls
        expect(vpage.get_by_test_id("download-repo")).to_be_visible()
        expect(vpage.get_by_test_id("iterate-viewer")).to_be_visible()
        for testid in ("export-github", "iterate-input", "iterate-submit", "settings-link"):
            expect(vpage.get_by_test_id(testid)).to_have_count(0)
    finally:
        vctx.close()
    viewer_api = api_factory(base, "vic@smalltech.in", "viewer")
    assert viewer_api.post(f"/api/builds/{b2}/retry", json={"hint": HINT}).status_code == 403
    assert viewer_api.post(f"/api/builds/{b2}/notify", json={"enabled": False}).status_code == 403

    # ---- the editor types a hint and retries: the same page continues to "Demo ready" ---------
    expect(failure.get_by_test_id("hint-attempt")).to_have_text("Retry 1 of 3")
    failure.get_by_test_id("hint-input").fill(HINT)
    expect(page.get_by_test_id("now-announcer")).to_have_text("")     # loaded on a failed build: silent
    failure.get_by_test_id("hint-submit").click()
    expect(page.get_by_test_id("failure")).to_have_count(0)
    # round 2 audit (5): leaving the terminal state is a change — the new live sentence is announced
    expect(page.get_by_test_id("now-announcer")).to_have_text(
        re.compile(r"^(Waiting for a free slot|Working on:|No news for|code0 )"), timeout=30_000)
    retry_row = timeline_item(page, "retry", f"Retry 1 — hint from {name}")
    expect(retry_row).to_be_visible(timeout=30_000)
    expect(retry_row).to_have_count(1)
    expect(timeline_item(page, "resumed", "Retrying with your hint")).to_be_visible(timeout=60_000)
    expect(timeline_item(page, "demo_ready", "Demo ready").last).to_be_attached(timeout=240_000)
    expect(page.get_by_test_id("build-status")).to_have_text("Demo ready", timeout=30_000)
    expect(page.get_by_test_id("result-ok")).to_be_visible()
    history = page.get_by_test_id("hint-history")
    expect(history.get_by_test_id("hint-text")).to_have_text(HINT)
    expect(history.get_by_test_id("hint-failure")).to_have_text(
        "Failed: The build agent got stuck: the storage refactor needs a paid database add-on.")
    expect(history).to_contain_text(name)
    seqs = page.locator('[data-testid="timeline-item"]').evaluate_all("els => els.map(e => e.dataset.seq)")
    assert len(seqs) == len(set(seqs)) and seqs == sorted(seqs, key=int)  # SSE reopened without dupes

    final = api.get(f"/api/builds/{b2}").json()
    assert final["status"] == "succeeded" and final["retry_count"] == 1 and final["can_retry"] is False
    assert final["partial_demo"] is None and final["demo_url"] == f"{server3.demos_url}/apps/{b2}/"
    link = page.get_by_test_id("demo-link")
    with context.expect_page() as popup:
        link.click()
    expect(popup.value.get_by_text("Fixture FastAPI MVP says hello")).to_be_visible(timeout=120_000)

    page.goto(base + "/")
    row = page.locator(f'[data-testid="build-row"][data-id="{b2}"]')
    expect(row.get_by_test_id("row-retry")).to_have_text("Retry 1")
    expect(row.get_by_test_id("build-row-status")).to_have_text("Demo ready")
    expect(row.get_by_test_id("row-partial-demo")).to_have_count(0)


# ---- Phase 4 gate step 3: download, export, iterate, settings (own server + fake GitHub) -----------------

PORT_P4 = 8015
DB_NAME_P4 = "code0_4g_e2e_test"
GITHUB_TOKEN = "ghp_e2e_fake_github_token_4g_" + "Q" * 12
CLAUDE_TOKEN = "sk-ant-oat01-e2e-4g-" + "K" * 40   # a fake `claude setup-token` value (fake CLI only)
CHANGE = "add a footer saying hello"


@pytest.fixture(scope="module")
def github4(tmp_path_factory):
    fake = start_fake_github(GITHUB_TOKEN, tmp_path_factory.mktemp("github4"))
    yield fake
    fake.stop()


@pytest.fixture(scope="module")
def exchange4(github4):
    """R3-D: the fake Zer0 token exchange (its tokens work on ``github4``); ``smalltech`` and ``acme``
    have GitHub connected, ``beta`` does not."""
    fake = start_fake_exchange({"smalltech": "smallTechOrg", "acme": "acme-org"}, github4.url)
    yield fake
    fake.stop()


@pytest.fixture(scope="module")
def server4(tmp_path_factory, github4, exchange4):
    from cryptography.fernet import Fernet

    base = tmp_path_factory.mktemp("ui_fake_p4")
    url = db_url(DB_NAME_P4)
    prepare_database(url)
    scenario = base / "scenario"
    shutil.copytree(FIXTURES / "intake" / "e2e", scenario)
    shutil.copy(FIXTURES / "streams" / "build_happy.jsonl", scenario / "build.jsonl")
    probe = base / "worker-probe.jsonl"
    srv = start_server(PORT_P4, {
        "CODE0_ENV_FILE": "", "CODE0_DATABASE_URL": url, "CODE0_CLAUDE_BIN": FAKE_CLAUDE_BIN,
        "FAKE_CLAUDE_SCENARIO": str(scenario), "CODE0_INTAKE_MIN_ROUNDS": "1",
        "CODE0_INTAKE_MAX_ROUNDS": "2", "CODE0_SESSION_SECRET": "e2e-secret-" + "w" * 40,
        "CODE0_NOTIFIER": "none",
        "CODE0_GITHUB_SOURCE": "zer0", "CODE0_GITHUB_API_URL": github4.url,
        "CODE0_ZER0_ISSUER": exchange4.url, "CODE0_ZER0_CLIENT_SECRET": exchange4.client_secret,
        "CODE0_CREDENTIALS_STORE": "db", "CODE0_CREDENTIALS_KEY": Fernet.generate_key().decode(),
        **worker_probe_env(probe),
    }, data_dir=base / "data", log_path=base / "server.log")
    srv.scenario = scenario
    srv.probe = probe
    yield srv
    stop_server(srv)


def _no_stub_chips(page: Page) -> None:
    expect(page.locator(".chip-stub")).to_have_count(0)
    expect(page.locator('.stub[aria-disabled="true"]')).to_have_count(0)
    assert STUB_CHIP not in page.content(), page.url


def test_phase4_walk_download_export_iterate_settings(server4, github4, context, browser, api_factory,
                                                     tmp_path):
    base = server4.url
    email, name = "ivy@smalltech.in", "Ivy Iterate"
    page = context.new_page()
    dev_login(page, base, "editor", email, name)
    expect(page.get_by_test_id("settings-link")).to_have_count(0)   # editors get no Settings link
    _no_stub_chips(page)
    api = api_factory(base, email, "editor", name)

    # ---- a succeeded build ------------------------------------------------------------------------
    page.get_by_test_id("skip-intake").check()
    page.get_by_test_id("idea-input").fill(IDEA)
    page.get_by_test_id("start-build").click()
    expect(page).to_have_url(re.compile(r"/b/b_[a-z0-9]+$"))
    parent = page.url.rsplit("/", 1)[1]
    expect(timeline_item(page, "demo_ready", "Demo ready")).to_be_attached(timeout=240_000)
    expect(page.get_by_test_id("build-status")).to_have_text("Demo ready", timeout=30_000)
    living = page.get_by_test_id("living")

    # ---- "Download repo" → a zip with code0.json --------------------------------------------------
    download = living.get_by_test_id("download-repo")
    expect(download).to_have_attribute("href", f"/api/builds/{parent}/download.zip")
    with page.expect_download() as dl_info:
        download.click()
    zip_path = tmp_path / "repo.zip"
    dl_info.value.save_as(zip_path)
    assert dl_info.value.suggested_filename.endswith("-r1.zip"), dl_info.value.suggested_filename
    names = zip_names(zip_path.read_bytes())
    assert zip_has(names, "code0.json"), names
    assert not any("/.git/" in n for n in names)

    # ---- "Export to GitHub" → "Exported to smallTechOrg/…" with the fake's URL --------------------
    export = living.get_by_test_id("export-github")
    expect(export).to_have_text("Export to GitHub")
    export.click()
    status = living.get_by_test_id("export-status")
    expect(status).to_contain_text("Exported to smallTechOrg/", timeout=60_000)
    link = living.get_by_test_id("export-link")
    href = link.get_attribute("href")
    full_name = link.inner_text()
    assert full_name.startswith("smallTechOrg/") and full_name.endswith("-" + parent.removeprefix("b_")), full_name
    assert href == f"{github4.url}/{full_name}", href
    expect(export).to_have_text("Export again")
    ex = api.get(f"/api/builds/{parent}").json()["exports"][0]
    assert ex["status"] == "done" and ex["repo_full_name"] == full_name
    assert github4.bare_ref(full_name) == ex["pushed_sha"]          # the fake's bare repo has HEAD
    assert github4.bare_ref(full_name, "refs/tags/code0-rev-1") is not None
    expect(living.get_by_test_id("export-sha")).to_have_text(f" · version {ex['pushed_sha'][:7]}")
    shot(page, "build-succeeded-living-1280")

    # ---- the chat box: "add a footer saying hello" → a new page for revision 2 --------------------
    (server4.scenario / "build.jsonl").write_text(
        (FIXTURES / "streams" / "iterate_happy.jsonl").read_text())
    expect(living.get_by_test_id("iterate-history")).to_contain_text(IDEA)
    box = living.get_by_test_id("iterate-input")
    expect(box).to_have_attribute("placeholder", "Describe a change, e.g. add a CSV export")
    box.fill("x ")
    living.get_by_test_id("iterate-submit").click()
    expect(living.get_by_test_id("iterate-error")).to_have_text("Describe the change in 3 to 4000 characters.")
    expect(page).to_have_url(f"{base}/b/{parent}")
    box.fill(CHANGE)
    living.get_by_test_id("iterate-submit").click()
    expect(page).not_to_have_url(f"{base}/b/{parent}")
    expect(page).to_have_url(re.compile(r"/b/b_[a-z0-9]+$"))
    rev2 = page.url.rsplit("/", 1)[1]
    assert rev2 != parent
    expect(page.get_by_test_id("revision-label")).to_have_text("Revision 2 · ← Revision 1")
    expect(page.get_by_test_id("revision-request")).to_have_text(f"“{CHANGE}”")
    expect(page.get_by_test_id("revision-parent-link")).to_have_attribute("href", f"/b/{parent}")
    history = page.get_by_test_id("iterate-history")
    entry2 = history.locator('[data-testid="iterate-entry"][data-revision="2"]')
    expect(entry2.get_by_test_id("iterate-entry-text")).to_have_text(CHANGE)
    expect(entry2).to_contain_text(name)
    # round 2 audit (2): the current entry says "(this page)" in its header and is aria-current
    expect(entry2).to_have_attribute("aria-current", "true")
    expect(entry2).to_contain_text(re.compile(r"^Revision 2 \(this page\) · \d{1,2}:\d\d [AP]M · " + name + " asked for:"))
    expect(entry2.get_by_test_id("iterate-entry-link")).to_have_count(0)
    entry1 = history.locator('[data-testid="iterate-entry"][data-revision="1"]')
    expect(entry1).not_to_have_attribute("aria-current", "true")
    expect(entry1).not_to_contain_text("this page")
    # round 2 audit (6): a revision's meta line says "a change", not "a first working demo"
    expect(page.get_by_test_id("build-meta")).to_contain_text(f"Started by {name} · a change · created")
    expect(history.locator('[data-testid="iterate-entry"][data-revision="1"]')).to_contain_text(IDEA)
    expect(page.locator('[data-testid="timeline-item"]', has_text="Change saved")).to_be_attached(
        timeout=240_000)

    # ---- "Demo ready" at /apps/<rev2>/ -----------------------------------------------------------
    expect(timeline_item(page, "demo_ready", "Demo ready")).to_be_attached(timeout=240_000)
    expect(page.get_by_test_id("build-status")).to_have_text("Demo ready", timeout=30_000)
    demo_link = page.get_by_test_id("demo-link")
    expect(demo_link).to_have_attribute("href", f"{server4.demos_url}/apps/{rev2}/")
    with context.expect_page() as popup:
        demo_link.click()
    expect(popup.value.get_by_text("Fixture FastAPI MVP says hello")).to_be_visible(timeout=120_000)
    popup.value.close()
    expect(page.get_by_test_id("iterate-input")).to_be_visible()      # the latest revision continues
    expect(page.get_by_test_id("download-repo")).to_have_attribute("href", f"/api/builds/{rev2}/download.zip")
    _no_stub_chips(page)
    # round 2 (10): the revision page (rev 2 with its change request), wide and on a phone
    expect(page.locator('[data-testid="timeline-item"]', has_text="Build agent finished")).to_be_attached()
    shot(page, "build-revision2-1280")
    page.set_viewport_size({"width": 375, "height": 800})
    expect(page.get_by_test_id("revision-request")).to_be_visible()
    # round 2 audit (1): skipped steps are not "done" — the phone line counts the done ones
    done = page.locator('[data-testid="stage-rail"] > [data-state="done"]').count()
    assert 0 < done < 7, done
    expect(page.get_by_test_id("rail-summary")).to_have_text(f"Done · {done} of 7 steps ({7 - done} not needed)")
    assert_phone_layout(page, "revision 2")
    assert_topbar_one_row(page, "revision 2")
    shot(page, "build-revision2-375")
    page.set_viewport_size({"width": 1280, "height": 900})

    detail = api.get(f"/api/builds/{rev2}").json()
    assert detail["status"] == "succeeded" and detail["revision"] == 2
    assert detail["parent_build_id"] == parent and detail["root_build_id"] == parent
    assert detail["change_request"] == CHANGE
    assert [e["id"] for e in detail["lineage"]] == [parent, rev2]
    titles = [e["title"] for e in read_events(api, rev2)]
    assert any("iterate-2:" in t for t in titles), titles
    assert log_has_claude_call(server4.log_text(), "iterate"), "no claude_call kind=iterate"
    # B3: every worker ran without DB env / secrets and on the service storage
    for build_id in (parent, rev2):
        probes = read_worker_probe(server4.probe, build_id)
        assert probes, f"no worker probe for {build_id}"
        for rec in probes:
            assert b3_violations(rec) == [], rec

    # ---- the parent page lists revision 2 --------------------------------------------------------
    page.goto(f"{base}/b/{parent}")
    entry = page.locator('[data-testid="iterate-entry"][data-revision="2"]')
    expect(entry.get_by_test_id("iterate-entry-text")).to_have_text(CHANGE)
    expect(entry.get_by_test_id("iterate-entry-link")).to_have_attribute("href", f"/b/{rev2}")
    expect(entry.get_by_test_id("iterate-entry-status")).to_have_text("Done")
    expect(page.get_by_test_id("iterate-continues")).to_have_text("Changes continue on revision 2")
    expect(page.get_by_test_id("iterate-latest-link")).to_have_attribute("href", f"/b/{rev2}")
    expect(page.get_by_test_id("iterate-input")).to_have_count(0)
    _no_stub_chips(page)
    # the API agrees: only the latest revision can be changed
    r = api.post(f"/api/builds/{parent}/iterate", json={"request": "another change please"})
    assert r.status_code == 409 and r.json()["error"]["detail"]["latest_revision_id"] == rev2
    page.goto(base + "/")
    row = page.locator(f'[data-testid="build-row"][data-id="{rev2}"]')
    expect(row.get_by_test_id("row-revision")).to_have_text("rev 2")
    _no_stub_chips(page)

    # ---- a viewer: may download, no export / iterate / settings ---------------------------------
    vctx = browser.new_context(viewport={"width": 1280, "height": 900})
    vctx.set_default_timeout(20_000)
    try:
        vpage = vctx.new_page()
        dev_login(vpage, base, "viewer", "val@smalltech.in", "Val Viewer")
        expect(vpage.get_by_test_id("settings-link")).to_have_count(0)
        vpage.goto(f"{base}/b/{rev2}")
        expect(vpage.get_by_test_id("download-repo")).to_be_visible()
        expect(vpage.get_by_test_id("export-status")).to_contain_text("Exported to smallTechOrg/")
        expect(vpage.get_by_test_id("iterate-viewer")).to_be_visible()
        for testid in ("export-github", "iterate-input", "iterate-submit"):
            expect(vpage.get_by_test_id(testid)).to_have_count(0)
        shot(vpage, "build-revision2-viewer-1280")
        resp = vpage.goto(f"{base}/settings")
        assert resp.status == 403
        expect(vpage.get_by_test_id("forbidden-message")).to_have_text("Only code0 admins can change settings")
    finally:
        vctx.close()

    # ---- as admin: Settings → Claude login → paste → "Saved" → "Test login" → OK -----------------
    actx = browser.new_context(viewport={"width": 1280, "height": 900})
    actx.set_default_timeout(20_000)
    try:
        apage = actx.new_page()
        dev_login(apage, base, "admin", "ada@smalltech.in", "Ada Admin")
        expect(apage.get_by_test_id("claude-account-settings")).to_be_visible()
        apage.get_by_test_id("settings-link").click()
        expect(apage).to_have_url(f"{base}/settings")
        expect(apage.get_by_test_id("settings-title")).to_have_text("Settings — smalltech")
        login = apage.get_by_test_id("claude-login")
        source = login.get_by_test_id("claude-login-source")
        expect(source).to_have_text("smallTech's Claude login (set by the code0 operator)")
        expect(login.get_by_test_id("claude-login-store")).to_have_text("Saved encrypted in the database")
        expect(login.get_by_test_id("claude-token-remove")).to_be_hidden()
        token_input = login.get_by_test_id("claude-token-input")
        expect(token_input).to_have_attribute("type", "password")
        # client-side check: a too-short value is never sent
        token_input.fill("short")
        login.get_by_test_id("claude-token-save").click()
        expect(login.get_by_test_id("claude-login-error")).to_contain_text("Paste the whole token")
        token_input.fill(CLAUDE_TOKEN)
        login.get_by_test_id("claude-token-save").click()
        expect(login.get_by_test_id("claude-token-saved")).to_have_text("Saved")
        expect(token_input).to_have_value("")                         # never kept, never shown again
        expect(source).to_contain_text("This team's own Claude login (saved ")
        expect(source).to_contain_text("by Ada Admin")
        expect(login.get_by_test_id("claude-token-remove")).to_be_visible()
        assert CLAUDE_TOKEN not in apage.content()
        login.get_by_test_id("claude-token-test").click()             # one credential_check, fake CLI
        check = login.get_by_test_id("claude-token-check")
        expect(check).to_have_text("Claude login works · just now", timeout=60_000)
        expect(login.get_by_test_id("claude-token-howto")).to_contain_text("claude setup-token")
        shot(apage, "settings-db-1280")
        apage.set_viewport_size({"width": 375, "height": 800})
        assert_phone_layout(apage, "settings (db store)")
        shot(apage, "settings-db-375")
        apage.set_viewport_size({"width": 1280, "height": 900})
        login.get_by_test_id("claude-token-test").click()             # at most one per minute
        expect(login.get_by_test_id("claude-login-error")).to_have_text("Try again in a minute.")
        apage.reload()
        expect(check).to_contain_text("Claude login works")
        expect(source).to_contain_text("This team's own Claude login")
        assert CLAUDE_TOKEN not in apage.content()
        _no_stub_chips(apage)
        admin_api = api_factory(base, "ada@smalltech.in", "admin", "Ada Admin")
        status_body = admin_api.get("/api/tenant/claude").text
        assert CLAUDE_TOKEN not in status_body and '"source":"tenant"' in status_body.replace(" ", "")
        # Remove (confirm dialog) → back to the owner's login
        apage.once("dialog", lambda d: d.accept())
        login.get_by_test_id("claude-token-remove").click()
        expect(source).to_have_text("smallTech's Claude login (set by the code0 operator)")
        expect(login.get_by_test_id("claude-token-remove")).to_be_hidden()
    finally:
        actx.close()
    assert log_has_claude_call(server4.log_text(), "credential_check"), "Test login ran no CLI call"
    assert CLAUDE_TOKEN not in server4.log_text()
    assert GITHUB_TOKEN not in server4.log_text()

    # ---- as editor: /settings → the 403 page -------------------------------------------------------
    resp = page.goto(f"{base}/settings")
    assert resp.status == 403
    expect(page.get_by_test_id("forbidden-message")).to_have_text("Only code0 admins can change settings")
    expect(page.get_by_test_id("claude-token-input")).to_have_count(0)


# ---- Round 2 R2-F: the team chip, the shared login, Settings for every team, isolation in the UI ----------

R2_SHOTS = os.environ.get("CODE0_SHOTS_DIR")
SHARED_SENTENCE = "Your team uses smallTech's shared Claude login — builds from every team on it take turns."
SHARED_NOTE = ("Your team builds on smallTech's shared Claude login. Builds from every team on it run one at a "
               "time, so yours may wait. Save your team's own login below to get your own build slot.")
R2_TOKEN = "sk-ant-oat01-r2f-" + "Z" * 40


def r2_shot(page: Page, name: str) -> None:
    if R2_SHOTS:
        Path(R2_SHOTS).mkdir(parents=True, exist_ok=True)
        page.wait_for_timeout(300)
        page.screenshot(path=str(Path(R2_SHOTS) / f"{name}.png"), full_page=True)


def _team_page(browser, server, tenant: str, role: str, viewport=None) -> Page:
    ctx = browser.new_context(viewport=viewport or {"width": 1280, "height": 900})
    ctx.set_default_timeout(20_000)
    page = ctx.new_page()
    dev_login(page, server.url, role, f"{role}-{tenant}@example.com", f"{role.title()} {tenant}", tenant)
    return page


def test_r2_team_chip_acme_and_smalltech(server4, browser):
    acme = _team_page(browser, server4, "acme", "admin")
    chip = acme.get_by_test_id("tenant-name")
    expect(chip).to_be_visible()
    expect(chip).to_have_text("acme")
    expect(chip).to_have_attribute("title", "Your team in Zer0")
    expect(chip).to_have_attribute("aria-label", "Team: acme")
    r2_shot(acme, "r2-header-acme-1280")
    acme.set_viewport_size({"width": 375, "height": 800})
    expect(chip).to_be_visible()
    assert acme.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert_topbar_one_row(acme, "acme chip")
    r2_shot(acme, "r2-header-acme-375")
    small = _team_page(browser, server4, "smalltech", "admin")
    expect(small.get_by_test_id("tenant-name")).to_have_text("smalltech")
    acme.context.close()
    small.context.close()


def test_r2_claude_pill_shared_line_and_account_card(server4, browser):
    acme = _team_page(browser, server4, "acme", "editor")
    acme.get_by_test_id("claude-status").click()
    expect(acme.get_by_test_id("claude-status-info")).to_be_visible()
    expect(acme.get_by_test_id("claude-status-shared")).to_have_text(SHARED_SENTENCE)
    expect(acme.get_by_test_id("claude-account-text")).to_have_text(
        "Builds run on smallTech's shared Claude login and take turns with other teams.")
    small = _team_page(browser, server4, "smalltech", "editor")
    small.get_by_test_id("claude-status").click()
    expect(small.get_by_test_id("claude-status-info")).to_be_visible()
    expect(small.get_by_test_id("claude-status-shared")).to_have_count(0)
    expect(small.get_by_test_id("claude-account-text")).to_have_text(
        "Builds run on smallTech's Claude login — the default for teams without their own.")
    acme.context.close()
    small.context.close()


def test_r2_settings_shared_note_save_remove_and_owner_default_note(server4, browser):
    page = _team_page(browser, server4, "acme", "admin")
    page.goto(server4.url + "/settings")
    login = page.get_by_test_id("claude-login")
    expect(login.get_by_test_id("claude-shared-note")).to_have_text(SHARED_NOTE)
    expect(login.get_by_test_id("claude-default-note")).to_be_hidden()
    expect(login.get_by_test_id("claude-login-source")).to_have_text("smallTech's shared Claude login")
    expect(login.get_by_test_id("claude-token-test")).to_be_disabled()
    expect(login.get_by_test_id("claude-token-check")).to_have_text("Test login checks your team's own login.")
    r2_shot(page, "r2-settings-acme-1280")
    login.get_by_test_id("claude-token-input").fill(R2_TOKEN[:40])
    login.get_by_test_id("claude-token-save").click()
    expect(login.get_by_test_id("claude-token-saved")).to_have_text("Saved")
    expect(login.get_by_test_id("claude-shared-note")).to_be_hidden()
    expect(login.get_by_test_id("claude-login-source")).to_contain_text("This team's own Claude login")
    expect(login.get_by_test_id("claude-token-test")).to_be_enabled()
    dialogs: list[str] = []
    page.once("dialog", lambda d: (dialogs.append(d.message), d.accept()))
    login.get_by_test_id("claude-token-remove").click()
    expect(login.get_by_test_id("claude-shared-note")).to_be_visible()
    assert dialogs == ["Remove this team's Claude login? New builds will use smallTech's shared login and "
                       "take turns with other teams."], dialogs
    page.context.close()

    owner = _team_page(browser, server4, "smalltech", "admin")
    owner.goto(server4.url + "/settings")
    expect(owner.get_by_test_id("claude-default-note")).to_have_text(
        "Teams without their own Claude login build on this one.")
    expect(owner.get_by_test_id("claude-shared-note")).to_be_hidden()
    expect(owner.get_by_test_id("claude-token-test")).to_be_enabled()
    owner_login = owner.get_by_test_id("claude-login")
    owner_login.get_by_test_id("claude-token-input").fill(R2_TOKEN[:40])
    owner_login.get_by_test_id("claude-token-save").click()
    expect(owner_login.get_by_test_id("claude-token-saved")).to_have_text("Saved")
    owner_dialogs: list[str] = []
    owner.once("dialog", lambda d: (owner_dialogs.append(d.message), d.dismiss()))
    owner_login.get_by_test_id("claude-token-remove").click()
    owner.wait_for_timeout(300)
    assert owner_dialogs == ["Remove this login? Teams without their own login will use the code0 "
                             "operator's login."], owner_dialogs
    owner.context.close()


def _cancel_and_wait(api: Api, build_id: str) -> None:
    assert api.post(f"/api/builds/{build_id}/cancel").status_code in (200, 202)
    wait_for(lambda: api.get(f"/api/builds/{build_id}").json()["status"] in TERMINAL_STATUSES,
             timeout=60, what=f"{build_id} terminal")


def test_r2_isolation_in_the_ui(server4, browser):
    small = _team_page(browser, server4, "smalltech", "editor")
    small.get_by_test_id("skip-intake").check()
    small.get_by_test_id("idea-input").fill("a shared notes page for the isolation check")
    small.get_by_test_id("start-build").click()
    expect(small).to_have_url(re.compile(r"/b/b_[a-z0-9]+$"))
    build_id = small.url.rsplit("/", 1)[1]
    acme = _team_page(browser, server4, "acme", "editor")
    expect(acme.get_by_test_id("tenant-name")).to_have_text("acme")
    expect(acme.locator(f'[data-testid="build-row"][data-id="{build_id}"]')).to_have_count(0)
    acme.goto(f"{server4.url}/b/{build_id}")
    expect(acme.get_by_test_id("build-not-found")).to_be_visible()
    small.goto(server4.url + "/")
    expect(small.locator(f'[data-testid="build-row"][data-id="{build_id}"]')).to_be_visible()
    acme.context.close()
    small.context.close()
    owner_api = Api(server4.url, "editor-smalltech@example.com", "editor", tenant="smalltech")
    try:
        _cancel_and_wait(owner_api, build_id)
    finally:
        owner_api.close()


def _finished_build_as(server, browser, tenant: str, idea: str):
    """A dev-login editor of ``tenant`` builds a tiny page with the fake CLI; returns (page, api, id)
    once the build is finished (the caller closes both)."""
    page = _team_page(browser, server, tenant, "editor")
    page.get_by_test_id("skip-intake").check()
    page.get_by_test_id("idea-input").fill(idea)
    page.get_by_test_id("start-build").click()
    expect(page).to_have_url(re.compile(r"/b/b_[a-z0-9]+$"))
    build_id = page.url.rsplit("/", 1)[1]
    api = Api(server.url, f"editor-{tenant}@example.com", "editor", tenant=tenant)
    expect(page.get_by_test_id("download-repo")).to_be_visible(timeout=240_000)
    return page, api, build_id


def test_r3_acme_editor_exports_into_acme_org(server4, github4, browser):
    page, api, build_id = _finished_build_as(server4, browser, "acme", "a tiny acme page to export")
    try:
        expect(page.get_by_test_id("export-unavailable")).to_have_count(0)
        export = page.get_by_test_id("export-github")
        expect(export).to_have_text("Export to GitHub")
        export.click()
        expect(page.get_by_test_id("export-status")).to_contain_text("Exported to acme-org/", timeout=60_000)
        name = page.get_by_test_id("export-link").inner_text()
        assert name.startswith("acme-org/") and github4.bare_ref(name) is not None
        assert GITHUB_TOKEN not in server4.log_text() and "ghs_" not in server4.log_text()
    finally:
        if api.get(f"/api/builds/{build_id}").json()["status"] not in TERMINAL_STATUSES:
            _cancel_and_wait(api, build_id)
        api.close()
        page.context.close()


def test_r3_beta_editor_without_a_connection_gets_the_plain_409_sentence(server4, github4, browser):
    """A dev-login editor always has a (local stand-in) subject, so ``github_available`` is true for any
    team; ``beta`` has no GitHub connection in the fake Zer0, so pressing Export shows Zer0's refusal
    as the API's plain sentence and nothing reaches GitHub. (The "Connect GitHub … to export." line is
    covered where no GitHub access is configured at all — the Phase 3 / R2 walks above.)"""
    page, api, build_id = _finished_build_as(server4, browser, "beta", "a tiny beta page, no github")
    try:
        expect(page.get_by_test_id("export-github")).to_have_text("Export to GitHub")
        page.get_by_test_id("export-github").click()
        expect(page.get_by_test_id("export-error")).to_contain_text(
            "Connect GitHub for your team in Zer0 first.")
        assert api.get(f"/api/builds/{build_id}").json()["exports"] == []     # no row was written
        assert not any(n.startswith("beta") for n in github4_repo_names(github4))
        expect(page.get_by_test_id("download-repo")).to_be_visible()      # download always works
    finally:
        if api.get(f"/api/builds/{build_id}").json()["status"] not in TERMINAL_STATUSES:
            _cancel_and_wait(api, build_id)
        api.close()
        page.context.close()


def github4_repo_names(github4) -> list[str]:
    """``owner/name`` of every bare repo under the fake GitHub's root."""
    return [str(p.relative_to(github4.root))[:-4] for p in github4.root.glob("*/*.git")]


@pytest.mark.parametrize("tenant", ["smalltech", "longslug99"])
def test_r2_long_slug_chip_no_horizontal_scroll_at_375(server4, browser, tenant):
    page = _team_page(browser, server4, tenant, "admin", viewport={"width": 375, "height": 800})
    chip = page.get_by_test_id("tenant-name")
    expect(chip).to_be_visible()
    expect(chip).to_have_text(tenant)
    expect(chip).to_have_attribute("title", "Your team in Zer0")
    expect(chip).to_have_attribute("aria-label", f"Team: {tenant}")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    assert_topbar_one_row(page, f"{tenant} chip")
    page.goto(server4.url + "/settings")
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    page.context.close()


# ---- Round 2 R3-H: change a repo — pick, plan, revise, approve, pull request (own server, fake CLI + fakes) --

PORT_R3 = 8019
DB_NAME_R3 = "code0_r3h_e2e_test"
R3_REPO = "acme-org/greeter"
R3_REQUEST = "On the home page, change the heading from \"Hello, world\" to \"Hello there\" and update its test."
R3_TESTS = "python3 -m unittest discover -s tests -q"


@pytest.fixture(scope="module")
def github_r3(tmp_path_factory):
    fake = start_fake_github(GITHUB_TOKEN, tmp_path_factory.mktemp("github_r3"),
                             seed={R3_REPO: FIXTURES / "repo_pyapp"})
    yield fake
    fake.stop()


@pytest.fixture(scope="module")
def exchange_r3(github_r3):
    """``acme`` and ``smalltech`` have GitHub connected; ``beta`` does not."""
    fake = start_fake_exchange({"acme": "acme-org", "smalltech": "smallTechOrg"}, github_r3.url)
    yield fake
    fake.stop()


@pytest.fixture(scope="module")
def server_r3(tmp_path_factory, github_r3, exchange_r3):
    from cryptography.fernet import Fernet

    base = tmp_path_factory.mktemp("ui_fake_r3")
    url = db_url(DB_NAME_R3)
    prepare_database(url)
    scenario = base / "scenario"
    shutil.copytree(FIXTURES / "intake" / "e2e", scenario)
    shutil.copy(FIXTURES / "streams" / "build_happy.jsonl", scenario / "build.jsonl")
    for f in (FIXTURES / "streams" / "repo_change_ok").glob("*.jsonl"):     # picked by the prompt (repo sessions)
        shutil.copy(f, scenario / f.name)
    srv = start_server(PORT_R3, {
        "CODE0_ENV_FILE": "", "CODE0_DATABASE_URL": url, "CODE0_CLAUDE_BIN": FAKE_CLAUDE_BIN,
        "FAKE_CLAUDE_SCENARIO": str(scenario), "FAKE_CLAUDE_RECORD": str(base / "claude-calls.jsonl"),
        "CODE0_INTAKE_MIN_ROUNDS": "1", "CODE0_INTAKE_MAX_ROUNDS": "2",
        "CODE0_SESSION_SECRET": "e2e-secret-" + "v" * 40, "CODE0_NOTIFIER": "none",
        "CODE0_GITHUB_SOURCE": "zer0", "CODE0_GITHUB_API_URL": github_r3.url,
        "CODE0_ZER0_ISSUER": exchange_r3.url, "CODE0_ZER0_CLIENT_SECRET": exchange_r3.client_secret,
        "CODE0_CREDENTIALS_STORE": "db", "CODE0_CREDENTIALS_KEY": Fernet.generate_key().decode(),
        **worker_probe_env(base / "worker-probe.jsonl"),
    }, data_dir=base / "data", log_path=base / "server.log")
    yield srv
    stop_server(srv)


def _fits(page: Page, what: str) -> None:
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth"), what


def _loaded(page: Page, testid: str, nth: int = 0) -> None:
    """The ``<img data-testid=…>`` is visible and decoded (``naturalWidth > 0``)."""
    expect(page.get_by_test_id(testid).nth(nth)).to_be_visible()
    page.wait_for_function(
        "([id, n]) => { const i = document.querySelectorAll(`[data-testid=\"${id}\"]`)[n];"
        " return !!i && i.complete && i.naturalWidth > 0; }", arg=[testid, nth], timeout=20_000)


def _delay_change_posts(page: Page, ms: int = 1500) -> None:
    """Hold ``POST /api/changes`` for ``ms`` in the page itself, so "Copying the repository…" can be seen."""
    page.add_init_script(
        "(() => { const f = window.fetch.bind(window); window.fetch = async (u, o) => {"
        f" if (String(u).endsWith('/api/changes')) await new Promise(r => setTimeout(r, {ms}));"
        " return f(u, o); }; })();")


def test_r3_acme_plans_revises_approves_and_gets_a_pull_request(server_r3, github_r3, browser):
    main_before = github_r3.bare_ref(R3_REPO)
    assert main_before
    page = _team_page(browser, server_r3, "acme", "editor")
    _delay_change_posts(page)
    page.goto(server_r3.url + "/")
    api = Api(server_r3.url, "editor-acme@example.com", "editor", tenant="acme")
    build_id = None
    try:
        # 1. the card loads the status, the search lists the repo, arrow keys + Enter pick it
        card = page.get_by_test_id("repo-form")
        expect(card).to_be_visible()
        expect(card.get_by_role("heading", name="Change one of your repos")).to_be_visible()
        expect(page.get_by_test_id("repo-unavailable")).to_have_count(0)
        expect(page.get_by_test_id("repo-start")).to_be_disabled()
        page.get_by_test_id("repo-search").fill("greet")
        option = page.get_by_test_id("repo-option").filter(has_text=R3_REPO)
        expect(option).to_have_count(1)
        expect(option).to_contain_text("updated")
        page.get_by_test_id("repo-search").press("ArrowDown")
        expect(option).to_be_focused()
        option.press("Enter")
        expect(page.get_by_test_id("repo-selected")).to_have_text(f"{R3_REPO} · main")
        expect(page.get_by_test_id("repo-start")).to_be_disabled()      # no request yet
        page.get_by_test_id("repo-request").fill("short")
        expect(page.get_by_test_id("repo-hint")).to_be_visible()
        expect(page.get_by_test_id("repo-start")).to_be_disabled()
        page.get_by_test_id("repo-request").fill(R3_REQUEST)
        expect(page.get_by_test_id("repo-start")).to_be_enabled()
        r2_shot(page, "r3-repo-form-1280")
        page.get_by_test_id("repo-start").click()
        expect(page.get_by_test_id("repo-start")).to_have_text("Copying the repository…")
        expect(page.get_by_test_id("repo-start")).to_have_attribute("aria-busy", "true")
        expect(page.get_by_test_id("repo-busy-note")).to_be_visible()
        expect(page).to_have_url(re.compile(r"/b/b_[a-z0-9]+$"), timeout=60_000)
        build_id = page.url.rsplit("/", 1)[1]

        # the build page: header, rail, then the plan card
        expect(page.get_by_test_id("build-title")).to_have_text(f"Change to {R3_REPO}")
        expect(page.get_by_test_id("repo-request-text")).to_contain_text("Hello there")
        expect(page.get_by_test_id("repo-link")).to_have_attribute("href", re.compile(re.escape(R3_REPO)))
        expect(page.get_by_test_id("build-meta")).to_contain_text("from main @")
        expect(page.get_by_test_id("stage-repo_plan")).to_contain_text("Reading")
        expect(page.get_by_test_id("download-repo")).to_have_count(0)
        expect(page.get_by_test_id("iterate-submit")).to_have_count(0)
        plan = page.get_by_test_id("plan-card")
        expect(plan).to_be_visible(timeout=240_000)
        expect(plan.get_by_role("heading", name="code0's plan")).to_be_visible()
        expect(plan.get_by_test_id("plan-version")).to_have_count(0)
        expect(plan.get_by_test_id("plan-files").locator("tbody tr")).to_have_count(2)
        expect(plan.get_by_test_id("plan-files")).to_contain_text("greet/app.py")
        expect(plan.get_by_test_id("plan-tests")).to_contain_text(R3_TESTS)
        _loaded(page, "plan-mock")
        expect(plan.get_by_test_id("plan-pages")).to_contain_text("Home")
        expect(page.get_by_test_id("stage-awaiting_approval")).to_have_attribute("data-state", "current")
        expect(page.get_by_test_id("stage-plan")).to_have_attribute("data-state", "done")
        expect(page.get_by_test_id("now-text")).to_contain_text("an editor needs to approve it below")
        expect(page.get_by_test_id("build-status")).to_have_text("Needs your approval")
        expect(plan.get_by_test_id("plan-approve")).to_be_visible()
        r2_shot(page, "r3-plan-card-1280")

        # 5. the home list while it waits
        page.goto(server_r3.url + "/")
        row = page.locator(f'[data-testid="build-row"][data-id="{build_id}"]')
        expect(row.get_by_test_id("repo-chip")).to_have_text("repo change")
        expect(row.get_by_test_id("build-row-status")).to_have_text("Needs your approval")
        expect(row.get_by_test_id("row-demo-link")).to_have_count(0)
        strip = page.get_by_test_id("needs-you-strip-row").filter(has_text=R3_REPO)
        expect(strip).to_have_text(re.compile(rf"{re.escape(R3_REPO)}:\s*the plan is waiting for your approval\s*Review plan"))
        strip.get_by_test_id("needs-you-answer").click()
        expect(page.get_by_test_id("plan-card")).to_be_visible()

        # 3. a viewer sees the same plan read-only
        viewer = _team_page(browser, server_r3, "acme", "viewer")
        viewer.goto(f"{server_r3.url}/b/{build_id}")
        expect(viewer.get_by_test_id("plan-card")).to_be_visible()
        expect(viewer.get_by_test_id("plan-viewer")).to_have_text("An editor can approve this plan.")
        expect(viewer.get_by_test_id("plan-approve")).to_have_count(0)
        expect(viewer.get_by_test_id("plan-revise")).to_have_count(0)
        expect(viewer.get_by_test_id("now-text")).to_contain_text("waiting for an editor to approve it")
        viewer.context.close()

        # 2. ask for changes → planning → version 2
        page.get_by_test_id("plan-revise").locator("summary").click()
        expect(page.get_by_test_id("plan-revisions-left")).to_have_text("3 revisions left")
        page.get_by_test_id("plan-feedback").fill("no")
        page.get_by_test_id("plan-feedback-submit").click()
        expect(page.get_by_test_id("plan-error")).to_contain_text("3–2000 characters")
        page.get_by_test_id("plan-feedback").fill("Keep the old endpoint working too")
        page.get_by_test_id("plan-feedback-submit").click()
        expect(page.get_by_test_id("build-status")).to_have_text(re.compile("Planning|Queued"))
        expect(page.get_by_test_id("plan-feedback-history")).to_contain_text("Keep the old endpoint working too")
        expect(page.get_by_test_id("plan-card").get_by_test_id("plan-version")).to_contain_text(
            "version 2", timeout=240_000)
        expect(page.get_by_test_id("plan-feedback-history")).to_contain_text("Keep the old endpoint working too")
        expect(page.get_by_test_id("plan-card")).to_contain_text("and keep the API")
        _loaded(page, "plan-mock")
        page.get_by_test_id("plan-revise").locator("summary").click()
        expect(page.get_by_test_id("plan-revisions-left")).to_have_text("2 revisions left")
        expect(page.locator('[data-testid="timeline-item"][data-kind="plan_revision"]')).to_have_count(1)

        # 6. a phone: the plan card fits and its files table stacks
        page.set_viewport_size({"width": 375, "height": 800})
        expect(page.get_by_test_id("rail-summary")).to_contain_text("Step 4 of 7 · Approval")
        _fits(page, "plan card at 375")
        assert page.evaluate("getComputedStyle(document.querySelector('[data-testid=plan-files] tbody tr')).display") == "block"
        r2_shot(page, "r3-plan-card-375")
        page.set_viewport_size({"width": 1280, "height": 900})

        # approve → the card collapses → the pull request
        page.get_by_test_id("plan-approve").click()
        expect(page.get_by_test_id("plan-approved")).to_contain_text("Plan approved by Editor", timeout=30_000)
        expect(page.get_by_test_id("plan-feedback-history")).to_be_visible()
        panel = page.get_by_test_id("pr-panel")
        expect(panel).to_be_visible(timeout=300_000)
        expect(panel.get_by_role("heading", name="Pull request #1")).to_be_visible()
        expect(panel.get_by_test_id("pr-state")).to_have_text("Ready for review")
        expect(panel.get_by_test_id("pr-tests")).to_contain_text(f"Tests passed — {R3_TESTS}")
        _loaded(page, "pr-shot-before")
        _loaded(page, "pr-shot-after")
        pr = api.get(f"/api/builds/{build_id}").json()["repo_change"]["pr"]
        assert pr["draft"] is False and pr["url"].startswith(github_r3.url)
        expect(panel.get_by_test_id("pr-link")).to_have_attribute("href", pr["url"])
        expect(panel.get_by_test_id("pr-link")).to_have_attribute("target", "_blank")
        expect(panel.get_by_test_id("pr-no-merge")).to_have_text("code0 never merges — review and merge it on GitHub.")
        expect(panel.get_by_test_id("pr-ci")).to_be_visible()
        expect(panel.get_by_test_id("pr-preview")).to_be_visible()
        expect(page.get_by_test_id("stage-done")).to_have_attribute("data-state", "done")
        expect(page.get_by_test_id("build-status")).to_have_text("PR opened")
        expect(page.locator('[data-testid="timeline-item"][data-kind="approved"]')).to_have_count(1)
        expect(page.locator('[data-testid="timeline-item"][data-kind="pr_opened"]')).to_contain_text("Pull request #1 opened")
        expect(page.get_by_test_id("timeline-pr-link")).to_have_attribute("href", pr["url"])
        expect(page.get_by_test_id("cancel-build")).to_be_hidden()
        assert github_r3.bare_ref(R3_REPO) == main_before            # the base branch was never touched
        assert github_r3.bare_ref(R3_REPO, f"refs/heads/code0/{build_id}")
        r2_shot(page, "r3-pr-panel-1280")
        page.set_viewport_size({"width": 375, "height": 800})
        _fits(page, "pull request panel at 375")
        assert page.evaluate("getComputedStyle(document.querySelector('.pr-shot-pair')).gridTemplateColumns.split(' ').length") == 1
        page.set_viewport_size({"width": 1280, "height": 900})

        # 5. the home row after: "PR opened" + View PR; and the phone's collapsed card behind its toggle
        page.goto(server_r3.url + "/")
        row = page.locator(f'[data-testid="build-row"][data-id="{build_id}"]')
        expect(row.get_by_test_id("build-row-status")).to_have_text("PR opened")
        expect(row.get_by_test_id("row-pr-link")).to_have_attribute("href", pr["url"])
        expect(page.get_by_test_id("needs-you-strip-row").filter(has_text=R3_REPO)).to_have_count(0)
        page.set_viewport_size({"width": 375, "height": 800})
        expect(page.get_by_test_id("repo-form")).to_be_hidden()
        toggle = page.get_by_test_id("repo-form-toggle")
        expect(toggle).to_be_visible()
        toggle.click()
        expect(page.get_by_test_id("repo-form")).to_be_visible()
        expect(page.get_by_test_id("repo-search")).to_be_focused()
        _fits(page, "change a repo card at 375")
        # a started change on this repo shows its row and "Start a new change" links back with ?repo=
        page.goto(f"{server_r3.url}/?repo={R3_REPO}")
        expect(page.get_by_test_id("repo-selected")).to_have_text(f"{R3_REPO} · main")
    finally:
        if build_id and api.get(f"/api/builds/{build_id}").json()["status"] not in TERMINAL_STATUSES:
            _cancel_and_wait(api, build_id)
        api.close()
        page.context.close()


def test_r3_beta_editor_without_a_connection_sees_why_there_is_no_form(server_r3, browser):
    editor = _team_page(browser, server_r3, "beta", "editor")
    expect(editor.get_by_test_id("repo-unavailable")).to_have_text("Connect GitHub for your team in Zer0 first.")
    expect(editor.get_by_test_id("repo-unavailable-detail")).to_contain_text("GitHub is not connected for beta")
    expect(editor.get_by_test_id("repo-unavailable-admin")).to_have_count(0)
    for gone in ("repo-start", "repo-search", "repo-request"):
        expect(editor.get_by_test_id(gone)).to_have_count(0)
    editor.context.close()

    admin = _team_page(browser, server_r3, "beta", "admin")
    expect(admin.get_by_test_id("repo-unavailable")).to_have_text("Connect GitHub for your team in Zer0 first.")
    expect(admin.get_by_test_id("repo-unavailable-admin")).to_contain_text("Agent links")
    admin.goto(server_r3.url + "/settings")
    section = admin.get_by_test_id("github-settings")
    expect(section.get_by_test_id("github-message")).to_have_text("Connect GitHub for your team in Zer0 first.")
    expect(section.get_by_test_id("github-zer0-message")).to_contain_text("GitHub is not connected for beta")
    expect(section.get_by_test_id("github-account")).to_be_hidden()
    expect(section.get_by_test_id("github-howto")).to_contain_text("github:code.write")
    admin.context.close()

    acme = _team_page(browser, server_r3, "acme", "admin")
    acme.goto(server_r3.url + "/settings")
    expect(acme.get_by_test_id("github-account")).to_have_text("GitHub through Zer0: connected to acme-org.")
    acme.context.close()


def test_r3_viewers_get_no_change_a_repo_card(server_r3, browser):
    viewer = _team_page(browser, server_r3, "acme", "viewer")
    expect(viewer.get_by_test_id("viewer-note")).to_be_visible()
    for gone in ("repo-form", "repo-form-toggle", "repo-start"):
        expect(viewer.get_by_test_id(gone)).to_have_count(0)
    viewer.context.close()


def test_r3_acme_build_export_goes_to_acme_org_on_the_r3_server(server_r3, github_r3, browser):
    page, api, build_id = _finished_build_as(server_r3, browser, "acme", "a tiny acme page to export, r3h")
    try:
        page.get_by_test_id("export-github").click()
        expect(page.get_by_test_id("export-status")).to_contain_text("Exported to acme-org/", timeout=60_000)
        assert page.get_by_test_id("export-link").inner_text().startswith("acme-org/")
    finally:
        if api.get(f"/api/builds/{build_id}").json()["status"] not in TERMINAL_STATUSES:
            _cancel_and_wait(api, build_id)
        api.close()
        page.context.close()
