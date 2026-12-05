// Build page: status + timers, stage rail, needs-you cards, brief, highlights timeline (SSE), Q&A
// history and the result area; Phase 3: the Slack-notifications switch, the answer-timeout line and
// recovery on a failed build (partial demo, give a hint & retry, earlier attempts); Phase 4: a living
// project — the revision line, the iterate chat (lineage history + "Send change"), Download repo and
// Export to GitHub (polled every 2 s).
// All server text (hints, names, reasons) goes through textContent (code0.el) — never innerHTML.
(function () {
  "use strict";
  var c = window.code0, el = c.el;
  var buildId = decodeURIComponent(window.location.pathname.split("/")[2] || "");
  var EVENTS_URL = "/api/builds/" + encodeURIComponent(buildId) + "/events";

  var RAIL = [
    { key: "intake", label: "Questions", stages: ["intake"] },
    { key: "queued", label: "Queued", stages: ["queued"] },
    { key: "spec", label: "Spec", stages: ["build_started", "spec"] },
    { key: "scaffold", label: "Skeleton", stages: ["scaffold"] },
    { key: "phase", label: "Building", stages: ["phase"] },
    { key: "gate", label: "Checks", stages: ["gate", "verify"] },
    { key: "done", label: "Demo", stages: ["done"] },
  ];
  var ICONS = {
    stage: "●", status: "○", progress: "▸", subagent: "◆", gate_pass: "✓", gate_fail: "✗",
    commit: "⎇", note: "i", intake_round: "?", brief_ready: "≡", needs_you: "!", answered: "✓",
    assumed: "~", paused: "◷", resumed: "↻", demo_ready: "★", failed: "✗", done: "✓", cancelled: "■",
    retry: "↺",
  };
  var HINT_MIN = 3, HINT_MAX = 2000;
  var QUIET_KINDS = { progress: true, subagent: true, commit: true, gate_pass: true, gate_fail: true };

  var build = null;          // last BuildDetail
  var fetchedAt = 0;         // Date.now() when `build` was fetched
  var seen = {};             // seq → true (dedupe across reconnects)
  var lastSeq = 0;
  var events = [];           // highlight events in seq order
  var es = null;
  var refreshTimer = null;
  var pollTimer = null;
  var cardNodes = {};        // card id → {status, node, deadline}
  var resultKey = null;      // what the result area was last rendered from (keeps a typed hint)
  var notifyBusy = false;    // a notify switch request is in flight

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
    var title = build.title || "New idea";
    document.title = title + " — code0";
    document.getElementById("build-title").textContent = title;
    var who = (build.created_by && (build.created_by.name || build.created_by.email)) || "someone";
    document.getElementById("build-meta").textContent =
      "Started by " + who + " · " + (build.scope === "full" ? "all phases" : "first phase only") +
      " · created " + c.fmtClock(build.created_at);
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
    renderResult();
    renderRevision();
    renderLiving();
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
      });
      area.appendChild(el("label", { class: "switch-label", for: "notify-toggle" }, [box, " Slack notifications"]));
      area.appendChild(err);
    }
    if (!notifyBusy) box.checked = !!build.notify;
    box.setAttribute("aria-checked", box.checked ? "true" : "false");
  }

  function live() { return build && !c.isTerminal(build.status); }
  function sinceFetch() { return live() ? Math.max(0, (Date.now() - fetchedAt) / 1000) : 0; }

  function renderTimers() {
    var t = build.timers || { total_s: 0, active_s: 0, paused_s: 0, stages: [] };
    var total = document.getElementById("timer-total");
    var split = document.getElementById("timer-split");
    if (!build.started_at) {
      total.textContent = c.isTerminal(build.status) ? "Not started" : "Not started yet";
      split.textContent = c.isTerminal(build.status) ? "" : "The clock starts when the build begins";
      return;
    }
    var d = sinceFetch();
    var paused = build.status === "paused";
    total.textContent = c.fmtDuration(t.total_s + d);
    split.textContent = "active " + c.fmtDuration(t.active_s + (paused ? 0 : d)) +
      " · paused " + c.fmtDuration(t.paused_s + (paused ? d : 0));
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

  function latestProgress() {
    for (var i = events.length - 1; i >= 0; i--) {
      if (events[i].kind === "progress" || (events[i].kind === "subagent" && /^Slice \d+/.test(events[i].title))) {
        return events[i].title;
      }
    }
    return "";
  }

  function renderRail() {
    var rail = document.getElementById("stage-rail");
    c.clear(rail);
    var rs = railState();
    var paused = build.status === "paused";
    var sliced = events.some(function (e) { return e.kind === "subagent" && /^Slice \d+/.test(e.title); });
    rs.info.forEach(function (x, i) {
      var cls = "pending", note = "";
      // slices run inside "Building" even when the agent never names a phase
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
      rail.appendChild(el("li", { class: "rail-step rail-" + cls, testid: "stage-" + x.step.key,
                                  dataset: { state: cls }, "aria-current": cls === "current" ? "step" : null }, [
        el("span", { class: "rail-label", text: x.step.label }),
        el("span", { class: "rail-time", testid: "stage-time-" + x.step.key, text: time }),
        note ? el("span", { class: "rail-note", text: note }) : null,
      ]));
    });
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

  function cardView(cd) {
    var editor = c.isEditor();
    var isIntake = cd.source === "intake";
    var header = isIntake ? "Round " + cd.round + " of the questions" : "The build needs you";
    var node = el("article", { class: "card needs-card", testid: "needs-you-card",
                               dataset: { cardId: cd.id, source: cd.source, status: cd.status } });
    node.appendChild(el("div", { class: "row between wrap" }, [
      el("h2", { class: "needs-title", text: header }),
      el("span", { class: "badge badge-amber", text: "Needs you" }),
    ]));
    if (cd.status === "error") {
      node.appendChild(el("p", { class: "form-error", text: "code0 couldn't prepare the next questions." }));
      if (cd.error) node.appendChild(el("p", { class: "muted small", text: cd.error }));
      if (editor) {
        var retry = el("button", { type: "button", class: "btn btn-primary", testid: "intake-retry", text: "Retry" });
        retry.addEventListener("click", async function () {
          retry.disabled = true;
          try {
            await c.api("POST", "/api/builds/" + encodeURIComponent(buildId) + "/intake/retry");
            node.appendChild(el("p", { class: "muted small", text: "Trying again…" }));
            scheduleRefresh();
          } catch (e) {
            retry.disabled = false;
            node.appendChild(el("p", { class: "form-error", text: e.message }));
          }
        });
        node.appendChild(retry);
      }
      return node;
    }
    if (isIntake && cd.ack) node.appendChild(el("p", { class: "ack", testid: "card-ack", text: cd.ack }));
    if (!isIntake && cd.context) node.appendChild(el("p", { class: "ack", testid: "card-context", text: cd.context }));

    var qviews = [];
    (cd.questions || []).forEach(function (q) {
      var selected = {};
      var chips = el("div", { class: "chips", role: q.multi ? "group" : "radiogroup", "aria-label": q.text });
      (q.options || []).forEach(function (opt) {
        var chip = el("button", {
          type: "button", class: "chip", testid: "option-chip", "aria-pressed": "false",
          disabled: !editor, dataset: { question: q.id, label: opt.label },
        }, [
          el("span", { class: "chip-label", text: opt.label }),
          opt.default ? el("span", { class: "chip-suggested", text: "suggested" }) : null,
          opt.description ? el("span", { class: "chip-desc", text: opt.description }) : null,
        ]);
        chip.addEventListener("click", function () {
          var on = !selected[opt.label];
          if (!q.multi) {
            Object.keys(selected).forEach(function (k) { delete selected[k]; });
            chips.querySelectorAll(".chip").forEach(function (b) { b.setAttribute("aria-pressed", "false"); });
          }
          if (on) selected[opt.label] = true; else delete selected[opt.label];
          chip.setAttribute("aria-pressed", on ? "true" : "false");
        });
        chips.appendChild(chip);
      });
      var other = el("input", { type: "text", class: "other", maxlength: "500", placeholder: "Other…",
                                testid: "answer-other", "aria-label": "Other answer for: " + q.text,
                                disabled: !editor });
      node.appendChild(el("fieldset", { class: "question", testid: "card-question" }, [
        el("legend", { class: "q-text", text: q.text }),
        el("p", { class: "muted small", text: q.multi ? "Pick any that apply." : "Pick one." }),
        chips, other,
      ]));
      qviews.push({ q: q, selected: selected, other: other });
    });

    if (cd.deadline_at) {
      node.appendChild(el("p", { class: "muted small countdown", testid: "answer-countdown",
                                 dataset: { deadline: cd.deadline_at } }));
    }
    var err = el("p", { class: "form-error", role: "alert", hidden: true });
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
        node.appendChild(el("p", { class: "muted small", testid: "answer-sent", text: "Thanks — sent." }));
        scheduleRefresh();
      } catch (e) {
        err.textContent = e.status === 409 ? "This card was already answered." : e.message;
        err.hidden = false;
        send.disabled = decide.disabled = false;
        if (e.status === 409) scheduleRefresh();
      }
    }
    send.addEventListener("click", function () {
      var answers = [], missing = false;
      qviews.forEach(function (v) {
        var sel = Object.keys(v.selected);
        var other = v.other.value.trim();
        if (!sel.length && !other) missing = true;
        var a = { question_id: v.q.id, selected: sel };
        if (other) a.other = other;
        answers.push(a);
      });
      if (missing) {
        err.textContent = "Pick at least one option for every question (or type your own under “Other…”).";
        err.hidden = false;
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
    var pd = build.partial_demo;
    return JSON.stringify([build.status, build.demo_url, build.result_summary, build.failure_reason,
      build.output_tail, build.stage, build.can_retry, build.retry_count, build.max_retries,
      pd ? [pd.url, pd.sha, pd.subject] : null, (build.hints || []).length, c.isEditor(),
      build.status === "cancelled" ? cancelledBy() : ""]);
  }

  function renderResult() {
    var key = resultSignature();
    if (key === resultKey) return;  // unchanged: keep what the person is typing
    resultKey = key;
    var box = document.getElementById("result");
    c.clear(box);
    if (build.status === "succeeded") {
      var panel = el("section", { class: "card result-ok", testid: "result-ok" });
      panel.appendChild(el("h2", { text: build.demo_url ? "Your demo is ready" : "Build finished" }));
      var summary = (build.result_summary || "").split("\n")
        .filter(function (ln) { return !/^\s*CODE0_[A-Z_]+/.test(ln); }).join("\n").trim();
      if (summary) panel.appendChild(el("p", { class: "brief-text", testid: "result-summary", text: summary }));
      if (build.demo_url) {
        var abs = /^https?:\/\//.test(build.demo_url) ? build.demo_url : window.location.origin + build.demo_url;
        var copy = el("button", { type: "button", class: "btn", testid: "copy-demo-link", text: "Copy link" });
        copy.addEventListener("click", async function () {
          try { await navigator.clipboard.writeText(abs); copy.textContent = "Copied"; }
          catch (e) { copy.textContent = abs; }
        });
        panel.appendChild(el("div", { class: "row wrap" }, [
          el("a", { href: build.demo_url, target: "_blank", rel: "noopener", class: "btn btn-primary btn-big",
                    testid: "demo-link", text: "Open demo" }),
          copy,
        ]));
      }
      var earlier = hintHistory();
      if (earlier) panel.appendChild(earlier);
      box.appendChild(panel);
    } else if (build.status === "failed") {
      var tail = (build.output_tail || "").split("\n").slice(-40).join("\n");
      var f = el("section", { class: "card result-failed", testid: "failure" }, [
        el("h2", { text: "The build failed" }),
        el("p", { class: "failure-reason", testid: "failure-reason", text: build.failure_reason || "Something went wrong." }),
        failedStage() ? el("p", { class: "muted small", text: "Stopped during: " + c.stageLabel(failedStage()) }) : null,
      ]);
      if (tail.trim()) {
        f.appendChild(el("h3", { text: "Last output" }));
        f.appendChild(el("pre", { class: "tail", testid: "output-tail", text: tail }));
      }
      var pd = partialDemo();
      if (pd) f.appendChild(pd);
      f.appendChild(hintRetry());
      var hist = hintHistory();
      if (hist) f.appendChild(hist);
      box.appendChild(f);
    } else if (build.status === "cancelled") {
      box.appendChild(el("section", { class: "card result-cancelled", testid: "cancelled" }, [
        el("h2", { text: cancelledBy() }),
      ]));
      var cancelledHist = hintHistory();
      if (cancelledHist) box.lastChild.appendChild(cancelledHist);
    } else if (build.partial_demo || (build.hints || []).length) {
      // being retried: the last version that passed its checks stays available
      var r = el("section", { class: "card result-retrying", testid: "retrying" }, [
        el("h2", { text: build.retry_count ? "Retry " + build.retry_count + " in progress" : "Working on it" }),
      ]);
      var pd2 = partialDemo();
      if (pd2) r.appendChild(pd2);
      var hist2 = hintHistory();
      if (hist2) r.appendChild(hist2);
      box.appendChild(r);
    }
  }

  // "Open partial demo" (spec/ui.md → Phase 3) — null without a partial demo.
  function partialDemo() {
    var pd = build.partial_demo;
    if (!pd || !pd.url) return null;
    var url = new RegExp("^https?://[^/]+/apps/" + buildId.replace(/[^A-Za-z0-9_-]/g, "\\$&") + "/$").test(pd.url) ? pd.url : "/apps/" + encodeURIComponent(buildId) + "/";
    var sha = String(pd.sha || "").slice(0, 7);
    return el("div", { class: "partial-demo", testid: "partial-demo" }, [
      el("p", { text: "The last version that passed its checks is still available." }),
      el("div", { class: "row wrap" }, [
        el("a", { href: url, target: "_blank", rel: "noopener", class: "btn btn-primary",
                  testid: "partial-demo-link", text: "Open partial demo" }),
      ]),
      el("p", { class: "muted small", testid: "partial-demo-commit",
                text: "commit " + sha + (pd.subject ? " — " + pd.subject : "") + ". Later work is missing from it." }),
    ]);
  }

  // "Give a hint & retry" for editors; the plain reason when it isn't possible.
  function hintRetry() {
    var max = build.max_retries || 0, used = build.retry_count || 0;
    var wrap = el("div", { class: "hint-retry", testid: "hint-retry" }, [el("h3", { text: "Give a hint & retry" })]);
    if (!c.isEditor()) {
      wrap.remove();
      return el("p", { class: "muted small", testid: "hint-retry-viewer",
                       text: "An editor can retry this build with a hint." });
    }
    if (!build.can_retry) {
      wrap.appendChild(el("p", { class: "muted", testid: "hint-retry-unavailable",
        text: used >= max ? "This build has used its " + max + " retries — start a new build"
                          : "This build can't be retried right now." }));
      return wrap;
    }
    wrap.appendChild(el("p", { class: "muted small", text:
      "Tell code0 how to get unstuck. The same build continues from its last checkpoint; its earlier work is kept." }));
    var input = el("textarea", { rows: "3", maxlength: String(HINT_MAX), id: "hint-input", testid: "hint-input",
                                 "aria-label": "Your hint",
                                 placeholder: "e.g. Don't use a login — anyone with the link can edit" });
    var counter = el("span", { class: "muted small", testid: "hint-counter", text: "0 / " + HINT_MAX });
    input.addEventListener("input", function () { counter.textContent = input.value.length + " / " + HINT_MAX; });
    var err = el("p", { class: "form-error", testid: "hint-error", role: "alert", hidden: true });
    var submit = el("button", { type: "button", class: "btn btn-primary", testid: "hint-submit",
                                text: "Retry with this hint" });
    submit.addEventListener("click", async function () {
      var hint = input.value.trim();
      err.hidden = true;
      if (hint.length < HINT_MIN || hint.length > HINT_MAX) {
        err.textContent = "Write a hint of " + HINT_MIN + " to " + HINT_MAX + " characters.";
        err.hidden = false;
        input.focus();
        return;
      }
      submit.disabled = true;
      submit.textContent = "Retrying…";
      try {
        var b = await c.api("POST", "/api/builds/" + encodeURIComponent(buildId) + "/retry", { hint: hint });
        build = b;
        fetchedAt = Date.now();
        render();
        connect();      // the timeline continues on this page
        schedulePoll();
      } catch (e) {
        err.textContent = e.message;
        err.hidden = false;
        submit.disabled = false;
        submit.textContent = "Retry with this hint";
        if (e.status === 409) scheduleRefresh();
      }
    });
    wrap.appendChild(input);
    wrap.appendChild(el("div", { class: "row between small" }, [
      el("span", { class: "muted", testid: "hint-attempt", text: "Retry " + (used + 1) + " of " + max }), counter]));
    wrap.appendChild(err);
    wrap.appendChild(el("div", { class: "row" }, [submit]));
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
          " · " + (h.by_name || "someone") + (h.at ? " · " + new Date(h.at).toLocaleString() : ""),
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

  function enc(v) { return encodeURIComponent(v); }

  function lineageBusy() {
    return (build.lineage || []).some(function (e) { return e.id !== build.id && !c.isTerminal(e.status); });
  }

  function safeHttpUrl(url) { return typeof url === "string" && /^https?:\/\//i.test(url) ? url : null; }

  // "Revision 2 of <title>" + a link to the previous revision; "Started from Slack" for MCP builds.
  function renderRevision() {
    var line = document.getElementById("revision-line");
    var label = document.getElementById("revision-label");
    var rev = build.revision || 1;
    document.getElementById("origin-slack").hidden = build.origin !== "mcp";
    c.clear(label);
    if (rev > 1) {
      label.appendChild(document.createTextNode("Revision " + rev + " of " + (build.title || "this build")));
      if (build.parent_build_id) {
        label.appendChild(document.createTextNode(" · "));
        label.appendChild(el("a", { href: "/b/" + enc(build.parent_build_id), testid: "revision-parent-link",
                                    text: "previous revision" }));
      }
    }
    label.hidden = rev <= 1;
    line.hidden = rev <= 1 && build.origin !== "mcp";
  }

  function renderLiving() {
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

  // ---- Download repo + Export to GitHub ----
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
    var key = JSON.stringify([terminal, build.download_url, build.github_available, c.isEditor(), ex, exportErr]);
    if (key === livingKeys.code && !force) return;
    livingKeys.code = key;
    c.clear(area);
    if (!terminal || !build.download_url) return;
    area.appendChild(el("h2", { text: "Take the code" }));
    var actions = el("div", { class: "living-actions" }, [
      el("a", { href: build.download_url, class: "btn", testid: "download-repo", download: "",
                text: "Download repo" }),
    ]);
    if (c.isEditor()) actions.appendChild(exportButton(ex));
    area.appendChild(actions);
    var line = exportStatusLine(ex);
    if (line) area.appendChild(line);
    if (exportErr) area.appendChild(el("p", { class: "form-error", testid: "export-error", role: "alert", text: exportErr }));
  }

  function exportButton(ex) {
    if (!build.github_available) {
      return el("button", { type: "button", class: "btn", testid: "export-github", disabled: true,
                            "aria-disabled": "true", text: "GitHub export isn't set up yet" });
    }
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
      var url = safeHttpUrl(ex.repo_url);
      var name = ex.repo_full_name || "GitHub";
      return el("p", { class: "export-status ok-line", testid: "export-status" }, [
        "Exported to ",
        url ? el("a", { href: url, target: "_blank", rel: "noopener", testid: "export-link", text: name })
            : el("span", { testid: "export-link", text: name }),
        ex.pushed_sha ? el("span", { class: "muted small", testid: "export-sha",
                                     text: " · commit " + String(ex.pushed_sha).slice(0, 7) }) : null,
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
    try {
      var res = await c.api("POST", "/api/builds/" + enc(buildId) + "/export/github", {});
      exportLocal = res && res.export ? res.export : null;
      if (exportLocal) watchExport(exportLocal.id);
    } catch (e) {
      exportErr = e.message;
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

  // ---- the iterate chat ----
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
      ol.appendChild(el("li", { class: "iterate-entry" + (current ? " is-current" : ""), testid: "iterate-entry",
                                dataset: { id: entry.id, revision: String(entry.revision || 1) } }, [
        el("div", { class: "row between wrap small" }, [
          el("span", {}, [
            el("strong", { text: "Revision " + (entry.revision || 1) }),
            " · " + (first ? "the original idea" : "change") + " · " + who +
              (entry.created_at ? " · " + new Date(entry.created_at).toLocaleString() : ""),
          ]),
          el("span", { class: "row", style: "margin:0" }, [
            el("span", { class: "badge badge-" + st.tone, testid: "iterate-entry-status", text: st.text }),
            current ? el("span", { class: "muted small", text: "this page" })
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
    box.appendChild(el("h2", { text: "Iterate on this build" }));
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
    if (!terminal) {
      box.appendChild(el("p", { class: "muted small", testid: "iterate-wait",
                                text: "You can ask for the next change once this revision has finished." }));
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
    box.appendChild(iterateForm(typed));
  }

  function iterateForm(typed) {
    var wrap = el("div", { class: "iterate-form" });
    var input = el("textarea", { rows: "3", maxlength: String(REQUEST_MAX), id: "iterate-input",
                                 testid: "iterate-input", "aria-label": "Describe a change",
                                 placeholder: "Describe a change, e.g. add a CSV export" });
    input.value = typed || "";
    var counter = el("span", { class: "muted small", testid: "iterate-counter",
                               text: input.value.length + " / " + REQUEST_MAX });
    input.addEventListener("input", function () { counter.textContent = input.value.length + " / " + REQUEST_MAX; });
    var err = el("p", { class: "form-error", testid: "iterate-error", role: "alert", hidden: true });
    var submit = el("button", { type: "button", class: "btn btn-primary", testid: "iterate-submit", text: "Send change" });
    submit.addEventListener("click", async function () {
      var request = input.value.trim();
      c.clear(err);
      err.hidden = true;
      if (request.length < REQUEST_MIN || request.length > REQUEST_MAX) {
        err.textContent = "Describe the change in " + REQUEST_MIN + " to " + REQUEST_MAX + " characters.";
        err.hidden = false;
        input.focus();
        return;
      }
      submit.disabled = true;
      submit.textContent = "Sending…";
      try {
        var child = await c.api("POST", "/api/builds/" + enc(buildId) + "/iterate", { request: request });
        window.location.assign("/b/" + enc(child.id));
      } catch (e) {
        err.appendChild(document.createTextNode(e.message));
        var latest = e.detail && e.detail.latest_revision_id;
        if (latest) {
          err.appendChild(document.createTextNode(" "));
          err.appendChild(el("a", { href: "/b/" + enc(latest), testid: "iterate-error-latest",
                                    text: "Open the latest revision" }));
        }
        err.hidden = false;
        submit.disabled = false;
        submit.textContent = "Send change";
        if (e.status === 409) scheduleRefresh();
      }
    });
    wrap.appendChild(el("label", { class: "label", for: "iterate-input", text: "Describe a change" }));
    wrap.appendChild(input);
    wrap.appendChild(el("div", { class: "row between small" }, [
      el("span", { class: "muted", text: "A new revision with its own demo starts from this one's code." }), counter]));
    wrap.appendChild(err);
    wrap.appendChild(el("div", { class: "row" }, [submit]));
    return wrap;
  }

  // ---- timeline ------------------------------------------------------------------------------
  function timelineRow(ev) {
    var isGate = ev.kind === "gate_pass";
    var label = isGate ? "Gate passed" : ev.kind === "gate_fail" ? "Gate failed" : null;
    var row = el("li", { class: "timeline-item k-" + ev.kind, testid: "timeline-item",
                         dataset: { kind: ev.kind, seq: String(ev.seq) } }, [
      el("span", { class: "t-icon", "aria-hidden": "true", text: ICONS[ev.kind] || "•" }),
      el("span", { class: "t-body" }, [
        label ? el("span", { class: "t-label", text: label }) : null,
        el("span", { class: "t-title", text: ev.title }),
        ev.kind === "progress" && ev.detail && ev.detail.current
          ? el("span", { class: "muted small", text: " — " + ev.detail.current }) : null,
      ]),
      el("time", { class: "t-time muted small", datetime: ev.created_at, title: new Date(ev.created_at).toLocaleString(),
                   text: c.fmtAgo(ev.created_at) }),
    ]);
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

  function addEvent(ev) {
    if (!ev || typeof ev.seq !== "number" || seen[ev.seq]) return;
    seen[ev.seq] = true;
    lastSeq = Math.max(lastSeq, ev.seq);
    events.push(ev);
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
    if (stick) list.scrollTop = list.scrollHeight;
    if (!QUIET_KINDS[ev.kind]) scheduleRefresh();
    else if (build) renderRail();
  }

  function connect() {
    if (es) es.close();
    var banner = document.getElementById("reconnecting");
    es = new EventSource(EVENTS_URL + "?since=" + lastSeq);
    es.addEventListener("open", function () { banner.hidden = true; });
    es.addEventListener("highlight", function (msg) {
      try { addEvent(JSON.parse(msg.data)); } catch (e) { /* ignore a malformed frame */ }
    });
    es.addEventListener("error", function () {
      var finished = build && c.isTerminal(build.status);
      if (es.readyState === EventSource.CLOSED) {
        banner.hidden = true;
        if (!finished) {  // e.g. a proxy hiccup or 5xx: retry from the last seq
          banner.hidden = false;
          setTimeout(function () { load().then(function () {
            if (!(build && c.isTerminal(build.status))) connect(); else banner.hidden = true;
          }); }, 3000);
        }
      } else {
        banner.hidden = !!finished;
      }
    });
  }

  // ---- clocks --------------------------------------------------------------------------------
  function tick() {
    if (!build) return;
    renderTimers();
    if (live()) renderRail();
    tickCountdowns();
  }

  function tickAgo() {
    document.querySelectorAll("#timeline time").forEach(function (t) { t.textContent = c.fmtAgo(t.getAttribute("datetime")); });
  }

  // ---- cancel --------------------------------------------------------------------------------
  function setupCancel() {
    var btn = document.getElementById("cancel-build");
    btn.addEventListener("click", async function () {
      if (!window.confirm("Cancel this build? code0 will stop working on it.")) return;
      btn.disabled = true;
      try {
        await c.api("POST", "/api/builds/" + encodeURIComponent(buildId) + "/cancel");
        await load();
      } catch (e) {
        c.showError(e.message);
      }
      btn.disabled = false;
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
    await load();
    if (!build) return;
    connect();
    setInterval(tick, 1000);
    setInterval(tickAgo, 30000);
  }

  main();
})();
