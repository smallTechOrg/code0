# UI — code0

A friendly, calm web app for non-engineers and engineers alike. Desktop-first, works on a phone. Light
theme, one accent colour, generous spacing, plain words ("We're writing the spec", not "spawned
spec-writer"). Every not-yet-functional control is visible but disabled and carries a grey chip
**"Coming in a later phase"** (class `stub`, `aria-disabled="true"`) so a stub is never mistaken for a bug.
Viewers see the same pages with answer/cancel/start controls hidden and a small "View only" badge.

All interactive elements carry `data-testid` attributes named below (used by the e2e tests).

**Design system (UI polish round 1).** One stylesheet `static/app.css`, grouped base → layout →
components (button, badge, card, chip, form, disclosure) → pages, built on tokens in `:root`: font
sizes `--fs-xs .75rem`, `--fs-sm .875rem`, `--fs-md 1rem`, `--fs-lg 1.15rem`, `--fs-xl 1.5rem`;
spacing `--s1 .25rem` … `--s6 2rem`; every colour is a token (no hard-coded colours below `:root`).
Contrast meets WCAG AA: `--green #17733f` on `--green-bg` (≥ 4.5:1), form-field borders
`--field-line #8c9196` (≥ 3:1), a visible focus ring on every control (`:focus-visible` → 2px solid
`--accent`, offset 2px). `<meta name="color-scheme" content="light">` and `<meta name="theme-color"
content="#3b5bdb">` on every page; favicon `static/favicon.svg` (also served at `/favicon.ico`).
Every page starts with a "Skip to content" link (`skip-link`). Motion honours
`prefers-reduced-motion` (no pulse, no smooth scrolling).

**Phone layout (≤ 600 px; tested at 375×800).** No page scrolls sideways
(`documentElement.scrollWidth ≤ innerWidth`); primary controls (buttons, links styled as buttons,
form fields, radio/checkbox rows, the back link, summary toggles) are at least 44 px tall; a radio or
checkbox row never wraps its box onto its own line (`.radio`/`.check`: no wrap, the label text wraps
beside the box). Rows of buttons wrap; chips are full width.

**Static assets** are linked as `/static/<file>?v=<version>`; the server injects the version when it
renders a page (`web/pages.py` `asset_version()`: a short hash of the static files' contents,
recomputed when a file changes — a deploy or a local edit always changes it). Responses under `/static`
carry `Cache-Control: public, max-age=31536000, immutable` only when the request's `?v=` equals the
serving instance's own current version (UI polish round 2: during a rolling deploy a new page's
`?v=<new>` can reach an old instance, which must not cache its old file for a year under the new
version); any other or missing `v` gets `no-cache`. Pages stay `no-store`.

**Accessibility.** All server text is set with `textContent`. Live regions exist only where named
below: the build page's sr-only Now announcer (`now-announcer`), its sr-only highlights announcer, the home page's
sr-only builds announcer, and error lines (`role=alert`). Lists that refresh in place (builds list,
timeline) are not live regions.

**Tab titles.** The build page prefixes `document.title` with its state: "(!) Needs you — " (an open
card, intake or build), "✓ Demo ready — ", "✗ Failed — ", "⏸ Paused — "; the favicon turns the
status colour (amber/green/red) at the same time. Home: "(N) code0" when N builds in the list need
someone, else "code0".

Stub schedule: Phase 3 makes "Notify me in Slack" and "Give a hint & retry" real; Phase 4 makes
"Iterate on this build", "Export to GitHub", "Download repo" and "Settings" real. A stub becomes real
only together with its coverage in `tests/e2e/test_ui_fake.py`. **After Phase 4 (4G) no labelled stubs
remain:** no page shows a "Coming in a later phase" chip (the `stub` styles are kept but unused). The
stub descriptions below are the Phase 1–3 history.

