# UI — code0

A friendly, calm web app for non-engineers and engineers alike. Desktop-first, works on a phone. Light
theme, one accent colour, generous spacing, plain words ("We're writing the spec", not "spawned
spec-writer"). Every not-yet-functional control is visible but disabled and carries a grey chip
**"Coming in a later phase"** (class `stub`, `aria-disabled="true"`) so a stub is never mistaken for a bug.
Viewers see the same pages with answer/cancel/start controls hidden and a small "View only" badge.

All interactive elements carry `data-testid` attributes named below (used by the e2e tests).

Stub schedule: Phase 3 makes "Notify me in Slack" and "Give a hint & retry" real; Phase 4 makes
"Iterate on this build", "Export to GitHub", "Download repo" and "Settings" real. A stub becomes real
only together with its coverage in `tests/e2e/test_ui_fake.py`. **After Phase 4 (4G) no labelled stubs
remain:** no page shows a "Coming in a later phase" chip (the `stub` styles are kept but unused). The
stub descriptions below are the Phase 1–3 history.

## Screen 1 — Sign in (`/login`)
- code0 logo + one line: "smallTech's build agent — describe an idea, get a working demo."
- Button **Sign in with Google** (`signin-zer0`) → `/auth/zer0/start`. If Zer0 sign-in is not configured: text "Sign-in is not configured" instead.
- When dev login is enabled: a bordered box labelled **"DEV SIGN-IN — local only"** (`dev-login-form`) with email, name, role select (viewer/editor/admin), submit.
- Error variant: plain reason from the callback ("You don't have access to code0 in smalltech. Ask a Zer0 admin.").

## Screen 2 — Home (`/`)
Header: logo, **Claude status pill** (`claude-status`): green "Claude ready" / amber "Near usage limit" /
red "Usage limit — resumes ~14:30" (local time), refreshed every 30 s; user name + role; Sign out;
stub link "Settings" (`stub`, tooltip "Claude account: smallTech owner's Claude Pro") — **Phase 4:** a
real link **Settings** (`settings-link`) → `/settings`, shown to admins only (others see no link).
(Phase 4) Side card **Claude account** (`claude-account`): "Builds run on this team's Claude login." +
"Change it in Settings" (`claude-account-settings`, admins) or "A code0 admin manages it." (others).

**New build card** (`idea-form`, editors only):
- Textarea "What should we build?" (`idea-input`, placeholder "e.g. a booking page for our meeting rooms"), 10–4000 chars with counter.
- Scope radio (`scope`): **"First phase only (recommended)"** (default) / "Keep going through all phases".
- Checkbox **"Just build it — skip the questions"** (`skip-intake`).
- Checkbox **"Notify me in Slack when it needs me, finishes or fails"** (`notify-slack`) — Phase 1–2: a
  labelled stub. **Phase 3:** real; pre-ticked from `prefs.notify_default` (the last choice is
  remembered). When `notify_available` is false it is disabled with the plain note "Slack
  notifications aren't switched on for code0 yet" (a real state, not a "Coming in a later phase" stub).
- (Phase 3) Select **"If I'm away, decide for me after"** (`answer-timeout`): 5 min, 15 min, **30 min
  (default — shows the server default)**, 1 h, 2 h, 4 h, 8 h. Help text: "When code0 asks you something
  and nobody answers in time, it picks the suggested answer and notes it as Assumed."
- Button **Start** (`start-build`) → POST `/api/builds` (with `notify`, `answer_timeout_min`) → navigates to `/b/<id>`.
- (Phase 4) a 409 "No Claude login for this team yet…" shows inline under Start.

**Builds list** (`builds-list`), polled every 5 s: one row per build — title (or idea excerpt), creator,
status badge (Asking you questions / Queued #2 / Building / Needs you / Paused until 14:30 / Demo ready /
Failed / Cancelled), current stage, elapsed time, and a **Open demo** link when ready. A red dot "needs
you" badge on rows with an open card. (Phase 3) failed rows with a partial demo show "Partial demo";
retried builds show "Retry 1". (Phase 4) revisions show a chip "rev 2"; builds started from Slack a
small Slack mark.

## Screen 3 — Build page (`/b/<id>`)
Top bar: title (or "New idea"), status badge (`build-status`), **total timer** (`timer-total`, ticking
each second client-side from timestamps; shows "active 42m · paused 1h 05m" underneath), Cancel button
(`cancel-build`, editors, non-terminal only, confirm dialog).
(Phase 3) Switch **"Slack notifications"** (`notify-toggle`) — the creator and admins can flip it, in any
status; others see "Notifications go to <creator name>". Small text "Decides after 30 min if nobody
answers" (`answer-timeout-info`, the build's effective timeout).
(Phase 4) Under the title, on revisions 2 and later: "Revision N of <title>" (`revision-label`; "this
build" when there is no title) with a "previous revision" link (`revision-parent-link`), and
"Started from Slack" when `origin = mcp`.

**Stage rail** (`stage-rail`): Questions → Queued → Spec → Skeleton → Building → Checks → Demo. Done
stages show their duration (`stage-time-<stage>`), the current stage pulses with its live timer, a
paused segment shows "Paused (usage limit)".

**Needs-you area** (`needs-you`), pinned above the timeline when a card is pending:
- Card header: "Round 2 of the questions" (intake) or "The build needs you" + the agent's context (build).
- Intake cards show the `ack` sentence first.
- Each question: text, options as toggle chips (multi-select; single-select when `multi=false`), each chip showing label and description, default options marked "suggested"; an "Other…" text field.
- Buttons **Send answers** (`answer-submit`) and **Let code0 decide** (`answer-default`).
- Countdown "If nobody answers by 15:10, code0 will use the suggested answers."
- Card in `error` state: "code0 couldn't prepare the next questions" + **Retry** (`intake-retry`).
- Viewers see the card read-only.

**Brief panel** (collapsible, `brief`): appears once the brief is ready — title, brief (shown as
plain text with line breaks preserved — no markdown renderer), "Phase 1 delivers: …", assumptions list (each prefixed "Assumed:").

**Highlights timeline** (`timeline`), newest at the bottom, auto-scrolling unless the user scrolled up;
one row per event (`timeline-item`, `data-kind=<kind>`) with icon, title, relative time. Kind styling:
`gate_pass` green check, `gate_fail` red cross, `commit` git icon, `needs_you` amber, `assumed` grey
"Assumed: …", `paused` clock, `failed` red, `demo_ready` big green row with the link. Connection via
EventSource with automatic reconnect from the last seq (no duplicates, no gaps).

**Q&A history** (collapsible, `qa-history`): every answered card — question, chosen answers, who
answered or "assumed".

**Result area**:
- Succeeded: large **Open demo** button (`demo-link`, opens `/apps/<id>/` in a new tab) + copy-link; stubs "Export to GitHub", "Download repo", "Iterate on this build" (disabled chat box) — all three real in Phase 4 (below).
- Failed: red panel (`failure`) — the plain-English reason, stage it failed in, "Last output" monospace box with the tail (≤ 40 lines); stub **"Give a hint & retry"** — real in Phase 3 (below).
- Cancelled: grey panel "Cancelled by <name>".

**Phase 3 — recovery on a failed build** (inside the `failure` panel):
- **Partial demo** (`partial-demo`, when `partial_demo` is set): "The last version that passed its checks
  is still available" + **Open partial demo** (`partial-demo-link`, `/apps/<id>/`, new tab) + "commit
  abc1234 — <subject>. Later work is missing from it." Shown while the build is failed or being retried.
- **Give a hint & retry** (`hint-retry`, editors, when `can_retry`): textarea (`hint-input`, 3–2000 chars,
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
- **Iterate chat** (`iterate`): the lineage as a chat history (`iterate-history`): the original idea,
  then each revision's change request as a message with its status and a link to its page; under it a
  text box (`iterate-input`, 3–4000 chars, "Describe a change, e.g. add a CSV export") and **Send
  change** (`iterate-submit`, editors, only on the latest revision — older revisions show "Changes
  continue on revision N" with a link). Sending navigates to the new revision's page.
- **Download repo** (`download-repo`): a plain link to `download.zip` (viewers too).
- **Export to GitHub** (`export-github`, editors): button → "Exporting…" (polls the export every 2 s) →
  "Exported to smallTechOrg/<name>" with a link (`export-link`) and the pushed revision; "Export again"
  on a newer revision pushes it to the same repo. Errors show the plain sentence. When
  `github_available` is false the button is disabled with "GitHub export isn't set up yet".

## Screen 4 — Settings (`/settings`, Phase 4, admins only)
- Heading "Settings — <tenant>"; section **Claude login** (`claude-login`): which login builds use —
  "This team's own Claude login (saved 3 Dec by Sai)" / "smallTech owner's Claude Pro (fallback)" / "No
  Claude login — builds can't start"; the store ("Saved in Secret Manager" / "Saved encrypted in the
  database").
- Password field "Paste the output of `claude setup-token`" (`claude-token-input`) + **Save**
  (`claude-token-save`); **Test login** (`claude-token-test`) with the result line ("Claude login works ·
  just now" / the failure sentence); **Remove** (`claude-token-remove`, confirm dialog). The token is
  never shown again after saving.
- Non-admins opening `/settings` get a plain 403 HTML page "Only code0 admins can change settings"
  (`forbidden-message`, `static/forbidden.html`); signed-out visitors are sent to `/login?next=/settings`.
- When the store can't be read, the API's `problem` sentence is shown and saving again stays possible.

## States & errors
- Network loss: small banner "Reconnecting…"; events resume from the last seq.
- 401 from any API call → redirect to `/login?next=<current path>`.
- 403 → inline message "You need editor access to do that."
- Empty builds list: "No builds yet — describe your first idea above."
