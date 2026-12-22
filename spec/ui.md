# UI — code0

A friendly, calm web app for non-engineers and engineers alike. Desktop-first, works on a phone. Dark
theme (Round 2 R1; light until then), one accent colour, generous spacing, plain words ("We're writing
the spec", not "spawned spec-writer"). Every not-yet-functional control is visible but disabled and carries a grey chip
**"Coming in a later phase"** (class `stub`, `aria-disabled="true"`) so a stub is never mistaken for a bug.
Viewers see the same pages with answer/cancel/start controls hidden and a small "View only" badge.

All interactive elements carry `data-testid` attributes named below (used by the e2e tests).

**Design system (UI polish round 1).** One stylesheet `static/app.css`, grouped base → layout →
components (button, badge, card, chip, form, disclosure) → pages, built on tokens in `:root`: font
sizes `--fs-xs .75rem`, `--fs-sm .875rem`, `--fs-md 1rem`, `--fs-lg 1.15rem`, `--fs-xl 1.5rem`;
spacing `--s1 .25rem` … `--s6 2rem`; every colour is a token (no hard-coded colours below `:root`).
Contrast meets WCAG AA (the light values below are the pre-R1 history; Round 2 R1 replaced them — "Dark
theme" below): `--green #17733f` on `--green-bg` (≥ 4.5:1), form-field borders
`--field-line #8c9196` (≥ 3:1), a visible focus ring on every control (`:focus-visible` → 2px solid
`--accent`, offset 2px). Until R1: `<meta name="color-scheme" content="light">` and `<meta name="theme-color"
content="#3b5bdb">` on every page. Favicon `static/favicon.svg` (also served at `/favicon.ico`).
Every page starts with a "Skip to content" link (`skip-link`). Motion honours
`prefers-reduced-motion` (no pulse, no smooth scrolling).

**Dark theme (Round 2 R1, slice R1-L).** > **Assumed:** the whole app goes dark, not only the landing
page — every colour is already a `:root` token, so it is a token swap and one consistent visual family.
`:root { color-scheme: dark; … }`; every page (`landing.html`, `index.html`, `build.html`,
`settings.html`, `forbidden.html`, `notfound.html`, the error shell in `web/pages.py`) carries
`<meta name="color-scheme" content="dark">` and `<meta name="theme-color" content="#1c1b18">`. The
local-only `/auth/dev` page (`auth/dev_login.py`) also uses the dark tokens (`app.css` +
`color-scheme: dark`). No light
variant and no theme switch. Token values (the starting point; the binding rule is the contrast list after
the table — the builder may adjust a value to meet it):

| Token | Dark value | Role |
|---|---|---|
| `--bg` | `#1c1b18` | page ground (smallTech "Terminal Ink") |
| `--card`, `--white` | `#262520` | cards, fields, popovers (`--white` stops meaning white: any use of it as text on the accent moves to `--accent-ink`) |
| `--soft` | `#2e2d28` | subtle panels, disclosure bodies |
| `--ink` | `#f5f1ee` | body text ("Readme") |
| `--muted` | `#b5b3af` | secondary text |
| `--line` | `#4f4d4a` | decorative borders, rules |
| `--field-line` | `#8f8d89` | form-field borders |
| `--accent` / `--accent-ink` / `--accent-bg` | `#d68a2e` / `#1c1b18` / `#3a2e1e` | buttons, links, focus ring ("Gold Master"; hover `#e09a45`) / text on the accent / accent tint |
| `--green` / `--green-bg` | `#7bc47f` / `#1e3324` | "Demo ready", "Tests passed" |
| `--amber` / `--amber-dot` / `--amber-bg` / `--amber-line` / `--amber-soft` | `#f2b24c` / `#e8a33a` / `#3a2c14` / `#7a5a24` / `#2a2418` | needs-you, paused |
| `--red` / `--red-bg` / `--red-line` / `--red-soft` | `#f28b82` / `#3b1f1c` / `#7a3a33` / `#2a1d1b` | failed, errors |
| `--purple` / `--purple-bg` | `#c9a3f0` / `#2e2240` | revision chip |
| `--grey-bg` | `#34332e` | neutral badges |
| `--tail-bg` / `--tail-ink` | `#121110` / `#e6e6e6` | output tail |
| `--shadow` | `0 6px 24px rgba(0, 0, 0, .45)` | |

Contrast rules (the green badge, field border, focus ring and amber dot are asserted by `test_ui_fake.py`,
the landing's text and CTA by `test_landing.py`; R1-L checks the remaining pairs with the same contrast
helper and lists the measured ratios in its report): text on `--bg`, `--card` and `--soft`
— `--ink` and `--muted` ≥ 4.5:1; every badge's text on its background (green, amber, red, purple, grey,
accent) ≥ 4.5:1; `--accent-ink` on `--accent` ≥ 4.5:1; `--field-line` on `--card` ≥ 3:1; the focus ring
(`--accent`) on `--bg` and `--card` ≥ 3:1; the needs-you dot stays amber, not red (`r > g > b`,
`0.45 ≤ g/r ≤ 0.75`, `r ≥ 150`).

**Shared with zer0.smalltech.in (the visual family), without copying its branding.** Read-only sources:
the live site (`curl`) and `/Users/sai/workspace/code/zer0/web/code/src/app/globals.css` +
`components/zer0/zer0Home.tsx`. Shared traits: the smallTech brand palette above (Terminal Ink ground,
Readme text, Gold Master accent, ink-line borders); typography — a geometric sans (`font-family:
"Montserrat", ui-sans-serif, system-ui, -apple-system, "Segoe UI", Roboto, sans-serif`; > **Assumed:**
no web-font download: Montserrat is used only where installed, so the page makes no third-party
request), headings 700 with tight tracking (display `h1` 40px on phones → 56px from 960 px, line-height
1.1, letter-spacing −0.02em; section `h2` 28px → 36px), eyebrow labels 13px uppercase 600 with
letter-spacing .18em in `--muted`, body 16–17px with line-height 1.6; layout rhythm — one centred column
max 1200 px with side padding `max(16px, 4%)`, sections 64 px apart (80 px on phones: 40 px of padding above and below each), 16 px-radius panels
with 1 px `--line` borders, 6 px-radius buttons in weight 600; the product-line wordmark pattern — the
product's own name with its `0` in the accent colour (`code<span class="zero">0</span>`). **Not shared:**
the Zer0 wordmark, any logo file (`logo*.svg`), copy, the chat widget (`embed.js`), analytics scripts,
the "Talk to us" CTA. code0 never presents itself as Zer0: "Zer0" appears only in "Sign in with Zer0",
the "You'll sign in with your Zer0 account." line and the footer's "One of the agents of the Zer0 line".

**Phone layout (≤ 600 px; tested at 375×800).** No page scrolls sideways
(`documentElement.scrollWidth ≤ innerWidth`); primary controls (buttons, links styled as buttons,
form fields, radio/checkbox rows, the back link, summary toggles) are at least 44 px tall — inline text
links inside running prose are exempt (WCAG 2.5.8's inline exception); a radio or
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

## Screen 1 — Landing and sign-in (signed-out `/`, and `/login`; Round 2 R1, slice R1-L)

Until R1 this was a small sign-in card at `/login` ("smallTech's build agent — describe an idea, get a
working demo." + **Sign in with Google**). From R1 one page, `static/landing.html`, is both the public
product page and the sign-in page: signed-out `GET /` answers it with 200 (no redirect) and `GET /login`
answers the same page (deep links, `?next=`, `?error=`). Signed in, `/` is the app (Screen 2), unchanged
apart from the dark theme. Dark only. `<title>code0 — describe an idea, get a working app</title>`;
`<body class="landing" data-testid="landing" data-zer0="0|1" data-dev="0|1">` (flags set by the server
as before). Copy is exact (tests assert the quoted strings):

1. **Skip link** (`skip-link`) "Skip to content" → `#main`.
2. **Header** — the wordmark `code0` with its `0` in the accent (`wordmark`, `aria-label="code0"`), and
   on the right a secondary link **Sign in** (`header-signin`, → the same href as the main CTA) shown only
   when Zer0 is configured.
3. **Hero** (`landing-hero`, inside `<main id="main" tabindex="-1">`) — eyebrow "smallTech's build agent";
   `<h1>` **"Describe an idea. Get a working app."**; lead (`landing-lead`) "code0 asks a few quick
   questions, builds the app by itself and gives you a live demo link — usually in about 20 minutes. No
   terminal, no setup."
4. **Sign-in block** (`signin`) — primary button **Sign in with Zer0** (`signin-zer0`) →
   `/auth/zer0/start`, plus `?next=<path>` when the page has a safe `next` (path-only, starts with a
   single `/`); under it the muted line "You'll sign in with your Zer0 account." When Zer0 sign-in is not
   configured: no button, the text "Sign-in isn't set up on this code0 yet. Ask the code0 owner."
   (`signin-not-configured`). The error banner (`login-error`, `role=alert`) shows only for the known
   `?error=` codes: `signin_failed` "Sign-in didn't complete. Please try again.", `session_expired` "Your
   session ended. Please sign in again.", `not_allowed` "You don't have access to code0. Ask a Zer0 admin
   to add you."; any other value shows nothing. When dev login is enabled: the bordered box **"DEV SIGN-IN
   — local only"** (`dev-login-form`, fields `dev-email`, `dev-name`, `dev-role`, hidden input `#dev-next`,
   submit `dev-submit`) — unchanged, below the button. (Round 2 R2-B) One more field after the role:
   **Team** (`dev-tenant`, `name="tenant"`, text, optional, placeholder "default team", hint under it "Zer0
   tenant id, e.g. acme — leave empty for the default team"); the `/auth/dev` page gets the same field.
5. **Example panel** (`landing-example`, a Terminal-Ink panel, `<ol aria-label="An example build">`,
   static, no animation) — five rows, each a status dot + text: "3 rounds of questions answered", "Plan
   written", "Building part 1 of 3", "Tests passed (12)", "Demo ready — open the link". At ≥ 960 px it sits
   right of the hero text (two columns); on phones it follows the sign-in block.
6. **How it works** (`how-it-works`, `<h2>` "How it works", `<ol>` of four `how-step`):
   1. **Describe your idea** — "A sentence or two is enough: who it's for and what it should do."
   2. **Answer a few questions** — "code0 asks short multiple-choice questions so it builds what you
      mean. Short on time? Let code0 decide."
   3. **code0 builds it** — "It plans, writes and tests the app on its own. You see the milestones, not the
      noise — and it asks you if it gets stuck."
   4. **Open your demo** — "Share the live link with your team. Ask for a change and get a new version of
      the same app."
7. **Coming next** (`coming-next`, eyebrow "Coming next", dashed-border panel) — `<h3>` "Change an app you
   already have" + "Pick one of your team's GitHub repositories, describe the change and approve code0's
   plan — you get a pull request to review. code0 never merges on its own."
8. **Footer** (`landing-footer`) — "One of the agents of the Zer0 line, made by
   [smallTech](https://smalltech.in)." (`rel="noopener"`). No copyright line, no other links.

Layout and a11y: the design-system rules above (dark tokens, shared Zer0-family traits, 375 px without
horizontal scroll, every control ≥ 44 px (inline prose links exempt, as above), visible 2px focus ring, one `<h1>`, landmarks `header`, `main`,
`footer`, WCAG AA contrast); nothing animates. The page loads only `app.css` and `login.js` (no new JS
file): `login.js` keeps its job — read the flags, show/hide the CTA, the not-configured line and the dev
form, carry `next` into the CTA href and `dev-next`, and show known error codes.

## Screen 2 — Home (`/`)
Header: logo, **Claude status pill** (`claude-status`, a button): green "Claude ready" / amber "Near usage
limit" / amber "Usage limit — resumes ~2:30 PM" (local time, a day name when not today), refreshed every
30 s; tapping it toggles a small popover (`claude-status-info`) with the explanation, e.g. "Builds
pause and continue by themselves at ~2:30 PM." (the old tooltip text, now reachable by touch and
keyboard; Escape closes it); user name + role; Sign out. On a phone (≤ 600 px) the user name and role
are hidden (`current-user`; round 2) so the top bar stays one row — logo, (R2) team chip, Claude pill, [View only],
[Settings], Sign out;
stub link "Settings" (`stub`, tooltip "Claude account: smallTech owner's Claude Pro") — **Phase 4:** a
real link **Settings** (`settings-link`) → `/settings`, shown to admins only (others see no link).
(Phase 4) Side card **Claude account** (`claude-account`): "Builds run on this team's Claude login." +
"Change it in Settings" (`claude-account-settings`, admins) or "A code0 admin manages it." (others).

**Round 2 R2 (slice R2-F) — the team in the header and the shared login.** All from `/api/me`
(`tenant`, `owner_tenant`, `claude_login`), no new request:
- **Team chip** (`tenant-name`) in the top bar right after the logo: the tenant slug (e.g. "acme") in a
  small outlined chip, `title="Your team in Zer0"`, `aria-label="Team: <slug>"` (e.g. "Team: acme"). Shown
  at every width; at ≤ 600 px it is capped at 7ch with an ellipsis (`--fs-xs`) so the bar stays one row with
  no horizontal scroll (the `title` stays "Your team in Zer0"; the full slug is in `aria-label`). To fit it,
  the phone top bar (≤ 600 px) is compacted: smaller gap and side padding, the badge and Claude pill at
  `--fs-xs` with narrower padding, the logo at `--fs-md`; tap targets stay ≥ 44 px. Tested at 375×800 with
  `smalltech` and a long slug (`longslug99`): chip visible, `scrollWidth ≤ innerWidth`, one-row top bar,
  and `/settings` without horizontal scroll.
- **Claude pill popover** (`claude-status-info`): when `claude_login.shared` is true a second sentence
  (`claude-status-shared`) "Your team uses smallTech's shared Claude login — builds from every team on it
  take turns." The pill's own states are unchanged (the state is the shared pool's).
- **Claude account card** first sentence (`claude-account-text`) by `claude_login`: `source "tenant"` →
  "Builds run on this team's own Claude login."; `shared` → "Builds run on smallTech's shared Claude login
  and take turns with other teams."; `owner_tenant` without its own saved login → "Builds run on
  smallTech's Claude login — the default for teams without their own."; `source "none"` → "No Claude login
  yet — builds can't start." The "Change it in Settings" / "A code0 admin manages it." tail is unchanged.
- A queued build's badge stays "Queued #2"; the number is its place in its login pool's queue.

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

**Round 2 R3 (slice R3-H) — "Change a repo" and repo changes in the list.**
- **Change a repo card** (`repo-form`, editors only; under the New build card, same collapsed-on-phone rule
  with its own toggle `repo-form-toggle` "+ Change a repo"). On first open it calls `GET /api/github/status`:
  - not available → no form, only the muted sentence (`repo-unavailable`) = the API's `message` (e.g.
    "Connect GitHub for your team in Zer0 first.") and, under it in small text, `zer0_message` when present
    (`repo-unavailable-detail`); admins also get "Your Zer0 admin connects GitHub and enables code0 →
    github on Zer0's Agent links page." (`repo-unavailable-admin`).
  - available → heading **"Change one of your repos"**, one line "code0 reads the repo, shows you a plan to
    approve, then opens a pull request. It never merges and never pushes to your main branch." and:
    - **Repository** picker (`repo-picker`): a search box (`repo-search`, label "Repository", placeholder
      "Search <account>'s repositories", debounced 300 ms → `GET /api/github/repos?q=`) over a `role=radiogroup`
      list (`repo-options`, ≤ 8 visible, scrolls) of `role=radio` rows (`repo-option`): full name, a lock
      icon + "private" for private repos, the description (one line, ellipsis) and "updated 3 days ago";
      roving tabindex, arrow keys move, Space/Enter select; the chosen repo shows as a chip
      (`repo-selected`, "acme-org/greeter · main") with "Change" to pick again. Empty result: "No repositories
      match." Loading: "Loading repositories…". An error: the API sentence.
    - Textarea **"What should change?"** (`repo-request`, 10–4000 chars, placeholder "e.g. Add a dark-mode
      toggle to the settings page", same hint/counter rules as the idea box).
    - Checkbox **"Notify me in Slack"** (`repo-notify`, pre-ticked from `prefs.notify_default`, disabled with
      the Phase 3 note when `notify_available` is false).
    - Button **Plan this change** (`repo-start`, disabled until a repo is chosen and the request is valid) →
      `POST /api/changes`; while it runs the button says "Copying the repository…" (`aria-busy`) and a line
      "This can take up to a minute for big repositories." appears; 201 → navigate to `/b/<id>`; an error
      shows its sentence under the button (`repo-error`), keeping the inputs.
- **Builds list rows of repo changes:** a chip "repo change" (`repo-chip`) and the repo full name in the meta
  line; badges: "Planning" (queued/running with state `planning`), **"Needs your approval"** (amber, state
  `awaiting_approval` — counts as needs-you for the dot, the "Needs me" filter and the strip), "Working",
  "Testing", "Opening pull request" (`publishing`), "PR opened" (green; "Draft PR" grey when `pr.draft`),
  Failed, Cancelled. No "Open demo" link. A "View PR" link (`row-pr-link`) when a PR exists.
- **Needs-you strip** line for a plan: "<repo>: the plan is waiting for your approval" + **Review plan** (→
  `/b/<id>`).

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
- Succeeded: large **Open demo** button (`demo-link`, opens the build's `demo_url` — Phase 5: `<CODE0_DEMOS_URL>/apps/<id>/` on the demos origin — in a new tab) + **Copy link**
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
  is still available" + **Open partial demo** (`partial-demo-link`, `partial_demo.url` on the demos origin, new tab) + "Saved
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
  this team yet." (`export-unavailable`). **Round 2 R3:** the link text names the team's org ("Exported to
  acme-org/<name>"); when `github_available` is false the line is "Connect GitHub for your team in Zer0 to
  export." (`export-unavailable`); a 409 from Export shows the API sentence (and `detail.zer0` in small text
  under it).

**Round 2 R3 (slice R3-H) — the build page of a repo change** (`kind = "repo_change"`; everything from
`BuildDetail.repo_change`; no demo, no "Get the code", no "Ask for a change", no hint & retry, no brief panel):
- **Header:** title "Change to <owner/name>" with the request under it in quotes (`repo-request-text`,
  plain text, first 300 chars + "Show all"); meta "Started by <name> · from <base_branch> @ <base_sha 7> · created
  12m ago" with a link to the repo (`repo-link`, new tab).
- **Stage rail** (`stage-rail`, same component): Waiting → Reading → Plan → Approval → Working → Testing →
  Pull request (keys `queued`, `repo_plan`, `plan`, `awaiting_approval`, `repo_work`, `repo_test`, `done` — as built, see below); on a phone "Step 4 of 7 · Approval · 3m".
- **Now line:** planning "code0 is reading the repository and writing a plan."; awaiting_approval "The plan is
  ready — an editor needs to approve it below." (viewers: "…waiting for an editor to approve it."); working /
  testing as for builds; publishing "code0 is pushing branch code0/<id> and opening the pull request."; stuck
  publishing "code0 couldn't open the pull request yet — see below.".
- **Plan card** (`plan-card`, pinned like a needs-you card while `awaiting_approval`; heading (`h2`,
  focusable) "code0's plan" + "version 2" when `plan_version > 1`):
  - summary (bold); **Approach** (plain text, line breaks kept — no markdown renderer); **Files** table
    (`plan-files`: path in monospace, a badge add / change / delete, why; on a phone each file is a stacked
    row); **Tests code0 will run** (`plan-tests`: the command in monospace + its reason, or "No tests found
    (<rule>) — the pull request will say so."); **Risks** list (`plan-risks`); **Questions for you**
    (`plan-questions`, only when any: "Answer them with Ask for changes."); for UI changes **Design mock**
    (`plan-mock`: the `plan_mock_url` image, max-width 100 %, alt "Mock of the intended design", a link "Open
    full size" in a new tab; or the muted `plan_note`) and **Pages code0 will screenshot** (`plan-pages`).
  - Editors while awaiting approval: **Approve plan** (`plan-approve`, primary; sends the shown
    `plan_version`) and a disclosure **Ask for changes** (`plan-revise`): textarea `plan-feedback` (3–2000,
    placeholder "e.g. Keep the old endpoint working too") + **Send to code0** (`plan-feedback-submit`) + "2
    revisions left" (`plan-revisions-left`; at 0 the disclosure is replaced by "This plan can't be revised
    again — approve it or cancel."). Under the buttons: "code0 works on branch code0/<id> and opens a pull
    request into <base_branch>. Nothing is pushed until the work and tests are done." A 409 shows its
    sentence inline (`plan-error`; `plan_changed` also reloads the plan).
  - Viewers: the same card read-only + "An editor can approve this plan." (`plan-viewer`).
  - After approval the card collapses to "Plan approved by Ana · 2:30 PM" (`plan-approved`) with a
    disclosure to read it; earlier feedback is listed under "Changes asked for" (`plan-feedback-history`).
- **Publishing panel** (`publish-panel`, state `publishing`): "Opening the pull request…"; with
  `publish_error`: the sentence (`publish-error`) + **Try again** (`publish-retry`, editors, when
  `can_publish`) — viewers see "An editor can try again.".
- **Pull request panel** (`pr-panel`, state `pr_open`): heading "Pull request #12" + badge "Ready for review"
  (green) or "Draft" (grey) (`pr-state`); **Open on GitHub** (`pr-link`, new tab); tests line (`pr-tests`):
  "Tests passed — `uv run pytest -q` (23 passed, 41 s)" / "Tests failed — the pull request stays a draft
  (2 of 23 failed)" / "Tests weren't run: <note>" / "No tests found (<rule>)", with a disclosure "Last lines
  of the test output" (`pr-tests-tail`, monospace); **Preview** (`pr-preview`): the link, or "No preview
  deploy reported yet" while watching, else "This repo's CI didn't report a preview deploy."; **CI**
  (`pr-ci`): "3 checks: 2 passed, 1 pending" or the `watch_note`; **Screenshots** (`pr-shots`): per page a
  row "Home (/)" with Before | After images (`pr-shot-before`, `pr-shot-after`; side by side ≥ 700 px,
  stacked on a phone), or the muted `shots_note`; **Summary** and **Risks** from the result; the line "code0
  never merges — review and merge it on GitHub." (`pr-no-merge`).
- **Failed:** the Phase 1 failure panel with the taxonomy sentence (incl. `plan_invalid`, `no_changes`,
  `publish_refused`) and "What you can do": "Start a new change" (→ `/` with the repo preselected — query
  `?repo=<full_name>`).
- Timeline rows: `approved` (green check), `plan_revision` (amber), `pr_opened` (big green row with the PR
  link; grey when draft); the plan's `needs_you` row is amber like other needs-you rows.
- **As built (R3-H):** the rail's seven steps are `stage-queued` Waiting, `stage-repo_plan` Reading, `stage-plan`
  Plan (done as soon as a plan exists; no time of its own), `stage-awaiting_approval` Approval, `stage-repo_work`
  Working, `stage-repo_test` Testing (also `repo_shots`) and `stage-done` Pull request (also `publishing`); the
  Approval and Pull request durations come from the timers' `awaiting_approval` / `publishing` status segments.
  While a revised plan is being written the plan card is replaced by "code0 is revising the plan" with "Changes
  asked for". `revisions_left` starts at 3 ("3 revisions left"). The test line is `Tests passed — <command>
  (2 passed, 1 s)` with the command in `<code>` (no literal backticks). A finished change's page polls every
  30 s for 40 minutes so CI and the preview show up; the PR panel's "Preview" says "No preview deploy reported
  yet" only while `watching`. The builds list's `repo.pr` gives the row's "View PR" link and the Draft badge.
  The home page's `/?repo=<owner/name>` opens the Change a repo card with that repo chosen.

**Round 2 R4 — no new screen.** Repo changes started or approved from Zer0 use the R3 build page unchanged
("Plan approved by <name>" in the timeline names whoever confirmed in Zer0). The one new event, the `needs_you`
row "code0 needs someone to open the pull request" (`detail.publish`), renders as an ordinary timeline row with
the existing needs-you style; the PR panel's **Try again** (R3) is how a person resolves it in code0. Code
questions (`ask_code`) have no UI: they live in Zer0's conversation only.

## Screen 4 — Settings (`/settings`, Phase 4, admins only; Round 2 R2: any team's admins — below)
- Heading "Settings — <tenant>"; section **Claude login** (`claude-login`, not a live region): which
  login builds use — "This team's own Claude login (saved 3 Dec by Sai)" / "smallTech owner's Claude Pro
  (fallback)" (R2: replaced, below) / "No Claude login — builds can't start"; the store ("Saved in Secret Manager" / "Saved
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

**Round 2 R2 (slice R2-F) — Settings for every team's admin.** Same page for any tenant's admin; the
heading stays "Settings — <tenant slug>". Changes, driven by `GET /api/tenant/claude`'s `source`,
`shared`, `default_for_others`:
- Source line (`claude-login-source`): `tenant` → "This team's own Claude login (saved 3 Dec by Sai)"
  (unchanged); `owner` + `shared` → "smallTech's shared Claude login"; `owner` + `default_for_others` →
  "smallTech's Claude login (set by the code0 operator)"; `none` → "No Claude login — builds can't start"
  (unchanged).
- **Shared note** (`claude-shared-note`, shown only when `shared`): "Your team builds on smallTech's shared
  Claude login. Builds from every team on it run one at a time, so yours may wait. Save your team's own
  login below to get your own build slot."
- **Default note** (`claude-default-note`, shown only when `default_for_others`): "Teams without their own
  Claude login build on this one."
- **Test login** is disabled when `shared`, with the line (`claude-token-check`) "Test login checks your
  team's own login." (the API refuses it too).
- **Remove** confirm: non-owner team "Remove this team's Claude login? New builds will use smallTech's
  shared login and take turns with other teams."; owner team "Remove this login? Teams without their own
  login will use the code0 operator's login."
- Saving a login hides the shared note at once (the PUT response has `shared: false`); removing it shows it
  again.

**Round 2 R3 (slice R3-H) — GitHub section** (`github-settings`, read-only, below Claude login), from `GET
/api/github/status` for the admin themself: available → "GitHub through Zer0: connected to **acme-org**."
(`github-account`); not available → the API's `message` + `zer0_message`. Always the how-to
(`github-howto`): "In Zer0, a team owner or admin connects GitHub (Connections) and, on Agent links, adds code0 →
github with github:read, github:code.write and github:repo.create, then enables it. People who change repos need
the editor role on code0." No token field: code0 stores no GitHub key.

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
