// Home: idea form (editors), builds list polled every 5 s (Phase 4: "rev N" chip, Slack mark).
(function () {
  "use strict";
  var c = window.code0, el = c.el;
  var IDEA_MIN = 10, IDEA_MAX = 4000;
  var builds = [];

  function elapsedSeconds(b) {
    var start = c.parseTime(b.started_at) || c.parseTime(b.created_at);
    var end = c.parseTime(b.finished_at) || Date.now();
    return start ? (end - start) / 1000 : 0;
  }

  function renderList() {
    var box = document.getElementById("builds-list");
    c.clear(box);
    if (!builds.length) {
      box.appendChild(el("p", { class: "empty", testid: "builds-empty",
                                text: "No builds yet — describe your first idea above." }));
      return;
    }
    var list = el("ul", { class: "build-rows" });
    builds.forEach(function (b) {
      var st = c.statusInfo(b);
      var row = el("li", { class: "build-row", testid: "build-row", dataset: { id: b.id, status: b.status } }, [
        el("div", { class: "build-row-main" }, [
          el("a", { href: "/b/" + encodeURIComponent(b.id), class: "build-link", testid: "build-link" }, [
            b.needs_you ? el("span", { class: "dot-red", testid: "needs-you-dot", title: "Needs you",
                                       "aria-label": "Needs you" }) : null,
            el("span", { class: "build-name", text: b.title || b.idea_excerpt || "New idea" }),
          ]),
          el("div", { class: "muted small" }, [
            (b.created_by && (b.created_by.name || b.created_by.email)) || "someone",
            b.stage && !c.isTerminal(b.status) ? " · " + c.stageLabel(b.stage) : "",
            " · ",
            el("span", { class: "elapsed", dataset: { id: b.id }, text: c.fmtDuration(elapsedSeconds(b)) }),
          ]),
        ]),
        el("div", { class: "build-row-side" }, [
          (b.revision || 1) > 1 ? el("span", { class: "badge badge-grey", testid: "row-revision",
                                              text: "rev " + b.revision }) : null,
          b.origin === "mcp" ? el("span", { class: "badge badge-slack", testid: "row-slack",
                                            title: "Started from Slack", text: "Slack" }) : null,
          b.retry_count ? el("span", { class: "badge badge-amber", testid: "row-retry",
                                       text: "Retry " + b.retry_count }) : null,
          el("span", { class: "badge badge-" + st.tone, testid: "build-row-status", text: st.text }),
          b.status !== "succeeded" && b.partial_demo_url
            ? el("a", { href: b.partial_demo_url, target: "_blank", rel: "noopener", class: "btn btn-small",
                        testid: "row-partial-demo", text: "Partial demo" }) : null,
          b.demo_url ? el("a", { href: b.demo_url, target: "_blank", rel: "noopener", class: "btn btn-small",
                                 testid: "row-demo-link", text: "Open demo" }) : null,
        ]),
      ]);
      list.appendChild(row);
    });
    box.appendChild(list);
  }

  function tickElapsed() {
    builds.forEach(function (b) {
      if (c.isTerminal(b.status)) return;
      var span = document.querySelector('.elapsed[data-id="' + CSS.escape(b.id) + '"]');
      if (span) span.textContent = c.fmtDuration(elapsedSeconds(b));
    });
  }

  async function loadBuilds() {
    try {
      var data = await c.api("GET", "/api/builds?limit=50");
      builds = data.builds || [];
      renderList();
      c.showError("");
      document.getElementById("builds-updated").textContent = "Updated " + new Date().toLocaleTimeString();
    } catch (e) {
      if (e.status === 401) return;
      if (!builds.length) {
        var box = document.getElementById("builds-list");
        c.clear(box);
        box.appendChild(el("p", { class: "form-error", text: "Couldn't load builds: " + e.message }));
      } else {
        c.showError("Couldn't refresh builds: " + e.message);
      }
    }
  }

  // Phase 3: "Notify me in Slack" (remembers prefs.notify_default) + the answer-timeout select.
  function setupAwayOptions(me) {
    var box = document.getElementById("notify-slack");
    var label = document.getElementById("notify-slack-label");
    var note = document.getElementById("notify-unavailable");
    if (me.notify_available) {
      box.checked = !!(me.prefs && me.prefs.notify_default);
    } else {
      box.checked = false;
      box.disabled = true;
      label.classList.add("is-off");
      label.setAttribute("aria-disabled", "true");
      note.hidden = false;
    }
    var select = document.getElementById("answer-timeout");
    var dflt = Number(document.body.dataset.answerTimeoutDefault) || 30;
    var choices = c.ANSWER_TIMEOUT_CHOICES;
    c.clear(select);
    if (choices.indexOf(dflt) < 0) {
      select.appendChild(el("option", { value: "", text: c.fmtMinutes(dflt) + " (default)" }));
    }
    choices.forEach(function (m) {
      var isDefault = m === dflt;
      select.appendChild(el("option", { value: isDefault ? "" : String(m),
                                        text: c.fmtMinutes(m) + (isDefault ? " (default)" : "") }));
    });
    select.value = "";
  }

  function awayOptions() {
    var out = {};
    var box = document.getElementById("notify-slack");
    if (!box.disabled) out.notify = box.checked;
    var v = document.getElementById("answer-timeout").value;
    out.answer_timeout_min = v ? Number(v) : null;
    return out;
  }

  function setupForm() {
    var form = document.getElementById("idea-form");
    var input = document.getElementById("idea-input");
    var counter = document.getElementById("idea-counter");
    var error = document.getElementById("idea-error");
    var start = document.getElementById("start-build");
    function update() { counter.textContent = input.value.length + " / " + IDEA_MAX; }
    input.addEventListener("input", update);
    update();
    form.addEventListener("submit", async function (ev) {
      ev.preventDefault();
      var idea = input.value.trim();
      error.hidden = true;
      if (idea.length < IDEA_MIN || idea.length > IDEA_MAX) {
        error.textContent = "Describe the idea in " + IDEA_MIN + " to " + IDEA_MAX + " characters.";
        error.hidden = false;
        input.focus();
        return;
      }
      var scope = form.querySelector('input[name="scope"]:checked');
      start.disabled = true;
      start.textContent = "Starting…";
      try {
        var body = {
          idea: idea, scope: scope ? scope.value : "phase1",
          skip_intake: document.getElementById("skip-intake").checked,
        };
        var away = awayOptions();
        Object.keys(away).forEach(function (k) { body[k] = away[k]; });
        var b = await c.api("POST", "/api/builds", body);
        window.location.assign("/b/" + encodeURIComponent(b.id));
      } catch (e) {
        error.textContent = e.message;
        error.hidden = false;
        start.disabled = false;
        start.textContent = "Start";
      }
    });
  }

  async function main() {
    var me;
    try {
      me = await c.boot();
    } catch (e) {
      if (e.status !== 401) c.showError("Couldn't load your account: " + e.message);
      return;
    }
    var admin = c.isAdmin();
    document.getElementById("claude-account-admin").hidden = !admin;
    document.getElementById("claude-account-other").hidden = admin;
    if (c.isEditor()) {
      document.getElementById("idea-form").hidden = false;
      setupAwayOptions(me);
      setupForm();
    } else {
      document.getElementById("idea-form").remove();
      document.getElementById("viewer-note").hidden = false;
    }
    loadBuilds();
    setInterval(loadBuilds, 5000);
    setInterval(tickElapsed, 1000);
  }

  main();
})();