## Screen 1 — Sign in (`/login`)
- code0 logo + one line: "smallTech's build agent — describe an idea, get a working demo."
- Button **Sign in with Google** (`signin-zer0`) → `/auth/zer0/start`. If Zer0 sign-in is not configured: text "Sign-in isn't set up on this code0 yet. Ask the code0 owner." instead.
- When dev login is enabled: a bordered box labelled **"DEV SIGN-IN — local only"** (`dev-login-form`) with email, name, role select (viewer/editor/admin), submit.
- Error variant: plain reason from the callback ("You don't have access to code0 in smalltech. Ask a Zer0 admin.").
  Known `?error=` codes only: `signin_failed` "Sign-in didn't complete. Please try again.",
  `session_expired` "Your session ended. Please sign in again.", `not_allowed` "You don't have access
  to code0. Ask a Zer0 admin to add you."; any other value shows nothing.

## Screen 2 — Home (`/`)
Header: logo, **Claude status pill** (`claude-status`, a button): green "Claude ready" / amber "Near usage
limit" / amber "Usage limit — resumes ~2:30 PM" (local time, a day name when not today), refreshed every
30 s; tapping it toggles a small popover (`claude-status-info`) with the explanation, e.g. "Builds
pause and continue by themselves at ~2:30 PM." (the old tooltip text, now reachable by touch and
keyboard; Escape closes it); user name + role; Sign out. On a phone (≤ 600 px) the user name and role
are hidden (`current-user`; round 2) so the top bar stays one row — logo, Claude pill, [View only],
[Settings], Sign out;
stub link "Settings" (`stub`, tooltip "Claude account: smallTech owner's Claude Pro") — **Phase 4:** a
real link **Settings** (`settings-link`) → `/settings`, shown to admins only (others see no link).
(Phase 4) Side card **Claude account** (`claude-account`): "Builds run on this team's Claude login." +
"Change it in Settings" (`claude-account-settings`, admins) or "A code0 admin manages it." (others).

A visually hidden `<h1>` "code0 — builds". **Needs-you strip** (`needs-you-strip`, shown only when a
build in the list has an open card): one line per such build — "<title> is waiting for your answer"
+ **Answer** (`needs-you-answer`, → `/b/<id>`).

**New build card** (`idea-form`, editors only). On a phone, once the list has builds, the form is
collapsed behind a **+ New build** button (`new-build-toggle`, `aria-expanded`); on wider screens it
is always open.
- Textarea "What should we build?" (`idea-input`, placeholder "e.g. a booking page for our meeting rooms"), 10–4000 chars. The hint "At least 10 characters." (`idea-hint`) shows only while 1–9 characters are typed; the counter "3612 / 4000" (`idea-counter`) shows only above 3,500 characters.
- Scope radio (`scope`), legend **"How much should code0 build?"**: **"A first working demo (recommended, ~20 min)"** (default, `phase1`) / "The full plan, phase by phase (can take hours)" (`full`).
- Checkbox **"Skip the questions — code0 will make sensible choices"** (`skip-intake`).
- Checkbox **"Notify me in Slack when it needs me, finishes or fails"** (`notify-slack`) — Phase 1–2: a
  labelled stub. **Phase 3:** real; pre-ticked from `prefs.notify_default` (the last choice is
  remembered). When `notify_available` is false it is disabled with the plain note "Slack
  notifications aren't switched on for code0 yet" (a real state, not a "Coming in a later phase" stub).
- (Phase 3) Select **"If I'm away, decide for me after"** (`answer-timeout`): 5 min, 15 min, **30 min
  (default — shows the server default)**, 1 h, 2 h, 4 h, 8 h. Help text: "When code0 asks you something
  and nobody answers in time, it picks the suggested answer and marks it "assumed" so you can see what it
  chose."
- Button **Start build** (`start-build`) → POST `/api/builds` (with `notify`, `answer_timeout_min`) → navigates to `/b/<id>`.
- (Phase 4) a 409 "No Claude login for this team yet…" shows inline under Start.

