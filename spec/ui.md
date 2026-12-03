# UI — code0

A friendly, calm web app for non-engineers and engineers alike. Desktop-first, works on a phone. Light
theme, one accent colour, generous spacing, plain words ("We're writing the spec", not "spawned
spec-writer"). Every not-yet-functional control is visible but disabled and carries a grey chip
**"Coming in a later phase"** (class `stub`, `aria-disabled="true"`) so a stub is never mistaken for a bug.
Viewers see the same pages with answer/cancel/start controls hidden and a small "View only" badge.

All interactive elements carry `data-testid` attributes named below (used by the e2e tests).

## Screen 1 — Sign in (`/login`)
- code0 logo + one line: "smallTech's build agent — describe an idea, get a working demo."
- Button **Sign in with Google** (`signin-zer0`) → `/auth/zer0/start`. If Zer0 sign-in is not configured: text "Sign-in is not configured" instead.
- When dev login is enabled: a bordered box labelled **"DEV SIGN-IN — local only"** (`dev-login-form`) with email, name, role select (viewer/editor/admin), submit.
- Error variant: plain reason from the callback ("You don't have access to code0 in smalltech. Ask a Zer0 admin.").

## Screen 2 — Home (`/`)
Header: logo, **Claude status pill** (`claude-status`): green "Claude ready" / amber "Near usage limit" /
red "Usage limit — resumes ~14:30" (local time), refreshed every 30 s; user name + role; Sign out;
stub link "Settings" (`stub`, tooltip "Claude account: smallTech owner's Claude Pro").

**New build card** (`idea-form`, editors only):
- Textarea "What should we build?" (`idea-input`, placeholder "e.g. a booking page for our meeting rooms"), 10–4000 chars with counter.
- Scope radio (`scope`): **"First phase only (recommended)"** (default) / "Keep going through all phases".
- Checkbox **"Just build it — skip the questions"** (`skip-intake`).
- Stub checkbox "Notify me in Slack when it needs me or finishes" (`stub`).
- Button **Start** (`start-build`) → POST `/api/builds` → navigates to `/b/<id>`.

**Builds list** (`builds-list`), polled every 5 s: one row per build — title (or idea excerpt), creator,
status badge (Asking you questions / Queued #2 / Building / Needs you / Paused until 14:30 / Demo ready /
Failed / Cancelled), current stage, elapsed time, and a **Open demo** link when ready. A red dot "needs
you" badge on rows with an open card.

## Screen 3 — Build page (`/b/<id>`)
Top bar: title (or "New idea"), status badge (`build-status`), **total timer** (`timer-total`, ticking
each second client-side from timestamps; shows "active 42m · paused 1h 05m" underneath), Cancel button
(`cancel-build`, editors, non-terminal only, confirm dialog).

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
- Succeeded: large **Open demo** button (`demo-link`, opens `/apps/<id>/` in a new tab) + copy-link; stubs "Export to GitHub", "Download repo", "Iterate on this build" (disabled chat box).
- Failed: red panel (`failure`) — the plain-English reason, stage it failed in, "Last output" monospace box with the tail (≤ 40 lines); stub **"Give a hint & retry"**.
- Cancelled: grey panel "Cancelled by <name>".

## States & errors
- Network loss: small banner "Reconnecting…"; events resume from the last seq.
- 401 from any API call → redirect to `/login?next=<current path>`.
- 403 → inline message "You need editor access to do that."
- Empty builds list: "No builds yet — describe your first idea above."
