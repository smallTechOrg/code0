// code0 shared helpers: api() with CSRF + 401 redirect, safe DOM builder, safe URLs, formatting,
// header (Claude status pill + popover, admins-only Settings link), disclosure headings, the shared
// textForm() (hint & retry, ask for a change) and tab-state helpers (spec/ui.md).
// Every piece of server text is rendered with textContent (via el()) — never innerHTML.
(function () {
  "use strict";

  var state = { me: null };

  function ApiError(status, code, message, detail) {
    this.status = status;
    this.code = code;
    this.message = message;
    this.detail = detail || {};
  }

  function toLogin() {
    var next = window.location.pathname + window.location.search;
    window.location.assign("/login?next=" + encodeURIComponent(next));
  }

  var TROUBLE = "code0 is having trouble right now — try again in a minute.";

  // fetch JSON; unsafe methods carry X-CSRF-Token. 401 → /login?next=…; errors → ApiError.
  async function api(method, path, body) {
    var headers = { Accept: "application/json" };
    if (method !== "GET") {
      headers["Content-Type"] = "application/json";
      if (state.me) headers["X-CSRF-Token"] = state.me.csrf_token;
    }
    var resp;
    try {
      resp = await fetch(path, {
        method: method, headers: headers, credentials: "same-origin",
        body: body === undefined ? undefined : JSON.stringify(body),
      });
    } catch (e) {
      throw new ApiError(0, "network", "Can't reach code0 — check your connection.");
    }
    if (resp.status === 401) {
      toLogin();
      throw new ApiError(401, "unauthenticated", "Please sign in again.");
    }
    var data = null;
    var text = await resp.text();
    if (text) {
      try { data = JSON.parse(text); } catch (e) { data = null; }
    }
    if (!resp.ok) {
      var err = (data && data.error) || {};
      var msg = err.message || "Something went wrong (" + resp.status + ").";
      if (resp.status >= 500 && (!err.message || err.code === "internal")) msg = TROUBLE;
      if (resp.status === 403 && err.code === "forbidden") msg = "You need editor access to do that.";
      if (resp.status === 403 && err.code === "csrf") msg = "Your session changed — reload the page and try again.";
      throw new ApiError(resp.status, err.code || "error", msg, err.detail);
    }
    return data;
  }

  // ---- safe URLs (L9): only same-origin paths or http(s) links ever reach an href ----
  function safeAppUrl(url) {
    return typeof url === "string" && url.charAt(0) === "/" && url.charAt(1) !== "/" && url.charAt(1) !== "\\"
      ? url : null;
  }
  function safeHttpUrl(url) { return typeof url === "string" && /^https?:\/\/[^\s]+$/i.test(url) ? url : null; }
  function safeHref(url) { return safeAppUrl(url) || safeHttpUrl(url); }

  // el("div", {class: "x", text: "y", dataset: {...}, on: {click: fn}}, [children])
  // An href that is not "/path" or http(s):// is dropped (never a javascript: or data: link).
  function el(tag, attrs, children) {
    var node = document.createElement(tag);
    attrs = attrs || {};
    Object.keys(attrs).forEach(function (k) {
      var v = attrs[k];
      if (v === undefined || v === null || v === false) return;
      if (k === "text") node.textContent = String(v);
      else if (k === "class") node.className = v;
      else if (k === "dataset") Object.keys(v).forEach(function (d) { node.dataset[d] = v[d]; });
      else if (k === "on") Object.keys(v).forEach(function (ev) { node.addEventListener(ev, v[ev]); });
      else if (k === "testid") node.setAttribute("data-testid", v);
      else if (k === "hidden" || k === "disabled" || k === "checked") node[k] = true;
      else if (k === "href") { var safe = safeHref(String(v)); if (safe) node.setAttribute("href", safe); }
      else node.setAttribute(k, v === true ? "" : String(v));
    });
    (children || []).forEach(function (c) {
      if (c === null || c === undefined || c === false) return;
      node.appendChild(typeof c === "string" ? document.createTextNode(c) : c);
    });
    return node;
  }

  function clear(node) { while (node.firstChild) node.removeChild(node.firstChild); }

  // ---- time formatting (M6): "2:30 PM", "tomorrow 4:30 AM", "Mon 4:30 AM", "3 Dec, 9:05 AM" ----
  function parseTime(iso) { return iso ? new Date(iso).getTime() : null; }

  function dayStart(d) { return new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime(); }

  function fmtClock(iso) {
    if (!iso) return "";
    var d = new Date(iso);
    var time = d.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
    var days = Math.round((dayStart(d) - dayStart(new Date())) / 86400000);
    if (days === 0) return time;
    if (days === 1) return "tomorrow " + time;
    if (days === -1) return "yesterday " + time;
    if (days > 1 && days < 7) return d.toLocaleDateString([], { weekday: "short" }) + " " + time;
    return d.toLocaleDateString([], { day: "numeric", month: "short" }) + ", " + time;
  }

  function fmtFull(iso) {
    if (!iso) return "";
    return new Date(iso).toLocaleString([], { weekday: "short", day: "numeric", month: "short", year: "numeric",
                                             hour: "numeric", minute: "2-digit" });
  }

  function fmtDuration(seconds) {
    var s = Math.max(0, Math.floor(seconds || 0));
    var h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), r = s % 60;
    if (h) return h + "h " + (m < 10 ? "0" : "") + m + "m";
    if (m) return m + "m " + (r < 10 ? "0" : "") + r + "s";
    return r + "s";
  }

  function fmtAgo(iso) {
    var t = parseTime(iso);
    if (!t) return "";
    var s = Math.max(0, (Date.now() - t) / 1000);
    if (s < 45) return "just now";
    if (s < 3600) return Math.round(s / 60) + "m ago";
    if (s < 86400) return Math.round(s / 3600) + "h ago";
    return new Date(t).toLocaleDateString([], { day: "numeric", month: "short" });
  }

  // Status badge text + tone for a BuildSummary.
  // Round 2 R3: a repo change's badge follows its own state (the list rows and the build header).
  function repoStatusInfo(b) {
    var state = b.repo && b.repo.state;
    var pr = (b.repo && b.repo.pr) || (b.repo_change && b.repo_change.pr) || null;
    if (b.status === "awaiting_approval" || state === "awaiting_approval") return { text: "Needs your approval", tone: "amber" };
    if (b.status === "publishing" || state === "publishing") return { text: "Opening pull request", tone: "blue" };
    if (b.status === "succeeded") return pr && pr.draft ? { text: "Draft PR", tone: "grey" } : { text: "PR opened", tone: "green" };
    if (b.status === "queued" || b.status === "running") {
      if (state === "planning") return { text: "Planning", tone: b.status === "queued" ? "grey" : "blue" };
      if (state === "working") return { text: b.status === "queued" ? "Queued" : "Working", tone: b.status === "queued" ? "grey" : "blue" };
      if (state === "testing") return { text: "Testing", tone: "blue" };
    }
    return null;
  }

  function statusInfo(b) {
    if (b.kind === "repo_change") {
      var repoInfo = repoStatusInfo(b);
      if (repoInfo) return repoInfo;
    }
    switch (b.status) {
      case "intake": return { text: "Asking you questions", tone: "amber" };
      case "queued": return { text: b.queue_position ? "Queued #" + b.queue_position : "Queued", tone: "grey" };
      case "running": return { text: "Building", tone: "blue" };
      case "waiting": return { text: "Needs you", tone: "amber" };
      case "paused": return { text: b.paused_until ? "Paused until " + fmtClock(b.paused_until) : "Paused", tone: "amber" };
      case "succeeded": return { text: b.demo_url ? "Demo ready" : "Finished", tone: "green" };
      case "failed": return { text: "Failed", tone: "red" };
      case "cancelled": return { text: "Cancelled", tone: "grey" };
      default: return { text: b.status || "Unknown", tone: "grey" };
    }
  }

  var STAGE_LABELS = {
    intake: "Questions", queued: "Waiting for a slot", build_started: "Starting", spec: "Writing the plan",
    scaffold: "Setting up the project", phase: "Building the app", gate: "Testing",
    verify: "Checking the demo", done: "Done",
    repo_plan: "Reading the repository", awaiting_approval: "Waiting for your approval", repo_work: "Making the change",
    repo_test: "Testing", repo_shots: "Taking screenshots", publishing: "Opening the pull request",
  };
  function stageLabel(stage) { return stage ? (STAGE_LABELS[stage] || stage) : ""; }
  // "It stopped while: building the app"
  function stagePhrase(stage) {
    var label = stageLabel(stage);
    return label ? label.charAt(0).toLowerCase() + label.slice(1) : "";
  }

  var TERMINAL = { succeeded: true, failed: true, cancelled: true };
  function isTerminal(status) { return !!TERMINAL[status]; }

  // "5 min", "1 h", "1 h 30 min" for an answer timeout in minutes.
  function fmtMinutes(minutes) {
    var m = Math.round(Number(minutes) || 0);
    if (m < 60) return m + " min";
    var h = Math.floor(m / 60), r = m % 60;
    return h + " h" + (r ? " " + r + " min" : "");
  }

  // spec/api.md → POST /api/builds answer_timeout_min (null = the server default)
  var ANSWER_TIMEOUT_CHOICES = [5, 15, 30, 60, 120, 240, 480];

  // An API error as DOM nodes: its sentence, plus Zer0's own sentence in small text when it gave one
  // (spec/ui.md → Round 2 R3: the github_* errors carry detail.zer0).
  function errorNodes(e) {
    var nodes = [e && e.message ? e.message : "Something went wrong."];
    var zer0 = e && e.detail && typeof e.detail.zer0 === "string" ? e.detail.zer0 : "";
    if (zer0) nodes.push(el("span", { class: "muted small error-zer0", testid: "error-zer0", text: " " + zer0 }));
    return nodes;
  }

  function isAdmin() { return !!state.me && state.me.role === "admin"; }

  function isEditor() { return !!state.me && (state.me.role === "editor" || state.me.role === "admin"); }

  function showError(message) {
    var box = document.getElementById("global-error");
    if (!box) return;
    box.textContent = message || "";
    box.hidden = !message;
  }

  // Speak a short sentence in a visually hidden role=status region (re-announces repeated text).
  function announce(region, text) {
    if (!region || !text) return;
    region.textContent = "";
    setTimeout(function () { region.textContent = text; }, 60);
  }

  // ---- tab state (H4): a prefix on document.title + a status-coloured favicon ----
  var FAVICON_COLOURS = { amber: "#b86e00", green: "#17733f", red: "#b3261e", base: "#3b5bdb" };
  function setTabState(prefix, title, tone) {
    document.title = (prefix || "") + title;
    var link = document.querySelector('link[rel="icon"]');
    if (!link) return;
    var colour = FAVICON_COLOURS[tone] || FAVICON_COLOURS.base;
    var svg = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><rect width="32" height="32" rx="7" fill="' +
      colour + '"/><text x="16" y="22.5" font-family="Helvetica,Arial,sans-serif" font-size="17" font-weight="800" ' +
      'text-anchor="middle" fill="#fff">c0</text></svg>';
    link.setAttribute("href", "data:image/svg+xml," + encodeURIComponent(svg));
    link.dataset.tone = tone || "base";
  }

  // ---- disclosure headings (L7): <h2 class="disclosure"><button aria-expanded aria-controls> ----
  function setOpen(btn, open) {
    btn.setAttribute("aria-expanded", open ? "true" : "false");
    var target = document.getElementById(btn.getAttribute("aria-controls"));
    if (target) target.hidden = !open;
  }
  function setupDisclosures(root) {
    (root || document).querySelectorAll(".disclosure-btn").forEach(function (btn) {
      if (btn.dataset.wired) return;
      btn.dataset.wired = "1";
      setOpen(btn, btn.getAttribute("aria-expanded") === "true");
      btn.addEventListener("click", function () { setOpen(btn, btn.getAttribute("aria-expanded") !== "true"); });
    });
  }

  // ---- the shared text form (L10): hint & retry, ask for a change ----
  // opts: {id, testidPrefix, label, labelHidden, placeholder, min, max, rows, submitText, busyText,
  //        lengthError, footNote (node|string), value, onSubmit(value, ctl) → Promise}
  // ctl: {fail(nodes...), done(), input}. The counter shows only near the limit (≥ 87.5 % of max).
  function textForm(opts) {
    var p = opts.testidPrefix;
    var wrap = el("div", { class: "text-form" });
    var input = el("textarea", { rows: String(opts.rows || 3), maxlength: String(opts.max), id: opts.id,
                                 testid: p + "-input", placeholder: opts.placeholder || null,
                                 "aria-describedby": opts.id + "-error" });
    input.value = opts.value || "";
    var counter = el("span", { class: "muted", testid: p + "-counter" });
    function count() {
      var n = input.value.length;
      counter.textContent = n + " / " + opts.max;
      counter.hidden = n < Math.floor(opts.max * 0.875);
    }
    input.addEventListener("input", count);
    count();
    var err = el("p", { class: "form-error", id: opts.id + "-error", testid: p + "-error", role: "alert", hidden: true });
    var submit = el("button", { type: "button", class: "btn btn-primary", testid: p + "-submit", text: opts.submitText });
    var ctl = {
      input: input,
      fail: function () {
        clear(err);
        Array.prototype.forEach.call(arguments, function (n) {
          err.appendChild(typeof n === "string" ? document.createTextNode(n) : n);
        });
        err.hidden = false;
        input.setAttribute("aria-invalid", "true");
        submit.disabled = false;
        submit.textContent = opts.submitText;
      },
      done: function () { submit.disabled = false; submit.textContent = opts.submitText; },
    };
    submit.addEventListener("click", async function () {
      var value = input.value.trim();
      clear(err);
      err.hidden = true;
      input.removeAttribute("aria-invalid");
      if (value.length < opts.min || value.length > opts.max) {
        ctl.fail(opts.lengthError);
        input.focus();
        return;
      }
      submit.disabled = true;
      submit.textContent = opts.busyText;
      await opts.onSubmit(value, ctl);
    });
    wrap.appendChild(el("label", { class: opts.labelHidden ? "visually-hidden" : "label", for: opts.id,
                                   text: opts.label }));
    wrap.appendChild(input);
    wrap.appendChild(el("div", { class: "row between small tight" }, [
      opts.footNote ? (typeof opts.footNote === "string" ? el("span", { class: "muted", text: opts.footNote })
                                                        : opts.footNote) : el("span"),
      counter]));
    wrap.appendChild(err);
    wrap.appendChild(el("div", { class: "row" }, [submit]));
    return wrap;
  }

  // ---- header: Claude status pill (a button with a popover, L5), refreshed every 30 s ----
  async function refreshClaude(btn, pill, info) {
    try {
      var st = await api("GET", "/api/claude/status");
      pill.className = "pill";
      var explain = st.message || "";
      if (st.state === "limited") {
        pill.classList.add("pill-amber");
        pill.textContent = st.resets_at ? "Usage limit — resumes ~" + fmtClock(st.resets_at) : "Usage limit reached";
        explain = st.resets_at ? "Builds pause and continue by themselves at ~" + fmtClock(st.resets_at) + "."
                               : "Builds pause and continue by themselves once the limit resets.";
      } else if (st.state === "near_limit") {
        pill.classList.add("pill-amber");
        pill.textContent = "Near usage limit";
        explain = explain || "Claude is close to its usage limit. If it is reached, builds pause and continue by themselves.";
      } else {
        pill.classList.add("pill-green");
        pill.textContent = "Claude ready";
        explain = explain || "Claude is available — builds run normally.";
      }
      info.textContent = explain;
      // Round 2 R2-F: a team on the shared owner login is told so (the state shown is the shared pool's).
      var shared = st.shared !== undefined ? !!st.shared : !!(state.me && state.me.claude_login && state.me.claude_login.shared);
      if (shared) {
        info.appendChild(el("span", { class: "popover-shared", testid: "claude-status-shared",
          text: "Your team uses smallTech's shared Claude login — builds from every team on it take turns." }));
      }
      btn.dataset.state = st.state;
    } catch (e) {
      if (e.status !== 401) {
        pill.className = "pill";
        pill.textContent = "Claude status unknown";
        info.textContent = "code0 couldn't check Claude just now. It tries again every 30 seconds.";
      }
    }
  }

  function claudePill() {
    var pill = el("span", { class: "pill", text: "Checking Claude…" });
    var info = el("p", { class: "popover", id: "claude-status-info", testid: "claude-status-info", hidden: true });
    var btn = el("button", { type: "button", class: "pill-btn", testid: "claude-status", "aria-expanded": "false",
                             "aria-controls": "claude-status-info" }, [pill]);
    function toggle(open) {
      info.hidden = !open;
      btn.setAttribute("aria-expanded", open ? "true" : "false");
    }
    btn.addEventListener("click", function () { toggle(info.hidden); });
    document.addEventListener("keydown", function (ev) {
      if (ev.key === "Escape" && !info.hidden) { toggle(false); btn.focus(); }
    });
    document.addEventListener("click", function (ev) {
      if (!info.hidden && !btn.contains(ev.target) && !info.contains(ev.target)) toggle(false);
    });
    var wrap = el("span", { class: "claude-wrap" }, [btn, info]);
    refreshClaude(btn, pill, info);
    setInterval(function () { refreshClaude(btn, pill, info); }, 30000);
    return wrap;
  }

  function renderHeader(me) {
    var bar = document.getElementById("topbar");
    if (!bar) return;
    clear(bar);
    var logout = el("form", { method: "post", action: "/auth/logout", class: "inline-form" }, [
      el("input", { type: "hidden", name: "csrf_token", value: me.csrf_token }),
      el("button", { type: "submit", class: "btn btn-link", testid: "sign-out", text: "Sign out" }),
    ]);
    bar.appendChild(el("a", { href: "/", class: "logo", text: "code0" }));
    if (me.tenant) {
      bar.appendChild(el("span", { class: "tenant-chip", testid: "tenant-name", title: "Your team in Zer0",
                                   "aria-label": "Team: " + me.tenant, text: me.tenant }));
    }
    bar.appendChild(claudePill());
    bar.appendChild(el("span", { class: "spacer" }));
    if (!isEditor()) bar.appendChild(el("span", { class: "badge badge-grey", testid: "view-only", text: "View only" }));
    bar.appendChild(el("span", { class: "who", testid: "current-user" }, [
      el("span", { text: me.user.name || me.user.email }),
      el("span", { class: "muted who-role", text: " · " + me.role + (me.dev ? " (dev)" : "") }),
    ]));
    // Phase 4: tenant settings (the team's Claude login) — admins only; others see no link.
    if (isAdmin()) bar.appendChild(el("a", { href: "/settings", class: "btn btn-link", testid: "settings-link",
                                             text: "Settings" }));
    bar.appendChild(logout);
  }

  async function boot() {
    var me = await api("GET", "/api/me");
    state.me = me;
    renderHeader(me);
    document.body.dataset.role = me.role;
    setupDisclosures(document);
    return me;
  }

  window.code0 = {
    state: state, api: api, el: el, clear: clear,
    parseTime: parseTime, fmtClock: fmtClock, fmtFull: fmtFull, fmtDuration: fmtDuration, fmtAgo: fmtAgo,
    statusInfo: statusInfo, stageLabel: stageLabel, stagePhrase: stagePhrase, isTerminal: isTerminal,
    isEditor: isEditor, isAdmin: isAdmin, fmtMinutes: fmtMinutes, ANSWER_TIMEOUT_CHOICES: ANSWER_TIMEOUT_CHOICES,
    errorNodes: errorNodes, showError: showError, boot: boot, ApiError: ApiError, TROUBLE: TROUBLE,
    safeAppUrl: safeAppUrl, safeHttpUrl: safeHttpUrl, safeHref: safeHref, announce: announce, setTabState: setTabState,
    setOpen: setOpen, setupDisclosures: setupDisclosures, textForm: textForm,
  };
})();
