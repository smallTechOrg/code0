// code0 shared helpers: api() with CSRF + 401 redirect, safe DOM builder, formatting, header.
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
      if (resp.status === 403 && err.code === "forbidden") msg = "You need editor access to do that.";
      if (resp.status === 403 && err.code === "csrf") msg = "Your session changed — reload the page and try again.";
      throw new ApiError(resp.status, err.code || "error", msg, err.detail);
    }
    return data;
  }

  // el("div", {class: "x", text: "y", dataset: {...}, on: {click: fn}}, [children])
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
      else node.setAttribute(k, v === true ? "" : String(v));
    });
    (children || []).forEach(function (c) {
      if (c === null || c === undefined || c === false) return;
      node.appendChild(typeof c === "string" ? document.createTextNode(c) : c);
    });
    return node;
  }

  function clear(node) { while (node.firstChild) node.removeChild(node.firstChild); }

  function stubChip() { return el("span", { class: "chip-stub", text: "Coming in a later phase" }); }

  // A visible, disabled, clearly-labelled control for a later phase.
  function stubButton(label, testid) {
    return el("span", { class: "stub-wrap" }, [
      el("button", { type: "button", class: "btn stub", disabled: true, "aria-disabled": "true",
                     testid: testid, title: "Coming in a later phase", text: label }),
      stubChip(),
    ]);
  }

  function parseTime(iso) { return iso ? new Date(iso).getTime() : null; }

  function fmtClock(iso) {
    if (!iso) return "";
    return new Date(iso).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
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
    return new Date(t).toLocaleDateString();
  }

  // Status badge text + tone for a BuildSummary.
  function statusInfo(b) {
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
    intake: "Questions", queued: "Queued", build_started: "Starting", spec: "Writing the spec",
    scaffold: "Building the skeleton", phase: "Building", gate: "Checking quality",
    verify: "Checking the demo", done: "Done",
  };
  function stageLabel(stage) { return stage ? (STAGE_LABELS[stage] || stage) : ""; }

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

  function isAdmin() { return !!state.me && state.me.role === "admin"; }

  function isEditor() { return !!state.me && (state.me.role === "editor" || state.me.role === "admin"); }

  function showError(message) {
    var box = document.getElementById("global-error");
    if (!box) return;
    box.textContent = message || "";
    box.hidden = !message;
  }

  // Claude status pill (refreshed every 30 s).
  async function refreshClaude(pill) {
    try {
      var st = await api("GET", "/api/claude/status");
      pill.className = "pill";
      if (st.state === "limited") {
        pill.classList.add("pill-red");
        pill.textContent = st.resets_at ? "Usage limit — resumes ~" + fmtClock(st.resets_at) : "Usage limit reached";
      } else if (st.state === "near_limit") {
        pill.classList.add("pill-amber");
        pill.textContent = "Near usage limit";
      } else {
        pill.classList.add("pill-green");
        pill.textContent = "Claude ready";
      }
      pill.title = st.message || "";
      pill.dataset.state = st.state;
    } catch (e) {
      if (e.status !== 401) { pill.className = "pill"; pill.textContent = "Claude status unknown"; }
    }
  }

  function renderHeader(me) {
    var bar = document.getElementById("topbar");
    if (!bar) return;
    clear(bar);
    var pill = el("span", { class: "pill", testid: "claude-status", role: "status", text: "Checking Claude…" });
    var logout = el("form", { method: "post", action: "/auth/logout", class: "inline-form" }, [
      el("input", { type: "hidden", name: "csrf_token", value: me.csrf_token }),
      el("button", { type: "submit", class: "btn btn-link", testid: "sign-out", text: "Sign out" }),
    ]);
    bar.appendChild(el("a", { href: "/", class: "logo", text: "code0" }));
    bar.appendChild(pill);
    bar.appendChild(el("span", { class: "spacer" }));
    if (!isEditor()) bar.appendChild(el("span", { class: "badge badge-grey", testid: "view-only", text: "View only" }));
    bar.appendChild(el("span", { class: "who", testid: "current-user" }, [
      el("span", { text: me.user.name || me.user.email }),
      el("span", { class: "muted small", text: " · " + me.role + (me.dev ? " (dev)" : "") }),
    ]));
    bar.appendChild(el("span", { class: "stub-wrap" }, [
      el("a", { class: "stub-link stub", testid: "stub-settings", "aria-disabled": "true", role: "link",
                title: "Claude account: smallTech owner's Claude Pro", text: "Settings" }),
      stubChip(),
    ]));
    bar.appendChild(logout);
    refreshClaude(pill);
    setInterval(function () { refreshClaude(pill); }, 30000);
  }

  async function boot() {
    var me = await api("GET", "/api/me");
    state.me = me;
    renderHeader(me);
    document.body.dataset.role = me.role;
    return me;
  }

  window.code0 = {
    state: state, api: api, el: el, clear: clear, stubChip: stubChip, stubButton: stubButton,
    parseTime: parseTime, fmtClock: fmtClock, fmtDuration: fmtDuration, fmtAgo: fmtAgo,
    statusInfo: statusInfo, stageLabel: stageLabel, isTerminal: isTerminal, isEditor: isEditor,
    isAdmin: isAdmin, fmtMinutes: fmtMinutes, ANSWER_TIMEOUT_CHOICES: ANSWER_TIMEOUT_CHOICES,
    showError: showError, boot: boot, ApiError: ApiError,
  };
})();