**Builds list** (`builds-list`), polled every 5 s and patched **in place** (rows keyed by build id,
re-rendered only when their status/title/needs-you/revision/retry/demo links changed — focus and hover
survive a refresh; not a live region). A hidden `role=status` announcer (`builds-announcer`) speaks
only changes: "'Room booking' needs you", "'Room booking' demo is ready", "'Room booking' failed".
Rows that need someone sort first. Filter chips (`builds-filter`, native radios): **All** · **Mine**
(created by me) · **Needs me** (open card; viewers see "Needs someone"); an empty filter says "Nothing
here right now.". The row's stage is in plain words ("Writing the plan", "Setting up the project",
"Building the app", "Testing", "Checking the demo"). One row per build — title (or idea excerpt), creator,
status badge (Asking you questions / Queued #2 / Building / Needs you / Paused until 14:30 / Demo ready /
Failed / Cancelled), current stage, elapsed time, and a **Open demo** link when ready. The elapsed time
is left out (no "· 0s") when the build finished without ever starting or the time is still under a
second (round 2). An amber dot "needs you" (`needs-you-dot`, amber like the "Needs you" badge,
never red; round 2) on rows with an open card. (Phase 3) failed rows with a partial demo show "Partial demo";
retried builds show "Retry 1". (Phase 4) revisions show a chip "rev 2"; builds started from Slack a
small Slack mark. On a phone the row stacks (title + meta, then badges and buttons, which wrap).

## Screen 3 — Build page (`/b/<id>`)
**Page order (UI polish round 1).** While the build is live: header (with the rail and the Now
line) → needs-you cards → the result panel (`result`; while live it shows only when the build is being
retried: "Retry N in progress" + the partial demo — round 2) → Highlights → the brief → the change
history (`living`) → Q&A history. Once
terminal: header → result panel → Get the code + Ask for a change (`living`) → Highlights
(collapsed) → the brief → Q&A history. The sections are moved in the DOM (not CSS `order`), so reading
and tab order follow what is shown.

Header (`build-head`): a "← All builds" back link; a two-column grid — left: title (or "New idea")
and the meta line; right: status badge (`build-status`), **total timer** (`timer-total`, ticking each
second client-side from timestamps) and Cancel (`cancel-build`, editors, non-terminal only, confirm
dialog). Under the timer, "active 42m · paused 1h 05m" (`timer-split`) appears **only when the build
has been paused** (`paused_s > 0` or paused now). On a phone the grid is one column: title → one line
"[Building] 18m 20s" → meta → Cancel. Meta line: "Started by <name> · first working demo | full plan
· created 12m ago" (the full date as its tooltip); on revisions 2 and later the scope part is "a change"
("Started by <name> · a change · created 12m ago" — round 2 audit).
(Phase 3) Switch **"Slack notifications"** (`notify-toggle`) — the creator and admins can flip it, in any
status; others see "Notifications go to <creator name>". Small text "Decides after 30 min if nobody
answers" (`answer-timeout-info`, the build's effective timeout). Both live in a small collapsed
disclosure **"Notifications & away settings"** (`build-prefs`, a `<details>`) in the header.
(Phase 4) Under the title, on revisions 2 and later: "Revision N · ← Revision N-1" (`revision-label`;
the back part is the `revision-parent-link`) followed by the change request in quotes
(`revision-request`), and "Started from Slack" when `origin = mcp`.

**Stage rail** (`stage-rail`): Questions → Waiting → Plan → Setup → Building → Testing → Demo (keys
`intake`, `queued`, `spec`, `scaffold`, `phase`, `gate`, `done` unchanged). Done stages show their
duration (`stage-time-<stage>`), the current stage shows a small pulsing dot (only the dot animates;
none with reduced motion) and its live timer, a paused segment shows "Paused (usage limit)". The
Building step's small note is the short step count ("3 of 5 steps done", else "Building part 2") and
wraps inside the step — never cut with an ellipsis (round 2; the step's own words are in the Now
line). On a
phone (≤ 700 px) the rail is a compact line "Step 5 of 7 · Building · 8m 20s" (`rail-summary`) over
a 7-segment bar (the step labels stay in the DOM, visually hidden). A succeeded build says "Done · all
7 steps" only when every step is done; when some were skipped (a revision, "Skip the questions") it
says "Done · 5 of 7 steps (2 not needed)" — the count of `done` steps (round 2 audit).

