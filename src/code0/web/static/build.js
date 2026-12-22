// Build page: status + timers, stage rail, the Now line, needs-you cards, brief, highlights timeline
// (SSE), Q&A history and the result area; Phase 3: the Slack-notifications switch, the answer-timeout
// line and recovery on a failed build (partial demo, give a hint & retry, earlier attempts); Phase 4: a
// living project — the revision line, the iterate chat ("Ask for a change") and "Get the code"
// (Download repo, Export to GitHub polled every 2 s). UI polish round 1 (spec/ui.md → Screen 3): the
// page order follows live/terminal, tab-title prefixes, focus after actions, reconnect with backoff.
// All server text (hints, names, reasons) goes through textContent (code0.el) — never innerHTML.
(function () {
  "use strict";
  var c = window.code0, el = c.el;
  var buildId = decodeURIComponent(window.location.pathname.split("/")[2] || "");
  var EVENTS_URL = "/api/builds/" + encodeURIComponent(buildId) + "/events";
  var PAGE_LOADED = Date.now();

  var RAIL = [
    { key: "intake", label: "Questions", stages: ["intake"] },
    { key: "queued", label: "Waiting", stages: ["queued"] },
    { key: "spec", label: "Plan", stages: ["build_started", "spec"] },
    { key: "scaffold", label: "Setup", stages: ["scaffold"] },
    { key: "phase", label: "Building", stages: ["phase"] },
    { key: "gate", label: "Testing", stages: ["gate", "verify"] },
    { key: "done", label: "Demo", stages: ["done"] },
  ];
  // A repo change's rail (spec/ui.md → Round 2 R3): Waiting → Reading → Plan → Approval → Working → Testing →
  // Pull request. "Plan" has no stage of its own: it is done as soon as a plan exists.
  var REPO_RAIL = [
    { key: "queued", label: "Waiting", stages: ["queued"] },
    { key: "repo_plan", label: "Reading", stages: ["repo_plan"] },
    { key: "plan", label: "Plan", stages: [] },
    { key: "awaiting_approval", label: "Approval", stages: ["awaiting_approval"] },
    { key: "repo_work", label: "Working", stages: ["repo_work"] },
    { key: "repo_test", label: "Testing", stages: ["repo_test", "repo_shots"] },
    { key: "done", label: "Pull request", stages: ["publishing", "done"] },
  ];
  var REPO_STAGE_STEP = { queued: 0, repo_plan: 1, awaiting_approval: 3, repo_work: 4, repo_test: 5, repo_shots: 5,
                          publishing: 6, done: 6 };
  var ICONS = {
    stage: "●", status: "○", progress: "▸", subagent: "◆", gate_pass: "✓", gate_fail: "✗",
    commit: "⤓", note: "i", intake_round: "?", brief_ready: "≡", needs_you: "!", answered: "✓",
    assumed: "~", paused: "◷", resumed: "↻", demo_ready: "★", failed: "✗", done: "✓", cancelled: "■",
    retry: "↺", approved: "✓", plan_revision: "✎", pr_opened: "⎇",
  };
  var HINT_MIN = 3, HINT_MAX = 2000;
  var QUIET_KINDS = { progress: true, subagent: true, commit: true, gate_pass: true, gate_fail: true, note: true };
  var ANNOUNCE_KINDS = { needs_you: true, paused: true, resumed: true, failed: true, demo_ready: true, done: true,
                         cancelled: true, retry: true, approved: true, plan_revision: true, pr_opened: true };
  var STALE_S = 180;
  var MOBILE_TIMELINE = 8;

  var build = null;          // last BuildDetail
  var fetchedAt = 0;         // Date.now() when `build` was fetched
  var seen = {};             // seq → true (dedupe across reconnects)
  var lastSeq = 0;
  var events = [];           // highlight events in seq order
  var lastEventAt = 0;       // ms of the newest event (any kind) — the Now line's "updated … ago"
  var es = null;
  var refreshTimer = null;
  var pollTimer = null;
  var cardNodes = {};        // card id → {status, node, deadline}
  var resultKey = null;      // what the result area was last rendered from (keeps a typed hint)
  var notifyBusy = false;    // a notify switch request is in flight
  var layoutMode = null;     // "live" | "terminal" — the section order last applied
  var focusNext = null;      // "answer" | "retry" | "cancel" — focus the new state's heading after render

  function isRepo() { return !!(build && build.kind === "repo_change" && build.repo_change); }

  // ---- data ----------------------------------------------------------------------------------
  async function load() {
    try {
      var b = await c.api("GET", "/api/builds/" + encodeURIComponent(buildId));
      var reopened = build && c.isTerminal(build.status) && !c.isTerminal(b.status);
      build = b;
      fetchedAt = Date.now();
      render();
      if (reopened) connect();  // retried (maybe by someone else): the timeline continues
      c.showError("");
    } catch (e) {
      if (e.status === 404) {
        document.getElementById("loading").hidden = true;
        document.getElementById("not-found").hidden = false;
        document.title = "Build not found — code0";
        stopAll();
      } else if (e.status !== 401) {
        c.showError("Couldn't load the build: " + e.message);
      }
    }
    schedulePoll();
  }

  function scheduleRefresh() {
    if (refreshTimer) return;
    refreshTimer = setTimeout(function () { refreshTimer = null; load(); }, 300);
  }

  function schedulePoll() {
    clearTimeout(pollTimer);
    if (build && c.isTerminal(build.status)) {
      // an opened pull request: CI and the preview deploy show up for a while (the watcher runs 30 min)
      if (isRepo() && build.repo_change.pr && Date.now() - PAGE_LOADED < 40 * 60 * 1000) {
        pollTimer = setTimeout(load, 30000);
        return;
      }
      // a failed build can still be retried by another editor: look again now and then
      if (build.status === "failed" && build.can_retry) pollTimer = setTimeout(load, 30000);
      // another revision of this lineage is still running: keep its status in the chat history fresh
      else if (lineageBusy()) pollTimer = setTimeout(load, 15000);
      return;
    }
    pollTimer = setTimeout(load, build && build.status === "intake" ? 4000 : 15000);
  }

  function stopAll() {
    clearTimeout(pollTimer);
    if (es) { es.close(); es = null; }
  }

  // ---- render --------------------------------------------------------------------------------
  function render() {
    document.getElementById("loading").hidden = true;
    document.getElementById("build-root").hidden = false;
    var title = isRepo() ? "Change to " + build.repo_change.repo_full_name : (build.title || "New idea");
    document.getElementById("build-title").textContent = title;
    renderRepoRequest();
    renderMeta();
    var st = c.statusInfo(build);
    var badge = document.getElementById("build-status");
    badge.className = "badge badge-" + st.tone;
    badge.textContent = st.text;
    badge.dataset.status = build.status;
    var cancel = document.getElementById("cancel-build");
    cancel.hidden = !(c.isEditor() && !c.isTerminal(build.status));
    renderPrefs();
    renderTimers();
    renderRail();
    renderCards();
    renderBrief();
    renderHistory();
    renderPlan();
    renderResult();
    renderRevision();
    renderLiving();
    applyLayout();
    renderNow();
    renderTabTitle();
    applyFocus();
  }

  function scopeLabel() {
    if ((build.revision || 1) > 1) return "a change";      // a revision changes an existing build
    return build.scope === "full" ? "the full plan" : "a first working demo";
  }

  function renderMeta() {
    var meta = document.getElementById("build-meta");
    c.clear(meta);
    var who = (build.created_by && (build.created_by.name || build.created_by.email)) || "someone";
    if (isRepo()) {
      var rc = build.repo_change;
      meta.appendChild(document.createTextNode("Started by " + who + " · from " + rc.base_branch + " @ " +
                                               String(rc.base_sha || "").slice(0, 7) + " · created "));
      meta.appendChild(el("time", { datetime: build.created_at, title: c.fmtFull(build.created_at),
                                    class: "ago", text: c.fmtAgo(build.created_at) }));
      var repoUrl = c.safeHttpUrl(rc.repo_url);
      if (repoUrl) {
        meta.appendChild(document.createTextNode(" · "));
        meta.appendChild(el("a", { href: repoUrl, target: "_blank", rel: "noopener", testid: "repo-link",
                                   text: rc.repo_full_name }));
      }
      return;
    }
    meta.appendChild(document.createTextNode(
      "Started by " + who + " · " + scopeLabel() + " · created "));
    meta.appendChild(el("time", { datetime: build.created_at, title: c.fmtFull(build.created_at),
                                  class: "ago", text: c.fmtAgo(build.created_at) }));
  }

  // The request under the title: plain text, the first 300 characters and "Show all".
  var REQUEST_PREVIEW = 300;
  var requestOpen = false;
  function renderRepoRequest() {
    var line = document.getElementById("repo-request-line");
    var text = document.getElementById("repo-request-text");
    var more = document.getElementById("repo-request-more");
    if (!isRepo()) { line.hidden = true; return; }
    var full = String(build.repo_change.request || "");
    var long = full.length > REQUEST_PREVIEW;
    line.hidden = false;
    text.textContent = "“" + (long && !requestOpen ? full.slice(0, REQUEST_PREVIEW).trimEnd() + "…" : full) + "”";
    more.hidden = !long;
    more.textContent = requestOpen ? "Show less" : "Show all";
    more.setAttribute("aria-expanded", requestOpen ? "true" : "false");
    if (!more.dataset.wired) {
      more.dataset.wired = "1";
      more.addEventListener("click", function () { requestOpen = !requestOpen; renderRepoRequest(); });
    }
  }

  // H2: the DOM order follows what matters now (live: what's happening; terminal: the outcome).
  var LIVE_ORDER = ["build-head", "needs-you", "repo-plan", "result", "highlights", "brief", "living", "qa-history"];
  var DONE_ORDER = ["build-head", "result", "repo-plan", "living", "highlights", "brief", "qa-history", "needs-you"];
  function applyLayout() {
    var mode = c.isTerminal(build.status) ? "terminal" : "live";
    if (mode === layoutMode) return;
    layoutMode = mode;
    var root = document.getElementById("build-root");
    (mode === "live" ? LIVE_ORDER : DONE_ORDER).forEach(function (id) {
      root.appendChild(document.getElementById(id));
    });
    document.body.dataset.mode = mode;
    // finished: the highlights collapse (the outcome comes first); live (also after a retry): they are the story
    c.setOpen(document.getElementById("highlights-toggle"), mode === "live");
  }

  // H4: "(!) Needs you — Title — code0" etc., and a status-coloured favicon.
  function renderTabTitle() {
    var title = (isRepo() ? "Change to " + build.repo_change.repo_full_name : (build.title || "New idea")) + " — code0";
    var pending = (build.cards || []).some(function (cd) { return cd.status === "pending"; });
    if (isRepo() && build.status === "awaiting_approval") c.setTabState("(!) Approve the plan — ", title, "amber");
    else if (isRepo() && build.status === "succeeded") c.setTabState("✓ Pull request opened — ", title, "green");
    else if (pending && !c.isTerminal(build.status)) c.setTabState("(!) Needs you — ", title, "amber");
    else if (build.status === "succeeded") c.setTabState(build.demo_url ? "✓ Demo ready — " : "✓ Finished — ", title, "green");
    else if (build.status === "failed") c.setTabState("✗ Failed — ", title, "red");
    else if (build.status === "paused") c.setTabState("⏸ Paused — ", title, "amber");
    else c.setTabState("", title, null);
  }

  // M12: after an action, move focus to the heading of the new state.
  function applyFocus() {
    if (!focusNext) return;
    var what = focusNext, target = null;
    if (what === "answer") {
      target = document.querySelector("#needs-you .needs-title");
    } else if (what === "retry" || what === "cancel") {
      target = document.querySelector("#result h2");
    } else if (what === "plan") {
      target = document.querySelector("#repo-plan h2, #result h2");
    } else if (what === "result") {
      target = document.querySelector("#result h2");
    }
    if (what === "answer" && !target && openCards().length) return;  // the next card is still rendering
    focusNext = null;
    (target || document.getElementById("build-title")).focus();
  }

  // ---- Phase 3: Slack notifications switch + answer-timeout line -----------------------------
  function isCreator() {
    var me = c.state.me, by = build.created_by || {};
    return !!(me && me.user && me.user.email && by.email &&
              me.user.email.toLowerCase() === String(by.email).toLowerCase());
  }

  function canToggleNotify() { return c.isAdmin() || (c.isEditor() && isCreator()); }

  function renderPrefs() {
    var info = document.getElementById("answer-timeout-info");
    info.textContent = build.answer_timeout_min
      ? "Decides after " + c.fmtMinutes(build.answer_timeout_min) + " if nobody answers" : "";
    var area = document.getElementById("notify-area");
    var me = c.state.me || {};
    var creator = (build.created_by && (build.created_by.name || build.created_by.email)) || "the creator";
    if (!me.notify_available) {
      if (area.dataset.mode !== "off") {
        c.clear(area);
        area.dataset.mode = "off";
        area.appendChild(el("span", { class: "muted", testid: "notify-unavailable",
                                      text: "Slack notifications aren't switched on for code0 yet" }));
      }
      return;
    }
    if (!canToggleNotify()) {
      c.clear(area);
      area.dataset.mode = "owner";
      area.appendChild(el("span", { class: "muted", testid: "notify-owner",
                                    text: "Notifications go to " + creator }));
      return;
    }
    var box = area.querySelector('[data-testid="notify-toggle"]');
    if (area.dataset.mode !== "toggle" || !box) {
      c.clear(area);
      area.dataset.mode = "toggle";
      box = el("input", { type: "checkbox", role: "switch", class: "switch", id: "notify-toggle",
                          testid: "notify-toggle" });
      var err = el("span", { class: "form-error inline-error", testid: "notify-error", role: "alert", hidden: true });
      box.addEventListener("change", async function () {
        var want = box.checked;
        notifyBusy = true;
        box.disabled = true;
        err.hidden = true;
        try {
          var res = await c.api("POST", "/api/builds/" + encodeURIComponent(buildId) + "/notify", { enabled: want });
          build.notify = !!(res && res.notify);
          box.checked = build.notify;
        } catch (e) {
          box.checked = !want;
          err.textContent = e.status === 403 ? "Only " + creator + " or an admin can change this." : e.message;
          err.hidden = false;
        }
        notifyBusy = false;
        box.disabled = false;
        box.setAttribute("aria-checked", box.checked ? "true" : "false");
        renderNow();
      });
      area.appendChild(el("label", { class: "switch-label", for: "notify-toggle" }, [box, "Slack notifications"]));
      area.appendChild(err);
    }
    if (!notifyBusy) box.checked = !!build.notify;
    box.setAttribute("aria-checked", box.checked ? "true" : "false");
  }

  function live() { return build && !c.isTerminal(build.status); }
  function sinceFetch() { return live() ? Math.max(0, (Date.now() - fetchedAt) / 1000) : 0; }

  // M13: "active · paused" only once the build has actually been paused.
  function renderTimers() {
    var t = build.timers || { total_s: 0, active_s: 0, paused_s: 0, stages: [] };
    var total = document.getElementById("timer-total");
    var split = document.getElementById("timer-split");
    if (!build.started_at) {
      total.textContent = c.isTerminal(build.status) ? "Not started" : "Not started yet";
      split.textContent = c.isTerminal(build.status) ? "" : "The clock starts when the build begins";
      split.hidden = !split.textContent;
      return;
    }
    var d = sinceFetch();
    var paused = build.status === "paused";
    total.textContent = c.fmtDuration(t.total_s + d);
    var pausedS = t.paused_s + (paused ? d : 0);
    split.hidden = !(pausedS > 0 || paused);
    split.textContent = split.hidden ? "" : "active " + c.fmtDuration(t.active_s + (paused ? 0 : d)) +
      " · paused " + c.fmtDuration(pausedS);
  }

  function railState() {
    var stages = (build.timers && build.timers.stages) || [];
    var info = RAIL.map(function (step) {
      var segs = stages.filter(function (s) { return step.stages.indexOf(s.stage) >= 0; });
      var open = segs.some(function (s) { return !s.ended_at; });
      var secs = segs.reduce(function (n, s) { return n + (s.seconds || 0); }, 0);
      return { step: step, has: segs.length > 0, open: open, secs: secs };
    });
    var cur = -1;
    info.forEach(function (x, i) { if (x.has) cur = i; });
    return { info: info, cur: cur };
  }

  function isPart(ev) {
    return ev.kind === "subagent" && ev.detail && typeof ev.detail.slice === "number";
  }

  // The Building step's short note: "3 of 5 steps done", else "Building part 2" (the part's description
  // lives in the Now line and the timeline — round 2: the rail cell is too narrow for it).
  function latestProgress() {
    for (var i = events.length - 1; i >= 0; i--) {
      if (events[i].kind === "progress") return events[i].title;
      if (isPart(events[i])) return "Building part " + events[i].detail.slice;
    }
    return "";
  }

  // The Now line's "Working on: …": the current step's own words when the agent gave them.
  function nowDoing() {
    for (var i = events.length - 1; i >= 0; i--) {
      var ev = events[i];
      if (ev.kind === "progress") {
        var cur = ev.detail && typeof ev.detail.current === "string" ? ev.detail.current : "";
        return cur ? cur + " (" + ev.title + ")" : ev.title;
      }
      if (isPart(ev)) return ev.title;
    }
    return "";
  }

  // The steps of an ordinary build: [{key, label, cls, note, time}] and the index of the current one.
  function buildRailItems() {
    var rs = railState();
    var paused = build.status === "paused";
    var sliced = events.some(isPart);
    var items = [];
    rs.info.forEach(function (x, i) {
      var cls = "pending", note = "";
      // building parts run inside "Building" even when the agent never names a phase
      if (i < rs.cur) cls = x.has || (x.step.key === "phase" && sliced) ? "done" : "skipped";
      else if (i === rs.cur) {
        if (x.open && live()) cls = paused ? "paused" : "current";
        else if (build.status === "failed") cls = "failed";
        else cls = "done";
      }
      if (build.status === "succeeded" && x.step.key === "done" && build.demo_url) cls = "done";
      if (cls === "paused") note = "Paused (usage limit)";
      else if (x.step.key === "phase" && (cls === "current" || cls === "done")) note = latestProgress();
      var secs = x.secs + (cls === "current" ? sinceFetch() : 0);
      var time = x.has ? c.fmtDuration(secs) : (cls === "skipped" ? "—" : "");
      items.push({ key: x.step.key, label: x.step.label, cls: cls, note: note, time: time });
    });
    return { items: items, cur: rs.cur };
  }

  // The steps of a repo change, from its state (never from the events alone: "Plan" has no stage of its own).
  function repoRailItems() {
    var rc = build.repo_change, st = rc.state, status = build.status;
    var stages = (build.timers && build.timers.stages) || [];
    var paused = status === "paused";
    var cur;
    if (status === "succeeded") cur = 6;
    else if (status === "failed" || status === "cancelled") {
      var at = REPO_STAGE_STEP[failedStage()];
      cur = at === undefined ? (rc.plan_version ? 3 : 1) : at;
    }
    else if (st === "planning") cur = status === "queued" ? 0 : 1;
    else if (st === "awaiting_approval") cur = 3;
    else if (st === "working") cur = 4;
    else if (st === "testing") cur = 5;
    else cur = 6;
    var items = [];
    REPO_RAIL.forEach(function (step, i) {
      var segs = stages.filter(function (sg) { return step.stages.indexOf(sg.stage) >= 0; });
      var secs = segs.reduce(function (n, sg) { return n + (sg.seconds || 0); }, 0);
      var cls = "pending", note = "";
      if (i < cur) cls = "done";
      else if (i === cur) {
        if (status === "succeeded") cls = "done";
        else if (status === "failed") cls = "failed";
        else if (status === "cancelled") cls = "skipped";
        else cls = paused ? "paused" : "current";
      }
      if (cls === "paused") note = "Paused (usage limit)";
      else if (cls === "current" && status === "queued" && i > 0) note = "Waiting for a slot";
      else if (cls === "current" && i === 3) note = "Needs an editor";
      var open = segs.some(function (sg) { return !sg.ended_at; });
      if (cls === "current" || cls === "paused") secs += open ? sinceFetch() : 0;
      items.push({ key: step.key, label: step.label, cls: cls, note: note,
                   time: segs.length ? c.fmtDuration(secs) : "" });
    });
    return { items: items, cur: cur };
  }

  function renderRail() {
    var rail = document.getElementById("stage-rail");
    c.clear(rail);
    var model = isRepo() ? repoRailItems() : buildRailItems();
    var items = model.items;
    var current = null, doneCount = 0;
    items.forEach(function (x, i) {
      if (i === model.cur && model.cur >= 0) current = { i: i, cls: x.cls, label: x.label, time: x.time };
      if (x.cls === "done") doneCount += 1;
      rail.appendChild(el("li", { class: "rail-step rail-" + x.cls, testid: "stage-" + x.key,
                                  dataset: { state: x.cls }, "aria-current": x.cls === "current" ? "step" : null }, [
        el("span", { class: "rail-label", text: x.label }),
        el("span", { class: "rail-time", testid: "stage-time-" + x.key, text: x.time }),
        x.note ? el("span", { class: "rail-note", text: x.note }) : null,
      ]));
    });
    // M1: the phone's compact line ("Step 5 of 7 · Building · 8m 20s")
    var summary = document.getElementById("rail-summary");
    var n = items.length;
    if (!current) summary.textContent = "Getting ready";
    else if (build.status === "succeeded") {
      summary.textContent = doneCount >= n ? "Done · all " + n + " steps"
        : "Done · " + doneCount + " of " + n + " steps (" + (n - doneCount) + " not needed)";
    }
    else if (current.cls === "failed") summary.textContent = "Stopped at step " + (current.i + 1) + " of " + n + " · " + current.label;
    else summary.textContent = "Step " + (current.i + 1) + " of " + n + " · " +
      (current.cls === "paused" ? "Paused (usage limit)" : current.label) + (current.time ? " · " + current.time : "");
  }

  // H3: what is happening, and whether anything is needed from the person.
  // Round 2 R3: the sentences of a repo change that differ from a build's (null = use the build's).
  function repoNowText() {
    var rc = build.repo_change, editor = c.isEditor();
    if (build.status === "awaiting_approval") {
      return { tone: "amber", text: editor ? "The plan is ready — an editor needs to approve it below."
                                           : "The plan is ready — waiting for an editor to approve it." };
    }
    if (build.status === "publishing") {
      return rc.publish_error
        ? { tone: "amber", text: "code0 couldn't open the pull request yet — see below." }
        : { tone: "", text: "code0 is pushing branch " + rc.branch + " and opening the pull request." };
    }
    if (build.status === "running" && rc.state === "planning") {
      return { tone: "", text: "code0 is reading the repository and writing a plan." };
    }
    return null;
  }

  function nowText() {
    var editor = c.isEditor();
    var repoNow = isRepo() ? repoNowText() : null;
    if (repoNow) return repoNow;
    var pending = (build.cards || []).some(function (cd) { return cd.status === "pending"; });
    if (build.status === "waiting" || (build.status === "intake" && pending)) {
      return { tone: "amber", text: editor ? "code0 is waiting for your answer below."
                                           : "code0 is waiting for an editor to answer below." };
    }
    if (build.status === "intake") return { tone: "quiet", text: "code0 is preparing a few questions…" };
    if (build.status === "queued") {
      var pos = build.queue_position || 1;
      var ahead = pos - 1;
      return { tone: "quiet", text: "Waiting for a free slot — " +
        (ahead <= 0 ? "yours is next" : ahead + " build" + (ahead === 1 ? "" : "s") + " ahead of yours") +
        ". It starts automatically." };
    }
    if (build.status === "paused") {
      return { tone: "amber", text: "Claude's usage limit was reached. code0 carries on by itself" +
        (build.paused_until ? " at about " + c.fmtClock(build.paused_until) : " once the limit resets") +
        " — nothing to do." };
    }
    if (build.status === "running") {
      var since = lastEventAt ? (Date.now() - lastEventAt) / 1000 : 0;
      if (lastEventAt && since > STALE_S) {
        return { tone: "quiet", text: "No news for " + Math.floor(since / 60) + " min — code0 is still working " +
          "(long steps like running tests can be quiet)." };
      }
      var notify = !!(build.notify && c.state.me && c.state.me.notify_available);
      var doing = nowDoing() || lastStageTitle() || "getting started";
      return { tone: "", text: "Working on: " + doing + ". Nothing needed from you — you can close this page" +
        (notify ? "; we'll message you in Slack if we need you." : " and come back later."),
        updated: lastEventAt ? " Updated " + agoShort(since) + "." : "" };
    }
    return null;
  }

  function agoShort(s) {
    if (s < 10) return "just now";
    if (s < 60) return Math.floor(s) + "s ago";
    return Math.floor(s / 60) + "m ago";
  }

  function lastStageTitle() {
    for (var i = events.length - 1; i >= 0; i--) if (events[i].kind === "stage") return events[i].title;
    return "";
  }

  // Round 2: the visible sentence is not a live region; the sr-only announcer gets the sentence only when
  // its tone or the build status changes (never per progress step, never per "No news for N min" minute).
  // A change is spoken once it has held for NOW_SETTLE_MS, so the history replay on load (many events in
  // a burst) settles silently into the baseline instead of being read out.
  var NOW_SETTLE_MS = 1500;
  var nowKey = null, nowSpokenKey = null, nowTimer = null;
  function settleNow() {
    nowTimer = null;
    if (nowKey === null || nowKey === nowSpokenKey) return;
    var first = nowSpokenKey === null;
    nowSpokenKey = nowKey;
    if (!first) c.announce(document.getElementById("now-announcer"), document.getElementById("now-text").textContent);
  }

  function renderNow() {
    var line = document.getElementById("now-line");
    var text = document.getElementById("now-text");
    var updated = document.getElementById("now-updated");
    var now = build ? nowText() : null;
    line.hidden = !now;
    var key = now ? build.status + "|" + now.tone : null;
    if (key === null && build) {
      // finished: whatever goes live next (a retry) is a change worth announcing
      clearTimeout(nowTimer);
      nowTimer = null;
      nowKey = null;
      nowSpokenKey = "terminal";
    } else if (key !== nowKey) {
      nowKey = key;
      clearTimeout(nowTimer);
      nowTimer = setTimeout(settleNow, NOW_SETTLE_MS);
    }
    if (!now) { text.textContent = ""; updated.textContent = ""; return; }
    if (text.textContent !== now.text) text.textContent = now.text;
    updated.textContent = now.updated || "";
    line.dataset.tone = now.tone;
    line.dataset.status = build.status;
  }

  // ---- needs-you cards -----------------------------------------------------------------------
  function openCards() {
    return (build.cards || []).filter(function (cd) { return cd.status === "pending" || cd.status === "error"; });
  }

  function renderCards() {
    var box = document.getElementById("needs-you");
    var cards = openCards();
    var keep = {};
    cards.forEach(function (cd) {
      keep[cd.id] = true;
      var existing = cardNodes[cd.id];
      if (existing && existing.status === cd.status) return;  // keep in-progress selections
      var node = cardView(cd);
      if (existing) box.replaceChild(node, existing.node);
      else box.appendChild(node);
      cardNodes[cd.id] = { status: cd.status, node: node, deadline: cd.deadline_at };
    });
    Object.keys(cardNodes).forEach(function (id) {
      if (!keep[id]) { cardNodes[id].node.remove(); delete cardNodes[id]; }
    });
    box.hidden = cards.length === 0;
    tickCountdowns();
  }

  // M4/M5: single-select = radiogroup of role=radio chips (roving tabindex, arrow keys); multi-select =
  // group of aria-pressed toggles. Suggested (default) options start selected for editors.
  function chipGroup(q, editor, labelId) {
    var multi = !!q.multi;
    var selected = {};
    var chips = el("div", { class: "chips", role: multi ? "group" : "radiogroup", "aria-labelledby": labelId });
    var buttons = [];
    var opts = q.options || [];
    var defaults = opts.filter(function (o) { return o.default; }).map(function (o) { return o.label; });
    if (!multi) defaults = defaults.slice(0, 1);
    if (editor) defaults.forEach(function (l) { selected[l] = true; });

    function sync() {
      buttons.forEach(function (b) {
        var on = !!selected[b.dataset.label];
        b.setAttribute(multi ? "aria-pressed" : "aria-checked", on ? "true" : "false");
      });
      if (!multi) {
        var any = buttons.some(function (b) { return selected[b.dataset.label]; });
        buttons.forEach(function (b, i) {
          b.tabIndex = (selected[b.dataset.label] || (!any && i === 0)) ? 0 : -1;
        });
      }
    }
    function choose(label) {
      if (multi) {
        if (selected[label]) delete selected[label]; else selected[label] = true;
      } else {
        Object.keys(selected).forEach(function (k) { delete selected[k]; });
        selected[label] = true;
      }
      sync();
      chips.removeAttribute("aria-invalid");
      var note = chips.parentNode && chips.parentNode.querySelector(".question-error");
      if (note) note.hidden = true;
    }
    opts.forEach(function (opt) {
      var attrs = { type: "button", class: "chip", testid: "option-chip", disabled: !editor,
                    dataset: { question: q.id, label: opt.label } };
      if (!multi) attrs.role = "radio";
      var chip = el("button", attrs, [
        el("span", { class: "chip-label", text: opt.label }),
        opt.default ? el("span", { class: "chip-suggested", text: "suggested" }) : null,
        opt.description ? el("span", { class: "chip-desc", text: opt.description }) : null,
      ]);
      chip.addEventListener("click", function () { choose(opt.label); });
      buttons.push(chip);
      chips.appendChild(chip);
    });
    if (!multi) {
      chips.addEventListener("keydown", function (ev) {
        var i = buttons.indexOf(document.activeElement);
        if (i < 0) return;
        var next = null;
        if (ev.key === "ArrowRight" || ev.key === "ArrowDown") next = (i + 1) % buttons.length;
        else if (ev.key === "ArrowLeft" || ev.key === "ArrowUp") next = (i - 1 + buttons.length) % buttons.length;
        else if (ev.key === "Home") next = 0;
        else if (ev.key === "End") next = buttons.length - 1;
        if (next === null) return;
        ev.preventDefault();
        choose(buttons[next].dataset.label);
        buttons[next].focus();
      });
    }
    sync();
    return { node: chips, selected: selected, buttons: buttons };
  }

  function cardView(cd) {
    var editor = c.isEditor();
    var isIntake = cd.source === "intake";
    var header = isIntake ? "Round " + cd.round + " of the questions" : "The build needs you";
    var node = el("article", { class: "card needs-card", testid: "needs-you-card",
                               dataset: { cardId: cd.id, source: cd.source, status: cd.status } });
    node.appendChild(el("h2", { class: "needs-title", tabindex: "-1", text: header }));
    if (cd.status === "error") {
      node.appendChild(el("p", { class: "form-error", text: "code0 couldn't prepare the next questions." }));
      if (cd.error) node.appendChild(el("p", { class: "muted small", text: cd.error }));
      if (editor) {
        var retry = el("button", { type: "button", class: "btn btn-primary", testid: "intake-retry", text: "Retry" });
        retry.addEventListener("click", async function () {
          retry.disabled = true;
          try {
            await c.api("POST", "/api/builds/" + encodeURIComponent(buildId) + "/intake/retry");
            node.appendChild(el("p", { class: "muted small", role: "status", text: "Trying again…" }));
            scheduleRefresh();
          } catch (e) {
            retry.disabled = false;
            node.appendChild(el("p", { class: "form-error", role: "alert", text: e.message }));
          }
        });
        node.appendChild(retry);
      }
      return node;
    }
    if (isIntake && cd.ack) node.appendChild(el("p", { class: "ack", testid: "card-ack", text: cd.ack }));
    if (!isIntake && cd.context) node.appendChild(el("p", { class: "ack", testid: "card-context", text: cd.context }));

    var qviews = [];
    (cd.questions || []).forEach(function (q, qi) {
      var legendId = "q-" + cd.id + "-" + qi;
      var errId = legendId + "-error";
      var group = chipGroup(q, editor, legendId);
      var other = el("input", { type: "text", class: "other", maxlength: "500", placeholder: "Other…",
                                testid: "answer-other", "aria-label": "Other answer for: " + q.text,
                                disabled: !editor });
      var qerr = el("p", { class: "form-error question-error small", id: errId, testid: "question-error", hidden: true,
                           text: "Pick an option or type your own." });
      other.addEventListener("input", function () {
        if (other.value.trim()) { group.node.removeAttribute("aria-invalid"); qerr.hidden = true; }
      });
      node.appendChild(el("fieldset", { class: "question", testid: "card-question" }, [
        el("legend", { class: "q-text", id: legendId, text: q.text }),
        el("p", { class: "muted small", text: q.multi ? "Pick any that apply." : "Pick one." }),
        group.node, qerr, other,
      ]));
      qviews.push({ q: q, selected: group.selected, other: other, group: group, err: qerr });
    });

    if (cd.deadline_at) {
      node.appendChild(el("p", { class: "muted small countdown", testid: "answer-countdown",
                                 dataset: { deadline: cd.deadline_at } }));
    }
    var err = el("p", { class: "form-error", role: "alert", testid: "answer-error", hidden: true });
    node.appendChild(err);
    if (!editor) {
      node.appendChild(el("p", { class: "muted small", testid: "card-readonly",
                                 text: "View only — an editor answers these questions." }));
      return node;
    }
    var send = el("button", { type: "button", class: "btn btn-primary", testid: "answer-submit", text: "Send answers" });
    var decide = el("button", { type: "button", class: "btn", testid: "answer-default", text: "Let code0 decide" });
    async function submit(body) {
      send.disabled = decide.disabled = true;
      err.hidden = true;
      try {
        await c.api("POST", "/api/builds/" + encodeURIComponent(buildId) + "/questions/" +
                    encodeURIComponent(cd.id) + "/answer", body);
        node.classList.add("sent");
        node.appendChild(el("p", { class: "muted small", testid: "answer-sent", role: "status", text: "Thanks — sent." }));
        focusNext = "answer";
        scheduleRefresh();
      } catch (e) {
        err.textContent = e.status === 409 ? "This card was already answered." : e.message;
        err.hidden = false;
        send.disabled = decide.disabled = false;
        if (e.status === 409) scheduleRefresh();
      }
    }
    send.addEventListener("click", function () {
      var answers = [], firstBad = null;
      qviews.forEach(function (v) {
        var sel = Object.keys(v.selected);
        var other = v.other.value.trim();
        var bad = !sel.length && !other;
        if (bad) {
          v.group.node.setAttribute("aria-invalid", "true");
          v.group.node.setAttribute("aria-describedby", v.err.id);
          v.err.hidden = false;
          if (!firstBad) firstBad = v;
        }
        var a = { question_id: v.q.id, selected: sel };
        if (other) a.other = other;
        answers.push(a);
      });
      if (firstBad) {
        err.textContent = "Pick an option or type your own for each question marked below.";
        err.hidden = false;
        (firstBad.group.buttons[0] || firstBad.other).focus();
        return;
      }
      submit({ answers: answers });
    });
    decide.addEventListener("click", function () { submit({ let_code0_decide: true }); });
    node.appendChild(el("div", { class: "row" }, [send, decide]));
    return node;
  }

  function tickCountdowns() {
    document.querySelectorAll(".countdown").forEach(function (p) {
      var dl = p.dataset.deadline;
      var left = (c.parseTime(dl) - Date.now()) / 1000;
      p.textContent = "If nobody answers by " + c.fmtClock(dl) + ", code0 will use the suggested answers" +
        (left > 0 ? " (in " + c.fmtDuration(left) + ")." : " (any moment now).");
    });
  }

  // ---- brief / history / result --------------------------------------------------------------
  function renderBrief() {
    var box = document.getElementById("brief");
    var bodyEl = document.getElementById("brief-body");
    if (!build.brief) { box.hidden = true; return; }
    box.hidden = false;
    c.clear(bodyEl);
    bodyEl.appendChild(el("h3", { testid: "brief-title", text: build.title || "" }));
    bodyEl.appendChild(el("div", { class: "brief-text", testid: "brief-text", text: build.brief }));
    if (build.phase1_path) {
      bodyEl.appendChild(el("p", { class: "phase1" }, [el("strong", { text: "Phase 1 delivers: " }), build.phase1_path]));
    }
    if ((build.assumptions || []).length) {
      bodyEl.appendChild(el("ul", { class: "assumptions", testid: "brief-assumptions" },
        build.assumptions.map(function (a) { return el("li", { text: "Assumed: " + a }); })));
    }
  }

  function renderHistory() {
    var box = document.getElementById("qa-history");
    var bodyEl = document.getElementById("qa-body");
    var done = (build.cards || []).filter(function (cd) { return cd.status === "answered" || cd.status === "assumed"; });
    box.hidden = done.length === 0;
    c.clear(bodyEl);
    done.forEach(function (cd) {
      var byId = {};
      (cd.answers || []).forEach(function (a) { byId[a.question_id] = a; });
      var who = cd.status === "assumed" ? "assumed — nobody answered in time"
        : (cd.answered_by && cd.answered_by.name ? "answered by " + cd.answered_by.name : "answered");
      var head = cd.source === "intake" ? "Round " + cd.round : "During the build";
      var items = (cd.questions || []).map(function (q) {
        var a = byId[q.id] || {};
        var chosen = (a.selected || []).slice();
        if (a.other) chosen.push("Other: " + a.other);
        return el("li", {}, [
          el("span", { class: "q-text", text: q.text }), " → ",
          el("strong", { text: chosen.join(", ") || "(no answer)" }),
          a.assumed ? el("span", { class: "muted small", text: " (assumed)" }) : null,
        ]);
      });
      bodyEl.appendChild(el("div", { class: "qa-card", testid: "qa-card" }, [
        el("p", { class: "small muted" }, [el("strong", { text: head }), " · " + who]),
        el("ul", {}, items),
      ]));
    });
  }

  // The plan card (repo changes): re-rendered only when what it shows changed, so typed feedback survives.
  var planKey = null;
  var planCtx = {
    update: function (b, focus) {
      build = b;
      fetchedAt = Date.now();
      if (focus) focusNext = focus;
      render();
      schedulePoll();
      scheduleRefresh();
    },
    reload: function () { load(); },
  };

  function renderPlan() {
    var box = document.getElementById("repo-plan");
    if (!isRepo()) { box.hidden = true; return; }
    var key = window.code0repo.planSignature(build);
    if (key === planKey) return;
    planKey = key;
    c.clear(box);
    var card = window.code0repo.planCard(build, planCtx);
    if (card) box.appendChild(card);
    box.hidden = !card;
  }

  function cancelledBy() {
    for (var i = events.length - 1; i >= 0; i--) if (events[i].kind === "cancelled") return events[i].title;
    return "Cancelled";
  }

  function failedStage() {
    for (var i = events.length - 1; i >= 0; i--) {
      if (events[i].kind === "failed" && events[i].detail && events[i].detail.stage) return events[i].detail.stage;
    }
    return build.stage;
  }

  function resultSignature() {
    if (isRepo()) {
      var rc = build.repo_change;
      return JSON.stringify(["repo", build.status, build.failure_reason, build.failure_kind, build.output_tail, build.stage,
        c.isEditor(), build.status === "cancelled" ? cancelledBy() : "",
        [rc.state, rc.pr, rc.tests, rc.summary, rc.risks, rc.shots, rc.shots_note, rc.preview_url, rc.ci, rc.watch_note,
         rc.watching, rc.publish_error, rc.can_publish, rc.repo_full_name]]);
    }
    var pd = build.partial_demo;
    return JSON.stringify([build.status, build.demo_url, build.result_summary, build.failure_reason,
      build.output_tail, build.stage, build.can_retry, build.retry_count, build.max_retries,
      pd ? [pd.url, pd.sha, pd.subject] : null, (build.hints || []).length, c.isEditor(),
      build.status === "cancelled" ? cancelledBy() : ""]);
  }

  function copyLink(abs) {
    var copy = el("button", { type: "button", class: "btn", testid: "copy-demo-link", text: "Copy link" });
    var holder = el("div", { class: "copy-fallback", testid: "copy-demo-fallback", hidden: true });
    copy.addEventListener("click", async function () {
      try {
        if (!navigator.clipboard) throw new Error("no clipboard");
        await navigator.clipboard.writeText(abs);
        copy.textContent = "Copied";
      } catch (e) {
        // M14: no clipboard → a read-only, preselected field to copy from
        c.clear(holder);
        var input = el("input", { type: "text", readonly: "readonly", id: "copy-demo-url", value: abs,
                                  testid: "copy-demo-url" });
        holder.appendChild(el("label", { class: "label small", for: "copy-demo-url", text: "Copy it from here" }));
        holder.appendChild(input);
        holder.hidden = false;
        input.focus();
        input.select();
      }
    });
    return { button: copy, fallback: holder };
  }

  function renderResult() {
    var key = resultSignature();
    if (key === resultKey) return;  // unchanged: keep what the person is typing
    resultKey = key;
    var box = document.getElementById("result");
    c.clear(box);
    if (isRepo()) { renderRepoResult(box); return; }
    if (build.status === "succeeded") {
      var panel = el("section", { class: "card result-ok", testid: "result-ok" });
      panel.appendChild(el("h2", { tabindex: "-1", text: build.demo_url ? "Your demo is ready" : "Build finished" }));
      var summary = (build.result_summary || "").split("\n")
        .filter(function (ln) { return !/^\s*CODE0_[A-Z_]+/.test(ln); }).join("\n").trim();
      if (summary) panel.appendChild(el("p", { class: "brief-text", testid: "result-summary", text: summary }));
      // Phase 5: demo_url is the absolute demos-origin URL (a relative /apps/ path still works: the service redirects)
      var demo = c.safeHref(build.demo_url);
      if (demo) {
        var cl = copyLink(/^https?:\/\//i.test(demo) ? demo : window.location.origin + demo);
        panel.appendChild(el("div", { class: "row" }, [
          el("a", { href: demo, target: "_blank", rel: "noopener", class: "btn btn-primary btn-big",
                    testid: "demo-link", text: "Open demo" }),
          cl.button,
        ]));
        panel.appendChild(cl.fallback);
      }
      var earlier = hintHistory();
      if (earlier) panel.appendChild(earlier);
      box.appendChild(panel);
    } else if (build.status === "failed") {
      box.appendChild(failurePanel());
    } else if (build.status === "cancelled") {
      var cancelled = el("section", { class: "card result-cancelled", testid: "cancelled" }, [
        el("h2", { tabindex: "-1", text: cancelledBy() }),
      ]);
      var cancelledHist = hintHistory();
      if (cancelledHist) cancelled.appendChild(cancelledHist);
      box.appendChild(cancelled);
    } else if (build.partial_demo || (build.hints || []).length) {
      // being retried: the last version that passed its checks stays available
      var r = el("section", { class: "card result-retrying", testid: "retrying" }, [
        el("h2", { tabindex: "-1", text: build.retry_count ? "Retry " + build.retry_count + " in progress" : "Working on it" }),
      ]);
      var pd2 = partialDemo();
      if (pd2) r.appendChild(pd2);
      var hist2 = hintHistory();
      if (hist2) r.appendChild(hist2);
      box.appendChild(r);
    }
  }

  function renderRepoResult(box) {
    var rc = build.repo_change;
    if (build.status === "publishing") {
      box.appendChild(window.code0repo.publishPanel(build, planCtx));
    } else if (build.status === "succeeded") {
      box.appendChild(window.code0repo.prPanel(build));
    } else if (build.status === "failed") {
      box.appendChild(failurePanel());
    } else if (build.status === "cancelled") {
      var cancelled = el("section", { class: "card result-cancelled", testid: "cancelled" }, [
        el("h2", { tabindex: "-1", text: cancelledBy() })]);
      if (rc.pr) {
        var url = c.safeHttpUrl(rc.pr.url);
        cancelled.appendChild(el("p", { class: "small", testid: "cancelled-pr" }, [
          "Pull request #" + rc.pr.number + " was already opened. ",
          url ? el("a", { href: url, target: "_blank", rel: "noopener", text: "Open it on GitHub" }) : null]));
      }
      box.appendChild(cancelled);
    }
  }

  // H11: reason → what you can do → (collapsed) technical details.
  function failurePanel() {
    var tail = (build.output_tail || "").split("\n").slice(-40).join("\n");
    var stage = failedStage();
    var f = el("section", { class: "card result-failed", testid: "failure" }, [
      el("h2", { tabindex: "-1", text: "This build didn't finish" }),
      el("p", { class: "failure-reason", testid: "failure-reason", text: build.failure_reason || "Something went wrong." }),
      stage ? el("p", { class: "muted small", testid: "failure-stage", text: "It stopped while: " + c.stagePhrase(stage) })
            : null,
    ]);
    var actions = el("div", { class: "failure-actions", testid: "failure-actions" }, [el("h3", { text: "What you can do" })]);
    if (isRepo()) {
      actions.appendChild(el("p", { class: "small", testid: "failure-new-change" }, [
        el("a", { href: "/?repo=" + encodeURIComponent(build.repo_change.repo_full_name), class: "btn btn-primary",
                  testid: "start-new-change", text: "Start a new change" })]));
    } else {
      var pd = partialDemo();
      if (pd) actions.appendChild(pd);
      actions.appendChild(hintRetry());
      actions.appendChild(el("p", { class: "small", testid: "failure-new-build" }, [
        "Or ", el("a", { href: "/", text: "start a new build" }), " with a fresh idea."]));
    }
    f.appendChild(actions);
    var hist = isRepo() ? null : hintHistory();
    if (hist) f.appendChild(hist);
    if (tail.trim()) {
      f.appendChild(el("details", { class: "failure-tech", testid: "failure-tech" }, [
        el("summary", { text: "Technical details (last output)" }),
        el("pre", { class: "tail", testid: "output-tail", text: tail }),
      ]));
    }
    return f;
  }

  // "scaffold: FastAPI skeleton" / "phase-1: rooms list" → the words after the prefix (a conventional
  // prefix or a phase-N/iterate-N milestone prefix); a prefix-only subject is kept whole.
  function plainSubject(subject) {
    var s = String(subject || "").replace(/\s+/g, " ").trim();
    var stripped = s.replace(/^[\w-]+(\([^)]*\))?!?:\s*/, "").trim();
    return stripped || s;
  }

  // "Open partial demo" (spec/ui.md → Phase 3) — null without a partial demo.
  function partialDemo() {
    var pd = build.partial_demo;
    if (!pd || !pd.url) return null;
    var url = new RegExp("^https?://[^/]+/apps/" + buildId.replace(/[^A-Za-z0-9_-]/g, "\\$&") + "/$").test(pd.url) ? pd.url : "/apps/" + encodeURIComponent(buildId) + "/";
    var sha = String(pd.sha || "").slice(0, 7);
    return el("div", { class: "partial-demo", testid: "partial-demo" }, [
      el("p", { text: "The last version that passed its checks is still available." }),
      el("div", { class: "row" }, [
        el("a", { href: url, target: "_blank", rel: "noopener", class: "btn btn-primary",
                  testid: "partial-demo-link", text: "Open partial demo" }),
      ]),
      el("p", { class: "muted small", testid: "partial-demo-commit",
                text: "Saved version " + sha + (pd.subject ? " — " + plainSubject(pd.subject) : "") +
                      ". Later work is missing from it." }),
    ]);
  }

  // "Give a hint & retry" for editors; the plain reason when it isn't possible.
  function hintRetry() {
    var max = build.max_retries || 0, used = build.retry_count || 0;
    if (!c.isEditor()) {
      return el("p", { class: "muted small", testid: "hint-retry-viewer",
                       text: "An editor can retry this build with a hint." });
    }
    var wrap = el("div", { class: "hint-retry", testid: "hint-retry" }, [el("h4", { text: "Give a hint & retry" })]);
    if (!build.can_retry) {
      wrap.appendChild(el("p", { class: "muted", testid: "hint-retry-unavailable",
        text: used >= max ? "This build has used its " + max + " retries — start a new build"
                          : "This build can't be retried right now." }));
      return wrap;
    }
    wrap.appendChild(el("p", { class: "muted small", text:
      "Tell code0 how to get unstuck. The same build continues from its last checkpoint; its earlier work is kept." }));
    wrap.appendChild(c.textForm({
      id: "hint-input", testidPrefix: "hint", label: "Your hint", labelHidden: true,
      placeholder: "e.g. Don't use a login — anyone with the link can edit",
      min: HINT_MIN, max: HINT_MAX, rows: 3, submitText: "Retry with this hint", busyText: "Retrying…",
      lengthError: "Write a hint of " + HINT_MIN + " to " + HINT_MAX + " characters.",
      footNote: el("span", { class: "muted", testid: "hint-attempt", text: "Retry " + (used + 1) + " of " + max }),
      onSubmit: async function (hint, ctl) {
        try {
          var b = await c.api("POST", "/api/builds/" + encodeURIComponent(buildId) + "/retry", { hint: hint });
          build = b;
          fetchedAt = Date.now();
          focusNext = "retry";
          render();
          connect();      // the timeline continues on this page
          schedulePoll();
        } catch (e) {
          ctl.fail(e.message);
          if (e.status === 409) scheduleRefresh();
        }
      },
    }));
    return wrap;
  }

  // "Earlier attempts": every hint with who/when and the failure it answered.
  function hintHistory() {
    var hints = build.hints || [];
    if (!hints.length) return null;
    var items = hints.map(function (h, i) {
      return el("li", { class: "hint-entry", testid: "hint-entry" }, [
        el("p", { class: "small muted" }, [
          el("strong", { text: "Retry " + (i + 1) }),
          " · " + (h.by_name || "someone") + (h.at ? " · " + c.fmtClock(h.at) : ""),
        ]),
        el("p", { class: "hint-text", testid: "hint-text", text: h.hint || "" }),
        h.failure_reason ? el("p", { class: "small muted", testid: "hint-failure",
                                     text: "Failed: " + h.failure_reason }) : null,
      ]);
    });
    return el("details", { class: "hint-history", testid: "hint-history", open: true }, [
      el("summary", { text: "Earlier attempts (" + hints.length + ")" }),
      el("ol", { class: "hint-list" }, items),
    ]);
  }

  // ---- Phase 4: a living project -------------------------------------------------------------
  var REQUEST_MIN = 3, REQUEST_MAX = 4000;
  var livingKeys = { code: null, iterate: null };
  var rootIdea = null, rootIdeaAsked = false;
  var exportLocal = null;     // the newest export we started or polled (fresher than build.exports)
  var exportWatching = null;  // export id being polled every 2 s
  var exportPoll = null;
  var exportErr = "";         // the last start-export refusal (plain sentence)
  var exportErrZer0 = "";     // Zer0's own sentence for it, when it gave one (detail.zer0)
  var historyOpen = false;    // the live page's collapsed revision history

  function enc(v) { return encodeURIComponent(v); }

  function lineageBusy() {
    return (build.lineage || []).some(function (e) { return e.id !== build.id && !c.isTerminal(e.status); });
  }

  // M3: "Revision 2 · ← Revision 1" + the change request in quotes; "Started from Slack" for MCP builds.
  function renderRevision() {
    var line = document.getElementById("revision-line");
    var label = document.getElementById("revision-label");
    var request = document.getElementById("revision-request");
    var rev = build.revision || 1;
    document.getElementById("origin-slack").hidden = build.origin !== "mcp";
    c.clear(label);
    if (rev > 1) {
      label.appendChild(el("strong", { text: "Revision " + rev }));
      if (build.parent_build_id) {
        var parent = (build.lineage || []).filter(function (e) { return e.id === build.parent_build_id; })[0];
        label.appendChild(document.createTextNode(" · "));
        label.appendChild(el("a", { href: "/b/" + enc(build.parent_build_id), testid: "revision-parent-link",
                                    text: "← Revision " + (parent && parent.revision ? parent.revision : rev - 1) }));
      }
    }
    request.textContent = rev > 1 && build.change_request ? "“" + build.change_request + "”" : "";
    request.hidden = !request.textContent;
    label.hidden = rev <= 1;
    line.hidden = rev <= 1 && build.origin !== "mcp";
  }

  function renderLiving() {
    if (isRepo()) { document.getElementById("living").hidden = true; return; }
    var terminal = c.isTerminal(build.status);
    var show = (build.lineage || []).length > 1 || (terminal && !!build.download_url);
    document.getElementById("living").hidden = !show;
    if (!show) return;
    renderCodeActions(terminal);
    renderIterate(terminal);
    var ex = latestExport();
    if (ex && (ex.status === "pending" || ex.status === "running") && exportWatching !== ex.id) watchExport(ex.id);
    if ((build.revision || 1) > 1 && !rootIdeaAsked) fetchRootIdea();
  }

  // ---- Get the code: Download repo + Export to GitHub ----
  function latestExport() {
    var fromBuild = (build.exports || [])[0] || null;
    if (!exportLocal) return fromBuild;
    if (!fromBuild) return exportLocal;
    if (fromBuild.id === exportLocal.id) {
      var fin = function (x) { return x.status === "done" || x.status === "failed"; };
      return fin(fromBuild) && !fin(exportLocal) ? fromBuild : exportLocal;
    }
    return String(exportLocal.created_at || "") >= String(fromBuild.created_at || "") ? exportLocal : fromBuild;
  }

  function exportBusy(ex) { return !!ex && (ex.status === "pending" || ex.status === "running"); }

  function renderCodeActions(terminal, force) {
    var area = document.getElementById("living-code");
    var ex = latestExport();
    var key = JSON.stringify([terminal, build.download_url, build.github_available, c.isEditor(), ex, exportErr, exportErrZer0]);
    if (key === livingKeys.code && !force) return;
    livingKeys.code = key;
    c.clear(area);
    var download = c.safeAppUrl(build.download_url);
    if (!terminal || !download) return;
    area.appendChild(el("h2", { text: "Get the code" }));
    var actions = el("div", { class: "living-actions" }, [
      el("a", { href: download, class: "btn", testid: "download-repo", download: "", text: "Download repo" }),
    ]);
    if (c.isEditor() && build.github_available) actions.appendChild(exportButton(ex));
    area.appendChild(actions);
    if (c.isEditor() && !build.github_available) {
      area.appendChild(el("p", { class: "muted small", testid: "export-unavailable",
                                 text: "Connect GitHub for your team in Zer0 to export." }));
    }
    var line = exportStatusLine(ex);
    if (line) area.appendChild(line);
    if (exportErr) {
      area.appendChild(el("p", { class: "form-error", testid: "export-error", role: "alert" },
        [exportErr, exportErrZer0 ? el("span", { class: "muted small error-zer0", testid: "export-error-zer0",
                                                 text: " " + exportErrZer0 }) : null]));
    }
  }

  function exportButton(ex) {
    var busy = exportBusy(ex);
    var btn = el("button", { type: "button", class: "btn", testid: "export-github", disabled: busy,
      text: busy ? "Exporting…" : (ex && ex.status === "done" ? "Export again" : "Export to GitHub") });
    btn.addEventListener("click", function () { startExport(btn); });
    return btn;
  }

  function exportStatusLine(ex) {
    if (!ex) return null;
    if (exportBusy(ex)) {
      return el("p", { class: "muted export-status", testid: "export-status", role: "status",
                       text: "Exporting to GitHub…" });
    }
    if (ex.status === "done") {
      var url = c.safeHttpUrl(ex.repo_url);
      var name = ex.repo_full_name || "GitHub";
      return el("p", { class: "export-status ok-line", testid: "export-status" }, [
        "Exported to ",
        url ? el("a", { href: url, target: "_blank", rel: "noopener", testid: "export-link", text: name })
            : el("span", { testid: "export-link", text: name }),
        ex.pushed_sha ? el("span", { class: "muted small", testid: "export-sha",
                                     text: " · version " + String(ex.pushed_sha).slice(0, 7) }) : null,
      ]);
    }
    if (ex.status === "failed") {
      return el("p", { class: "form-error export-status", testid: "export-failed", role: "alert",
                       text: ex.error || "The export to GitHub failed." });
    }
    return null;
  }

  async function startExport(btn) {
    btn.disabled = true;
    btn.textContent = "Exporting…";
    exportErr = "";
    exportErrZer0 = "";
    try {
      var res = await c.api("POST", "/api/builds/" + enc(buildId) + "/export/github", {});
      exportLocal = res && res.export ? res.export : null;
      if (exportLocal) watchExport(exportLocal.id);
    } catch (e) {
      exportErr = e.message;
      exportErrZer0 = e.detail && typeof e.detail.zer0 === "string" ? e.detail.zer0 : "";
      if (e.status === 409) scheduleRefresh();
    }
    renderCodeActions(c.isTerminal(build.status), true);
  }

  function watchExport(id) {
    clearTimeout(exportPoll);
    exportWatching = id;
    async function tickExport() {
      if (exportWatching !== id) return;
      try {
        var ex = await c.api("GET", "/api/builds/" + enc(buildId) + "/exports/" + enc(id));
        exportLocal = ex;
        renderCodeActions(c.isTerminal(build.status), true);
        if (ex.status === "done" || ex.status === "failed") { exportWatching = null; return; }
      } catch (e) {
        if (e.status === 401 || e.status === 404) { exportWatching = null; return; }
        // a network hiccup: keep polling
      }
      exportPoll = setTimeout(tickExport, 2000);
    }
    exportPoll = setTimeout(tickExport, 2000);
  }

  // ---- Ask for a change (the iterate chat) ----
  function fetchRootIdea() {
    rootIdeaAsked = true;
    var root = (build.lineage || [])[0];
    if (!root || root.id === build.id) return;
    c.api("GET", "/api/builds/" + enc(root.id)).then(function (d) {
      rootIdea = d && d.idea ? d.idea : null;
      livingKeys.iterate = null;
      renderIterate(c.isTerminal(build.status));
    }).catch(function () { /* the title stands in for it */ });
  }

  function originalIdea() {
    if ((build.revision || 1) === 1) return build.idea || build.title || "";
    return rootIdea || build.title || "The original build";
  }

  function entryStatus(status) {
    if (status === "succeeded") return { text: "Done", tone: "green" };
    return c.statusInfo({ status: status });
  }

  function historyList() {
    var ol = el("ol", { class: "iterate-history", testid: "iterate-history" });
    (build.lineage || []).forEach(function (entry) {
      var current = entry.id === build.id;
      var st = entryStatus(entry.status);
      var who = entry.created_by && entry.created_by.name ? entry.created_by.name : "someone";
      var first = (entry.revision || 1) === 1;
      var when = entry.created_at ? " · " + c.fmtClock(entry.created_at) : "";
      ol.appendChild(el("li", { class: "iterate-entry" + (current ? " is-current" : ""), testid: "iterate-entry",
                                "aria-current": current ? "true" : null, dataset: { id: entry.id, revision: String(entry.revision || 1) } }, [
        el("div", { class: "row between small tight" }, [
          el("span", {}, [
            el("strong", { text: "Revision " + (entry.revision || 1) + (current ? " (this page)" : "") }),
            first ? " · the original idea · " + who + when : when + " · " + who + " asked for:",
          ]),
          el("span", { class: "row tight" }, [
            el("span", { class: "badge badge-" + st.tone, testid: "iterate-entry-status", text: st.text }),
            current ? null
                    : el("a", { href: "/b/" + enc(entry.id), class: "btn btn-small", testid: "iterate-entry-link",
                                text: "Open revision " + (entry.revision || 1) }),
          ]),
        ]),
        el("p", { class: "msg", testid: "iterate-entry-text",
                  text: first ? originalIdea() : (entry.change_request || "") }),
      ]));
    });
    return ol;
  }

  function renderIterate(terminal) {
    var box = document.getElementById("iterate");
    var key = JSON.stringify([build.status, build.lineage, build.latest_revision_id, build.can_iterate,
                              !!build.download_url, c.isEditor(), rootIdea]);
    if (key === livingKeys.iterate) return;  // unchanged: keep what the person is typing
    livingKeys.iterate = key;
    var old = box.querySelector("#iterate-input");
    var typed = old ? old.value : "";
    c.clear(box);
    if (!terminal) {
      // live: the history is secondary — a collapsed "Revision history"
      var toggle = el("button", { type: "button", class: "disclosure-btn", "aria-expanded": historyOpen ? "true" : "false",
                                  "aria-controls": "iterate-body", testid: "iterate-toggle",
                                  text: "Revision history (" + (build.lineage || []).length + ")" });
      var body = el("div", { id: "iterate-body", hidden: !historyOpen }, [historyList(),
        el("p", { class: "muted small", testid: "iterate-wait",
                  text: "You can ask for the next change once this revision has finished." })]);
      toggle.addEventListener("click", function () {
        historyOpen = toggle.getAttribute("aria-expanded") !== "true";
        c.setOpen(toggle, historyOpen);
      });
      box.appendChild(el("h2", { class: "disclosure" }, [toggle]));
      box.appendChild(body);
      return;
    }
    box.appendChild(el("h2", { text: "Ask for a change" }));
    box.appendChild(historyList());
    var latestId = build.latest_revision_id || build.id;
    if (latestId !== build.id) {
      var latest = (build.lineage || []).filter(function (e) { return e.id === latestId; })[0] || {};
      box.appendChild(el("p", { class: "muted", testid: "iterate-continues" }, [
        "Changes continue on ",
        el("a", { href: "/b/" + enc(latestId), testid: "iterate-latest-link",
                  text: "revision " + (latest.revision || "") }),
      ]));
      return;
    }
    if (!c.isEditor()) {
      box.appendChild(el("p", { class: "muted small", testid: "iterate-viewer",
                                text: "An editor can change this build by describing what to change." }));
      return;
    }
    if (!build.can_iterate) {
      box.appendChild(el("p", { class: "muted", testid: "iterate-unavailable",
        text: build.download_url ? "Another revision of this build is still running."
                                 : "This build has no code to change yet" }));
      return;
    }
    box.appendChild(c.textForm({
      id: "iterate-input", testidPrefix: "iterate", label: "Describe a change",
      placeholder: "Describe a change, e.g. add a CSV export", value: typed,
      min: REQUEST_MIN, max: REQUEST_MAX, rows: 3, submitText: "Send change", busyText: "Sending…",
      lengthError: "Describe the change in " + REQUEST_MIN + " to " + REQUEST_MAX + " characters.",
      footNote: "A new revision with its own demo starts from this one's code.",
      onSubmit: async function (request, ctl) {
        try {
          var child = await c.api("POST", "/api/builds/" + enc(buildId) + "/iterate", { request: request });
          window.location.assign("/b/" + enc(child.id));
        } catch (e) {
          var latestRev = e.detail && e.detail.latest_revision_id;
          if (latestRev) {
            ctl.fail(e.message + " ", el("a", { href: "/b/" + enc(latestRev), testid: "iterate-error-latest",
                                               text: "Open the latest revision" }));
          } else {
            ctl.fail(e.message);
          }
          if (e.status === 409) scheduleRefresh();
        }
      },
    }));
  }

  // ---- timeline ------------------------------------------------------------------------------
  // The quiet manifest note stays in the event log (resume seeding) but is never shown.
  function isHidden(ev) {
    return ev.kind === "note" && ev.detail && ev.detail.milestone === "manifest";
  }

  function timelineRow(ev) {
    var command = (ev.kind === "gate_pass" || ev.kind === "gate_fail") && ev.detail &&
      typeof ev.detail.command === "string" ? ev.detail.command : null;
    var row = el("li", { class: "timeline-item k-" + ev.kind, testid: "timeline-item",
                         dataset: { kind: ev.kind, seq: String(ev.seq) } }, [
      el("span", { class: "t-icon", "aria-hidden": "true", text: ICONS[ev.kind] || "•" }),
      el("span", { class: "t-body" }, [
        el("span", { class: "t-title", title: command ? "Check: " + command : null, text: ev.title }),
        ev.kind === "progress" && ev.detail && ev.detail.current
          ? el("span", { class: "muted small", text: " — " + ev.detail.current }) : null,
      ]),
      el("time", { class: "t-time muted small", datetime: ev.created_at, title: c.fmtFull(ev.created_at),
                   text: c.fmtAgo(ev.created_at) }),
    ]);
    if (ev.kind === "pr_opened") {
      var prUrl = ev.detail && c.safeHttpUrl(ev.detail.url);
      row.classList.toggle("k-pr_draft", !!(ev.detail && ev.detail.draft));
      if (prUrl) {
        row.querySelector(".t-body").appendChild(
          el("a", { href: prUrl, target: "_blank", rel: "noopener", class: "btn btn-small", testid: "timeline-pr-link",
                    text: "Open pull request" }));
      }
    }
    if (ev.kind === "demo_ready") {
      var url = build && build.demo_url ? build.demo_url : "/apps/" + encodeURIComponent(buildId) + "/";
      row.querySelector(".t-body").appendChild(
        el("a", { href: url, target: "_blank", rel: "noopener", class: "btn btn-small", testid: "timeline-demo-link",
                  text: "Open demo" }));
    }
    return row;
  }

  // A status change written together with its own highlight (same transaction, next seq) shows as
  // ONE row: the highlight, which carries the detail ("Cancelled by Asha", "The build needs you: …").
  var FOLD = { cancelled: "cancelled", succeeded: "done", waiting: "needs_you", failed: "failed" };
  var FOLD_TITLES = { done: "Build finished" };
  function eventAt(seq) {
    for (var i = events.length - 1; i >= 0; i--) if (events[i].seq === seq) return events[i];
    return null;
  }
  function folds(statusEv, pairEv) {
    return !!(statusEv && pairEv && statusEv.kind === "status" && statusEv.detail &&
              pairEv.seq === statusEv.seq + 1 && FOLD[statusEv.detail.status] === pairEv.kind);
  }

  function updateTimelineFooter() {
    var list = document.getElementById("timeline");
    var n = list.children.length;
    document.getElementById("highlights-count").textContent = n ? "(" + n + ")" : "";
    var more = document.getElementById("timeline-more");
    more.classList.toggle("has-more", n > MOBILE_TIMELINE);
    more.textContent = list.classList.contains("show-all") ? "Show only the latest " + MOBILE_TIMELINE
                                                           : "Show all " + n + " highlights";
  }

  function addEvent(ev) {
    if (!ev || typeof ev.seq !== "number" || seen[ev.seq]) return;
    seen[ev.seq] = true;
    lastSeq = Math.max(lastSeq, ev.seq);
    events.push(ev);
    lastEventAt = Math.max(lastEventAt, c.parseTime(ev.created_at) || 0);
    if (isHidden(ev)) return;
    var list = document.getElementById("timeline");
    var stick = list.scrollHeight - list.scrollTop - list.clientHeight < 40;
    if (folds(ev, eventAt(ev.seq + 1))) {  // its pair already shown (late arrival): no second row
      if (!QUIET_KINDS[ev.kind]) scheduleRefresh();
      return;
    }
    var prev = eventAt(ev.seq - 1);
    if (folds(prev, ev)) {
      var old = list.querySelector('[data-testid="timeline-item"][data-seq="' + prev.seq + '"]');
      if (old) old.remove();
    }
    var row = timelineRow(ev);
    if (FOLD_TITLES[ev.kind] && folds(prev, ev)) row.querySelector(".t-title").textContent = FOLD_TITLES[ev.kind];
    // keep seq order even if an older event arrives late
    var after = null;
    for (var n = list.lastElementChild; n; n = n.previousElementSibling) {
      if (Number(n.dataset.seq) < ev.seq) { after = n; break; }
    }
    if (after) after.after(row); else list.prepend(row);
    document.getElementById("timeline-empty").hidden = true;
    updateTimelineFooter();
    if (stick) list.scrollTop = list.scrollHeight;
    updateTimelineFade();
    // H7: only events that matter are spoken, and only those arriving while the page is open
    if (ANNOUNCE_KINDS[ev.kind] && (c.parseTime(ev.created_at) || 0) >= PAGE_LOADED - 5000) {
      c.announce(document.getElementById("timeline-announcer"), row.querySelector(".t-title").textContent);
    }
    if (!QUIET_KINDS[ev.kind]) scheduleRefresh();
    else if (build) { renderRail(); renderNow(); }
  }

  // ---- live updates: SSE with a calm reconnect (M7) ------------------------------------------
  var BACKOFF = [3000, 6000, 12000, 30000];
  var RECONNECTING = "Reconnecting to live updates… the build itself is not affected.";
  var OFFLINE = "You're offline — the build keeps running. We'll catch up when you're back.";
  var downSince = null, attempt = 0, retryTimer = null, bannerTimer = null;

  function banner() { return document.getElementById("reconnecting"); }
  function showBanner(text) { var b = banner(); b.textContent = text; b.hidden = false; }

  function streamUp() {
    downSince = null;
    attempt = 0;
    clearTimeout(bannerTimer);
    clearTimeout(retryTimer);
    banner().hidden = true;
  }

  function streamDown() {
    if (downSince) return;
    downSince = Date.now();
    clearTimeout(bannerTimer);
    bannerTimer = setTimeout(function () {
      if (downSince && live()) showBanner(navigator.onLine === false ? OFFLINE : RECONNECTING);
    }, 4000);
  }

  function scheduleReconnect() {
    clearTimeout(retryTimer);
    if (navigator.onLine === false) return;  // the "online" event reconnects
    var delay = BACKOFF[Math.min(attempt, BACKOFF.length - 1)];
    attempt += 1;
    retryTimer = setTimeout(reconnectNow, delay);
  }

  function reconnectNow() {
    clearTimeout(retryTimer);
    load().then(function () {
      if (live()) connect();
      else { if (es) { es.close(); es = null; } streamUp(); }
    });
  }

  function connect() {
    if (es) es.close();
    es = new EventSource(EVENTS_URL + "?since=" + lastSeq);
    var mine = es;
    es.addEventListener("open", function () { if (es === mine) streamUp(); });
    es.addEventListener("highlight", function (msg) {
      try { addEvent(JSON.parse(msg.data)); } catch (e) { /* ignore a malformed frame */ }
    });
    es.addEventListener("error", function () {
      if (es !== mine) return;
      if (build && c.isTerminal(build.status)) {
        if (mine.readyState === EventSource.CLOSED) { es = null; streamUp(); }
        return;
      }
      streamDown();
      if (mine.readyState === EventSource.CLOSED) {  // e.g. a proxy hiccup or 5xx: retry from the last seq
        es = null;
        scheduleReconnect();
      }
    });
  }

  function setupConnectivity() {
    window.addEventListener("offline", function () {
      if (!live()) return;
      downSince = downSince || Date.now();
      showBanner(OFFLINE);
    });
    window.addEventListener("online", function () {
      if (!live()) return;
      showBanner(RECONNECTING);
      attempt = 0;
      reconnectNow();
    });
    document.addEventListener("visibilitychange", function () {
      if (document.visibilityState !== "visible" || !build) return;
      if (live() && (!es || es.readyState === EventSource.CLOSED)) { attempt = 0; reconnectNow(); }
      else load();
    });
  }

  // ---- clocks --------------------------------------------------------------------------------
  function tick() {
    if (!build) return;
    renderTimers();
    if (live()) { renderRail(); renderNow(); }
    tickCountdowns();
  }

  function tickAgo() {
    document.querySelectorAll("#timeline time, #build-meta time").forEach(function (t) {
      t.textContent = c.fmtAgo(t.getAttribute("datetime"));
    });
  }

  // ---- cancel + mobile "show all" ------------------------------------------------------------
  function setupCancel() {
    var btn = document.getElementById("cancel-build");
    btn.addEventListener("click", async function () {
      if (!window.confirm("Cancel this build? code0 will stop working on it.")) return;
      btn.disabled = true;
      try {
        await c.api("POST", "/api/builds/" + encodeURIComponent(buildId) + "/cancel");
        focusNext = "cancel";
        await load();
      } catch (e) {
        c.showError(e.message);
      }
      btn.disabled = false;
    });
  }

  // Round 2: once the inner-scrolling list is away from its top, its top edge fades (no half-cut row).
  function updateTimelineFade() {
    var list = document.getElementById("timeline");
    list.classList.toggle("scrolled", list.scrollTop > 2 && list.scrollHeight > list.clientHeight + 2);
  }

  function setupTimelineMore() {
    var list = document.getElementById("timeline");
    list.addEventListener("scroll", updateTimelineFade, { passive: true });
    window.addEventListener("resize", updateTimelineFade);
    var more = document.getElementById("timeline-more");
    more.addEventListener("click", function () {
      document.getElementById("timeline").classList.toggle("show-all");
      updateTimelineFooter();
    });
  }

  async function main() {
    try {
      await c.boot();
    } catch (e) {
      if (e.status !== 401) c.showError("Couldn't load your account: " + e.message);
      return;
    }
    setupCancel();
    setupTimelineMore();
    setupConnectivity();
    await load();
    if (!build) return;
    connect();
    setInterval(tick, 1000);
    setInterval(tickAgo, 30000);
  }

  main();
})();
