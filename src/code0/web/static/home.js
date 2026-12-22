// Home: idea form (editors), the needs-you strip, filter chips and the builds list polled every 5 s and
// patched in place (rows keyed by build id + a signature; spec/ui.md → Screen 2). Phase 4: "rev N" chip,
// Slack mark. A hidden role=status announcer speaks only changes (needs you / demo ready / failed).
(function () {
  "use strict";
  var c = window.code0, el = c.el;
  var IDEA_MIN = 10, IDEA_MAX = 4000, COUNTER_FROM = 3500;
  var builds = [];
  var loadedOnce = false;
  var previous = {};          // id → {needs_you, status, demo} from the last poll (for announcements)
  var rowSigs = {};           // id → signature of the rendered row
  var filter = "all";

  function elapsedSeconds(b) {
    var start = c.parseTime(b.started_at) || c.parseTime(b.created_at);
    var end = c.parseTime(b.finished_at) || Date.now();
    return start ? (end - start) / 1000 : 0;
  }

  // " · 4m 10s" — nothing for a build that finished without ever starting, or under a second (round 2).
  function elapsedText(b) {
    if (c.isTerminal(b.status) && !b.started_at) return "";
    var secs = elapsedSeconds(b);
    return secs >= 1 ? " · " + c.fmtDuration(secs) : "";
  }

  function nameOf(b) { return b.title || b.idea_excerpt || "New idea"; }

  function isMine(b) {
    var me = c.state.me, by = b.created_by || {};
    return !!(me && me.user && me.user.email && by.email &&
              me.user.email.toLowerCase() === String(by.email).toLowerCase());
  }

  function visible() {
    var list = builds.filter(function (b) {
      if (filter === "mine") return isMine(b);
      if (filter === "needs") return !!b.needs_you;
      return true;
    });
    // needs-you rows first, otherwise the server's order (newest first)
    return list.map(function (b, i) { return { b: b, i: i }; })
      .sort(function (x, y) { return (y.b.needs_you ? 1 : 0) - (x.b.needs_you ? 1 : 0) || x.i - y.i; })
      .map(function (x) { return x.b; });
  }

  function signature(b) {
    return JSON.stringify([b.status, b.title, b.idea_excerpt, b.needs_you, b.revision, b.retry_count, b.demo_url,
      b.partial_demo_url, b.stage, b.queue_position, b.paused_until, b.origin, b.kind, b.repo,
      b.created_by && (b.created_by.name || b.created_by.email)]);
  }

  function rowView(b) {
    var st = c.statusInfo(b);
    var demo = c.safeHref(b.demo_url), partial = c.safeHref(b.partial_demo_url);  // absolute demos-origin URLs (Phase 5)
    var isRepo = b.kind === "repo_change" && b.repo;
    var prUrl = isRepo && b.repo.pr ? c.safeHttpUrl(b.repo.pr.url) : null;
    return el("li", { class: "build-row", testid: "build-row", dataset: { id: b.id, status: b.status } }, [
      el("div", { class: "build-row-main" }, [
        el("a", { href: "/b/" + encodeURIComponent(b.id), class: "build-link", testid: "build-link" }, [
          b.needs_you ? el("span", { class: "dot-amber", testid: "needs-you-dot", title: "Needs you",
                                     role: "img", "aria-label": "Needs you" }) : null,
          el("span", { class: "build-name", text: nameOf(b) }),
        ]),
        el("div", { class: "muted small" }, [
          isRepo ? el("span", { class: "badge badge-purple repo-chip", testid: "repo-chip", text: "repo change" }) : null,
          isRepo ? " " + b.repo.full_name + " · " : null,
          (b.created_by && (b.created_by.name || b.created_by.email)) || "someone",
          b.stage && !c.isTerminal(b.status) ? " · " + c.stageLabel(b.stage) : "",
          el("span", { class: "elapsed", testid: "row-elapsed", dataset: { id: b.id }, text: elapsedText(b) }),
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
        prUrl ? el("a", { href: prUrl, target: "_blank", rel: "noopener", class: "btn btn-small", testid: "row-pr-link",
                          text: "View PR" }) : null,
        b.status !== "succeeded" && partial
          ? el("a", { href: partial, target: "_blank", rel: "noopener", class: "btn btn-small",
                      testid: "row-partial-demo", text: "Partial demo" }) : null,
        demo ? el("a", { href: demo, target: "_blank", rel: "noopener", class: "btn btn-small",
                         testid: "row-demo-link", text: "Open demo" }) : null,
      ]),
    ]);
  }

  // Patch the list in place: unchanged rows (same signature) are left alone, so focus and hover survive.
  function renderList() {
    var box = document.getElementById("builds-list");
    var shown = visible();
    document.body.classList.toggle("has-builds", builds.length > 0);
    if (!shown.length) {
      rowSigs = {};
      c.clear(box);
      var text = builds.length ? "Nothing here right now."
        : (c.isEditor() ? "No builds yet — describe your first idea above."
                        : "No builds yet — they'll appear here when your team starts one.");
      box.appendChild(el("p", { class: "empty", testid: "builds-empty", text: text }));
      return;
    }
    var list = box.querySelector("ul.build-rows");
    if (!list) {
      c.clear(box);
      list = el("ul", { class: "build-rows" });
      box.appendChild(list);
      rowSigs = {};
    }
    var existing = {};
    Array.prototype.forEach.call(list.children, function (li) { existing[li.dataset.id] = li; });
    var keep = {};
    var cursor = list.firstElementChild;
    shown.forEach(function (b) {
      keep[b.id] = true;
      var sig = signature(b);
      var node = existing[b.id];
      if (!node || rowSigs[b.id] !== sig) {
        var fresh = rowView(b);
        if (node) {
          var hadFocus = node.contains(document.activeElement) ? document.activeElement.dataset.testid : null;
          if (node === cursor) cursor = fresh;
          node.replaceWith(fresh);
          if (hadFocus) { var again = fresh.querySelector('[data-testid="' + hadFocus + '"]'); if (again) again.focus(); }
        }
        node = fresh;
        existing[b.id] = node;
        rowSigs[b.id] = sig;
      }
      if (node !== cursor) list.insertBefore(node, cursor);
      else cursor = cursor.nextElementSibling;
    });
    Object.keys(existing).forEach(function (id) {
      if (!keep[id]) { existing[id].remove(); delete rowSigs[id]; }
    });
  }

  function renderStrip() {
    var strip = document.getElementById("needs-strip");
    var list = document.getElementById("needs-strip-list");
    var waiting = builds.filter(function (b) { return b.needs_you; });
    strip.hidden = waiting.length === 0;
    var sig = JSON.stringify(waiting.map(function (b) { return [b.id, nameOf(b), b.kind, b.repo && b.repo.full_name]; }));
    if (strip.dataset.sig === sig) return;
    strip.dataset.sig = sig;
    c.clear(list);
    waiting.forEach(function (b) {
      var plan = b.kind === "repo_change" && b.repo;
      list.appendChild(el("li", { testid: "needs-you-strip-row", dataset: { id: b.id } }, [
        plan ? el("span", {}, [el("strong", { text: b.repo.full_name + ":" }), " the plan is waiting for your approval"])
             : el("span", {}, [el("strong", { text: nameOf(b) }), " is waiting for your answer"]),
        el("a", { href: "/b/" + encodeURIComponent(b.id), class: "btn btn-small btn-primary", testid: "needs-you-answer",
                  "aria-label": (plan ? "Review plan — " + b.repo.full_name : "Answer — " + nameOf(b)),
                  text: plan ? "Review plan" : "Answer" }),
      ]));
    });
  }

  function announceChanges() {
    var lines = [];
    builds.forEach(function (b) {
      var was = previous[b.id];
      if (loadedOnce && was) {
        if (b.needs_you && !was.needs_you) lines.push("‘" + nameOf(b) + "’ needs you");
        if (b.demo_url && !was.demo && b.status === "succeeded") lines.push("‘" + nameOf(b) + "’ demo is ready");
        if (b.status === "failed" && was.status !== "failed") lines.push("‘" + nameOf(b) + "’ failed");
      }
    });
    previous = {};
    builds.forEach(function (b) { previous[b.id] = { needs_you: !!b.needs_you, status: b.status, demo: !!b.demo_url }; });
    if (lines.length) c.announce(document.getElementById("builds-announcer"), lines.join(". ") + ".");
  }

  function updateTitle() {
    var n = builds.filter(function (b) { return b.needs_you; }).length;
    c.setTabState(n ? "(" + n + ") " : "", "code0", n ? "amber" : null);
  }

  function tickElapsed() {
    builds.forEach(function (b) {
      if (c.isTerminal(b.status)) return;
      var span = document.querySelector('.elapsed[data-id="' + CSS.escape(b.id) + '"]');
      if (span) span.textContent = elapsedText(b);
    });
  }

  async function loadBuilds() {
    try {
      var data = await c.api("GET", "/api/builds?limit=50");
      builds = data.builds || [];
      renderStrip();
      renderList();
      announceChanges();
      updateTitle();
      loadedOnce = true;
      c.showError("");
      document.getElementById("builds-updated").textContent =
        "Updated " + new Date().toLocaleTimeString([], { hour: "numeric", minute: "2-digit", second: "2-digit" });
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

  function setupFilter() {
    document.querySelectorAll('input[name="builds-filter"]').forEach(function (radio) {
      radio.addEventListener("change", function () {
        if (!radio.checked) return;
        filter = radio.value;
        renderList();
      });
    });
    if (!c.isEditor()) {
      var needs = document.querySelector('[data-testid="filter-needs"]');
      needs.nextElementSibling.textContent = "Needs someone";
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
      box.setAttribute("aria-describedby", "notify-unavailable");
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

  // On a phone, once there are builds, the form hides behind "+ New build" (CSS decides by width).
  function setupToggle() {
    var btn = document.getElementById("new-build-toggle");
    var form = document.getElementById("idea-form");
    btn.hidden = false;
    btn.addEventListener("click", function () {
      var open = form.classList.toggle("collapsed") === false;
      btn.setAttribute("aria-expanded", open ? "true" : "false");
      btn.textContent = open ? "Hide the new build form" : "+ New build";
      if (open) document.getElementById("idea-input").focus();
    });
  }

  function setupForm() {
    var form = document.getElementById("idea-form");
    var input = document.getElementById("idea-input");
    var counter = document.getElementById("idea-counter");
    var hint = document.getElementById("idea-hint");
    var error = document.getElementById("idea-error");
    var start = document.getElementById("start-build");
    function update() {
      var n = input.value.length, trimmed = input.value.trim().length;
      counter.textContent = n + " / " + IDEA_MAX;
      counter.hidden = n <= COUNTER_FROM;
      hint.hidden = !(trimmed > 0 && trimmed < IDEA_MIN);
      if (trimmed >= IDEA_MIN) { input.removeAttribute("aria-invalid"); error.hidden = true; }
    }
    input.addEventListener("input", update);
    update();
    form.addEventListener("submit", async function (ev) {
      ev.preventDefault();
      var idea = input.value.trim();
      error.hidden = true;
      if (idea.length < IDEA_MIN || idea.length > IDEA_MAX) {
        error.textContent = "Describe the idea in " + IDEA_MIN + " to " + IDEA_MAX + " characters.";
        error.hidden = false;
        input.setAttribute("aria-invalid", "true");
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
        start.textContent = "Start build";
      }
    });
  }

  // "/?repo=owner/name" (Start a new change on a failed repo change's page): the repo form picks it up again.
  function preselectedRepo() {
    var v = new URLSearchParams(window.location.search).get("repo");
    return v && /^[A-Za-z0-9][A-Za-z0-9-]{0,38}\/[A-Za-z0-9._-]{1,100}$/.test(v) ? v : null;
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
    var cl = me.claude_login || {};
    var acct = null;
    if (cl.source === "tenant") acct = "Builds run on this team's own Claude login.";
    else if (cl.source === "none") acct = "No Claude login yet — builds can't start.";
    else if (me.owner_tenant) acct = "Builds run on smallTech's Claude login — the default for teams without their own.";
    else if (cl.shared) acct = "Builds run on smallTech's shared Claude login and take turns with other teams.";
    if (acct) document.getElementById("claude-account-text").textContent = acct;
    document.getElementById("claude-account-admin").hidden = !admin;
    document.getElementById("claude-account-other").hidden = admin;
    if (c.isEditor()) {
      document.getElementById("idea-form").hidden = false;
      setupAwayOptions(me);
      setupForm();
      setupToggle();
      window.code0repo.setupHome(me, { preselect: preselectedRepo() });
    } else {
      document.getElementById("idea-form").remove();
      document.getElementById("new-build-toggle").remove();
      document.getElementById("repo-form-toggle").remove();
      document.getElementById("repo-form").remove();
      document.getElementById("viewer-note").hidden = false;
    }
    setupFilter();
    loadBuilds();
    setInterval(loadBuilds, 5000);
    setInterval(tickElapsed, 1000);
  }

  main();
})();