**Now line** (`now-line`), under the rail while the build is live — what is happening and whether
anything is needed. The visible sentence (`now-text`) and the ticking "Updated 12s ago." (`now-updated`)
are not live regions; a visually hidden `role=status` announcer (`now-announcer`, round 2) receives the
sentence only when its tone or the build status changes (e.g. running → waiting, or running → "No news
for 4 min"), so neither a new progress step nor the minute count of "No news for N min" is announced.
When a finished build becomes live again (a retry), the first live sentence is announced:
- running: "Working on: Checking the booking rules (3 of 5 steps done). Nothing needed from you — you
  can close this page; we'll message you in Slack if we need you. Updated 12s ago." (the latest
  progress step's own words + its count, else the latest "Building part …" or stage title, else
  "getting started"; the Slack clause only when the build's notifications are on, else "…you can close
  this page and come back later.").
- running with no new highlight for > 3 min: "No news for 4 min — code0 is still working (long steps
  like running tests can be quiet)."
- queued: "Waiting for a free slot — yours is next. It starts automatically." /
  "Waiting for a free slot — 2 builds ahead of yours. It starts automatically."
- paused: "Claude's usage limit was reached. code0 carries on by itself at about 2:30 PM — nothing
  to do."
- waiting (or an open intake card): "code0 is waiting for your answer below." (viewers: "code0 is
  waiting for an editor to answer below.")
- intake with no card yet: "code0 is preparing a few questions…".
- terminal: hidden.

**Needs-you area** (`needs-you`), pinned above the timeline when a card is pending:
- Card header (`h2`, focusable): "Round 2 of the questions" (intake) or "The build needs you" + the agent's context (build). No extra "Needs you" badge.
- Intake cards show the `ack` sentence first.
- Each question (a `fieldset` with a top rule; the legend is the question): options as chips, each
  showing label and description, default options marked "suggested" **and preselected**; an "Other…"
  text field. Single-select (`multi=false`): `role=radiogroup` of `role=radio` chips with
  `aria-checked`, one tab stop (roving tabindex), arrow keys move and select, Space/Enter select.
  Multi-select: `role=group` of toggle buttons with `aria-pressed`. On a phone chips are full width.
- **Send answers** with an unanswered question marks it `aria-invalid` with "Pick an option or type
  your own." (`question-error`) under it and focuses its first chip; nothing is sent.
- Buttons **Send answers** (`answer-submit`) and **Let code0 decide** (`answer-default`).
- Countdown "If nobody answers by 15:10, code0 will use the suggested answers."
- Card in `error` state: "code0 couldn't prepare the next questions" + **Retry** (`intake-retry`).
- Viewers see the card read-only.
- After an answer is sent, focus moves to the next card's heading or, when none, the build title.

Collapsible sections (the brief, Highlights, Q&A history) are disclosure headings: an `h2` holding a
button with `aria-expanded` (`<h2>` is never inside a `<summary>`).

**Brief panel** (collapsible, `brief`): appears once the brief is ready — title, brief (shown as
plain text with line breaks preserved — no markdown renderer), "Phase 1 delivers: …", assumptions list (each prefixed "Assumed:").

**Highlights timeline** (`timeline`, `role=log`, `aria-live=off`), newest at the bottom, auto-scrolling
unless the user scrolled up; one row per event (`timeline-item`, `data-kind=<kind>`) with icon, title
(the human text from spec/agent.md §6 — no extra "Gate passed" label), relative time. Kind styling:
`gate_pass` green check, `gate_fail` red cross, `commit` save icon, `needs_you` amber, `assumed` grey
"Assumed: …", `paused` clock, `failed` red, `demo_ready` big green row with the link. A gate row's check
command (detail `command`) is its tooltip. The quiet `note` "Run manifest written" (detail milestone
`manifest`) is never shown. On wide screens the list scrolls inside the card (max 60vh) and, once
scrolled away from its top, its top edge fades out (a mask, class `scrolled`; round 2) so no row looks
cut in half; on a phone
(≤ 700 px) there is no inner scroll: the newest 8 rows show plus **"Show all N highlights"**
(`timeline-more`). A visually hidden `role=status` announcer (`timeline-announcer`) speaks only
needs_you, paused, resumed, failed, demo_ready, done, cancelled and retry rows that arrive live.
Connection via EventSource with automatic reconnect from the last seq (no duplicates, no gaps).

**Q&A history** (collapsible, `qa-history`): every answered card — question, chosen answers, who
answered or "assumed".

**Result area**:
- Succeeded: large **Open demo** button (`demo-link`, opens `/apps/<id>/` in a new tab) + **Copy link**
  (`copy-demo-link`; when the clipboard is unavailable a read-only, preselected input with the URL
  appears, `copy-demo-fallback`, labelled "Copy it from here"); stubs "Export to GitHub", "Download repo", "Iterate on this build" (disabled chat box) — all three real in Phase 4 (below).
- Failed: red panel (`failure`), heading **"This build didn't finish"** — in this order: the
  plain-English reason, "It stopped while: building the app" (the stage in plain words), **"What you
  can do"** (`failure-actions`: the partial demo when there is one, Give a hint & retry, or "Start a
  new build" → `/`), then a collapsed `<details>` **"Technical details (last output)"**
  (`failure-tech`) holding the monospace tail (`output-tail`, ≤ 40 lines). Stub **"Give a hint &
  retry"** — real in Phase 3 (below).
- Cancelled: grey panel "Cancelled by <name>".
- After a retry, a cancel or an answer, focus moves to the heading of the new state (`tabindex=-1`).

**Phase 3 — recovery on a failed build** (inside the `failure` panel):
- **Partial demo** (`partial-demo`, when `partial_demo` is set): "The last version that passed its checks
  is still available" + **Open partial demo** (`partial-demo-link`, `/apps/<id>/`, new tab) + "Saved
  version abc1234 — <subject without its prefix>. Later work is missing from it."
  (`partial-demo-commit`; round 2: the conventional or milestone prefix is dropped — `scaffold: FastAPI
  skeleton` → "FastAPI skeleton", `phase-1: rooms list` → "rooms list"; a prefix-only subject is kept
  whole). Shown while the build is failed or being retried.
- **Give a hint & retry** (`hint-retry`, editors, when `can_retry`; the shared `textForm()` from
  `app.js`, also used by "Ask for a change" — its counter shows only near the limit, from 87.5 %): textarea (`hint-input`, 3–2000 chars,
  placeholder "e.g. Don't use a login — anyone with the link can edit") + button **Retry with this hint**
  (`hint-submit`) + "Retry 1 of 3". On 202 the panel collapses, the status badge goes to Queued and the
  timeline continues on the same page (SSE reopens). When the retries are used up: the message "This
  build has used its 3 retries — start a new build" (`hint-retry-unavailable`) and no form — no disabled
  button. Viewers get no form either, only the line "An editor can retry this build with a hint."
  (`hint-retry-viewer`).
- **Earlier attempts** (`hint-history`, collapsible): each entry — when, who, the hint, and the failure it
  answered ("Failed: The build agent got stuck: …").
- Timeline: `retry` rows (amber, "Retry 1 — hint from Sai").

**Phase 4 — a living project** (Result area of any terminal build that has code):
Headings (UI polish round 1): the code area is **"Get the code"** and the chat **"Ask for a change"**.
- **Iterate chat** (`iterate`): the lineage as a chat history (`iterate-history`): the original idea,
  then each revision's change request as a message (header "Revision 2 · 3 Dec, 2:30 PM · Ivy asked for:", the request under it) with its status and a link to its page — the entry for the page itself has no link; its header says "Revision 2 (this page) · …" and its `li` carries `aria-current="true"` (round 2 audit); under it a
  text box (`iterate-input`, 3–4000 chars, "Describe a change, e.g. add a CSV export") and **Send
  change** (`iterate-submit`, editors, only on the latest revision — older revisions show "Changes
  continue on revision N" with a link). Sending navigates to the new revision's page.
- **Download repo** (`download-repo`): a plain link to `download.zip` (viewers too).
- **Export to GitHub** (`export-github`, editors): button → "Exporting…" (polls the export every 2 s) →
  "Exported to smallTechOrg/<name>" with a link (`export-link`) and the pushed version (`export-sha`,
  "· version 06da413" — round 2: not "commit"); "Export again"
  on a newer revision pushes it to the same repo. Errors show the plain sentence. When
  `github_available` is false there is no button, only the muted line "GitHub export isn't set up for
  this team yet." (`export-unavailable`).

## Screen 4 — Settings (`/settings`, Phase 4, admins only)
- Heading "Settings — <tenant>"; section **Claude login** (`claude-login`, not a live region): which
  login builds use — "This team's own Claude login (saved 3 Dec by Sai)" / "smallTech owner's Claude Pro
  (fallback)" / "No Claude login — builds can't start"; the store ("Saved in Secret Manager" / "Saved
  encrypted in the database" / with `CODE0_CREDENTIALS_STORE=env`: "This code0 uses one shared Claude
  login set by smallTech; team logins are turned off." — the env name is never shown).
- **Current login** row (`claude-current`): **Test login** (`claude-token-test`) with its result line
  ("Claude login works · just now" / the failure sentence; when there is no login the button is
  disabled and the line says "Save a login first.") and, at the far right, **Remove**
  (`claude-token-remove`, confirm "Remove this team's Claude login? New builds will use smallTech's
  shared login (or can't start if there isn't one).").
- With the env store (no save form, no Remove) the Current login row has no dividers — it is the
  last thing in the card, so no empty ruled row is drawn under **Test login** (round 2).
- How-to (`claude-token-howto`): "On a computer with Claude Code installed, run `claude setup-token`,
  sign in, then paste the token it prints (starts with sk-ant-oat01-)." Password field "Paste the
  token" (`claude-token-input`) + **Save** (`claude-token-save`). The token is never shown again after
  saving.
- Non-admins opening `/settings` get a plain 403 HTML page "Only code0 admins can change settings"
  (`forbidden-message`, `static/forbidden.html`); signed-out visitors are sent to `/login?next=/settings`.
- When the store can't be read, the API's `problem` sentence is shown and saving again stays possible.

## States & errors
- Live-updates loss (build page): the banner "Reconnecting to live updates… the build itself is not
  affected." (`reconnecting`) appears only after the stream has been down for more than 4 s; retries
  back off 3 → 6 → 12 → 30 s (cap); going offline shows "You're offline — the build keeps running.
  We'll catch up when you're back." and reconnects as soon as the browser is online again; returning
  to the tab reconnects at once. Events resume from the last seq.
- 401 from any API call → redirect to `/login?next=<current path>`.
- 403 → inline message "You need editor access to do that."
- 5xx from any API call → "code0 is having trouble right now — try again in a minute."
- Empty builds list: editors "No builds yet — describe your first idea above."; viewers "No builds
  yet — they'll appear here when your team starts one."
- Unknown page (`Accept: text/html`, any path outside `/api/`, `/internal/`, `/apps/`, `/healthz`):
  the styled 404 page `static/notfound.html` (`not-found-page`) — "This page doesn't exist" + "Back to
  all builds". `/api` keeps the JSON error envelope. Other HTML errors use the same styled shell with
  the plain message.
- Times are local, "2:30 PM" style (no leading zero); a day is added when not today ("tomorrow 4:30
  AM", "Mon 4:30 AM").
