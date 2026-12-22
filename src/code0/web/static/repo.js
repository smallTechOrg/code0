// Repo changes (Round 2 R3, spec/ui.md "Round 2 R3 (slice R3-H)"): the home page's "Change a repo" card
// (status → repository picker → request → Plan this change) and the build page's plan card, publishing
// panel and pull-request panel. Loaded after app.js and before home.js / build.js, which call it.
// Every server string (repo names, plan text, test output, URLs) goes through textContent / el() — never
// innerHTML — and every link through safeHttpUrl.
(function () {
  "use strict";
  var c = window.code0, el = c.el;

  var REQUEST_MIN = 10, REQUEST_MAX = 4000, COUNTER_FROM = 3500;
  var FEEDBACK_MIN = 3, FEEDBACK_MAX = 2000;
  var SEARCH_DEBOUNCE_MS = 300;

  function enc(v) { return encodeURIComponent(v); }

  // "updated 3 days ago"
  function updatedText(iso) {
    var t = c.parseTime(iso);
    if (!t) return "";
    var s = Math.max(0, (Date.now() - t) / 1000);
    if (s < 3600) return "updated just now";
    if (s < 86400) { var h = Math.round(s / 3600); return "updated " + h + (h === 1 ? " hour" : " hours") + " ago"; }
    var d = Math.round(s / 86400);
    if (d < 60) return "updated " + d + (d === 1 ? " day" : " days") + " ago";
    var m = Math.round(d / 30);
    if (m < 24) return "updated " + m + " months ago";
    var y = Math.round(d / 365);
    return "updated " + y + (y === 1 ? " year" : " years") + " ago";
  }

  // ====================================================================================================
  // Home: the "Change a repo" card
  // ====================================================================================================

  // opts: {preselect: "owner/name" | null}
  function setupHome(me, opts) {
    opts = opts || {};
    var toggle = document.getElementById("repo-form-toggle");
    var card = document.getElementById("repo-form");
    toggle.hidden = false;
    card.hidden = false;
    toggle.addEventListener("click", function () {
      var open = card.classList.toggle("collapsed") === false;
      toggle.setAttribute("aria-expanded", open ? "true" : "false");
      toggle.textContent = open ? "Hide the change a repo form" : "+ Change a repo";
      if (open) {
        var first = card.querySelector("#repo-search, #repo-request");
        if (first) first.focus();
      }
    });
    if (opts.preselect) {          // "Start a new change" from a failed repo change
      card.classList.remove("collapsed");
      toggle.setAttribute("aria-expanded", "true");
      toggle.textContent = "Hide the change a repo form";
    }
    c.clear(card);
    card.appendChild(el("h2", { id: "repo-form-title", text: "Change a repo" }));
    var body = el("div", { class: "repo-body" }, [
      el("p", { class: "muted", testid: "repo-loading", role: "status", text: "Checking GitHub for your team…" })]);
    card.appendChild(body);
    c.api("GET", "/api/github/status").then(function (st) {
      c.clear(body);
      if (!st.available) return unavailable(body, st);
      available(card, body, me, st, opts);
    }).catch(function (e) {
      if (e.status === 401) return;
      c.clear(body);
      body.appendChild(el("p", { class: "muted", testid: "repo-unavailable", text: e.message }));
    });
  }

  function unavailable(body, st) {
    body.appendChild(el("p", { class: "muted", testid: "repo-unavailable",
                               text: st.message || "GitHub isn't available for your team yet." }));
    if (st.zer0_message) {
      body.appendChild(el("p", { class: "muted small", testid: "repo-unavailable-detail", text: st.zer0_message }));
    }
    if (c.isAdmin()) {
      body.appendChild(el("p", { class: "muted small", testid: "repo-unavailable-admin",
        text: "Your Zer0 admin connects GitHub and enables code0 → github on Zer0's Agent links page." }));
    }
  }

  function available(card, body, me, st, opts) {
    var chosen = null;            // {full_name, default_branch}
    var seq = 0;                  // the newest repos request wins
    var timer = null;
    var optionButtons = [];

    card.querySelector("h2").textContent = "Change one of your repos";
    body.appendChild(el("p", { class: "muted small",
      text: "code0 reads the repo, shows you a plan to approve, then opens a pull request. It never merges and " +
            "never pushes to your main branch." }));

    // -- the picker
    var pickerId = "repo-picker";
    var search = el("input", { type: "search", id: "repo-search", testid: "repo-search", autocomplete: "off",
                               spellcheck: "false", maxlength: "100", "aria-controls": "repo-options",
                               placeholder: "Search " + (st.account || "your team") + "'s repositories" });
    var options = el("div", { id: "repo-options", testid: "repo-options", role: "radiogroup",
                              "aria-labelledby": "repo-label", class: "repo-options" });
    var listStatus = el("p", { class: "muted small repo-list-status", testid: "repo-list-status", role: "status" });
    var searchArea = el("div", { class: "repo-search-area" }, [search, options, listStatus]);
    var selectedChip = el("span", { class: "repo-selected", testid: "repo-selected" });
    var changeBtn = el("button", { type: "button", class: "btn btn-small", testid: "repo-change", text: "Change" });
    var chosenArea = el("div", { class: "repo-chosen", hidden: true }, [selectedChip, changeBtn]);
    body.appendChild(el("div", { class: "repo-picker", id: pickerId, testid: "repo-picker" }, [
      el("label", { class: "label", id: "repo-label", for: "repo-search", text: "Repository" }),
      chosenArea, searchArea]));

    // -- the request
    var request = el("textarea", { id: "repo-request", testid: "repo-request", rows: "4", maxlength: String(REQUEST_MAX),
                                   placeholder: "e.g. Add a dark-mode toggle to the settings page",
                                   "aria-describedby": "repo-hint repo-error" });
    var hint = el("span", { id: "repo-hint", testid: "repo-hint", hidden: true, text: "At least " + REQUEST_MIN + " characters." });
    var counter = el("span", { id: "repo-counter", testid: "repo-counter", hidden: true });
    body.appendChild(el("label", { class: "label spaced", for: "repo-request", text: "What should change?" }));
    body.appendChild(request);
    body.appendChild(el("div", { class: "row between small muted tight counter-line" }, [hint, el("span"), counter]));

    // -- notify
    var notify = el("input", { type: "checkbox", id: "repo-notify", testid: "repo-notify" });
    var notifyLabel = el("label", { class: "check", testid: "repo-notify-label" }, [
      notify, el("span", { text: "Notify me in Slack" })]);
    body.appendChild(notifyLabel);
    if (me.notify_available) {
      notify.checked = !!(me.prefs && me.prefs.notify_default);
    } else {
      notify.disabled = true;
      notifyLabel.classList.add("is-off");
      notifyLabel.setAttribute("aria-disabled", "true");
      body.appendChild(el("p", { class: "muted small note", testid: "repo-notify-unavailable",
                                 text: "Slack notifications aren't switched on for code0 yet" }));
    }

    var error = el("p", { class: "form-error", id: "repo-error", testid: "repo-error", role: "alert", hidden: true });
    var busyNote = el("p", { class: "muted small", testid: "repo-busy-note", role: "status", hidden: true,
                             text: "This can take up to a minute for big repositories." });
    var start = el("button", { type: "button", class: "btn btn-primary", id: "repo-start", testid: "repo-start",
                               disabled: true, text: "Plan this change" });
    body.appendChild(el("div", { class: "row" }, [start]));
    body.appendChild(busyNote);
    body.appendChild(error);

    function requestOk() {
      var n = request.value.trim().length;
      return n >= REQUEST_MIN && n <= REQUEST_MAX;
    }
    function refresh() {
      var n = request.value.length, trimmed = request.value.trim().length;
      counter.textContent = n + " / " + REQUEST_MAX;
      counter.hidden = n <= COUNTER_FROM;
      hint.hidden = !(trimmed > 0 && trimmed < REQUEST_MIN);
      start.disabled = !(chosen && requestOk()) || start.getAttribute("aria-busy") === "true";
    }
    request.addEventListener("input", refresh);

    // -- options (roving tabindex; arrows move, Space / Enter select)
    function rovingTo(i) {
      optionButtons.forEach(function (b, j) { b.tabIndex = j === i ? 0 : -1; });
      if (optionButtons[i]) optionButtons[i].focus();
    }
    function choose(repo) {
      chosen = { full_name: repo.full_name, default_branch: repo.default_branch || "main" };
      selectedChip.textContent = chosen.full_name + " · " + chosen.default_branch;
      chosenArea.hidden = false;
      searchArea.hidden = true;
      error.hidden = true;
      refresh();
      if (document.activeElement && searchArea.contains(document.activeElement)) request.focus();
    }
    changeBtn.addEventListener("click", function () {
      chosen = null;
      chosenArea.hidden = true;
      searchArea.hidden = false;
      refresh();
      search.focus();
    });

    function optionView(repo, i) {
      var b = el("button", { type: "button", class: "repo-option", role: "radio", testid: "repo-option",
                             "aria-checked": "false", tabindex: i === 0 ? "0" : "-1",
                             dataset: { fullName: repo.full_name } }, [
        el("span", { class: "repo-option-top" }, [
          el("span", { class: "repo-name", text: repo.full_name }),
          repo.private ? el("span", { class: "repo-private", testid: "repo-private" }, [
            el("span", { "aria-hidden": "true", text: "🔒 " }), "private"]) : null,
        ]),
        repo.description ? el("span", { class: "repo-desc muted small", text: repo.description }) : null,
        repo.pushed_at ? el("span", { class: "repo-updated muted small", text: updatedText(repo.pushed_at) }) : null,
      ]);
      b.addEventListener("click", function () { choose(repo); });
      b.addEventListener("keydown", function (ev) {
        var i2 = optionButtons.indexOf(b);
        if (ev.key === "ArrowDown" || ev.key === "ArrowRight") { ev.preventDefault(); rovingTo((i2 + 1) % optionButtons.length); }
        else if (ev.key === "ArrowUp" || ev.key === "ArrowLeft") {
          ev.preventDefault();
          if (i2 === 0) search.focus(); else rovingTo(i2 - 1);
        } else if (ev.key === "Home") { ev.preventDefault(); rovingTo(0); }
        else if (ev.key === "End") { ev.preventDefault(); rovingTo(optionButtons.length - 1); }
        else if (ev.key === " " || ev.key === "Enter") { ev.preventDefault(); choose(repo); }
      });
      return b;
    }

    function showRepos(data, then) {
      c.clear(options);
      optionButtons = [];
      var repos = data.repos || [];
      repos.forEach(function (r, i) {
        var b = optionView(r, i);
        optionButtons.push(b);
        options.appendChild(b);
      });
      listStatus.textContent = repos.length ? "" : "No repositories match.";
      if (then) then(repos);
    }

    function loadRepos(q, then) {
      var mine = ++seq;
      listStatus.textContent = "Loading repositories…";
      listStatus.classList.remove("form-error");
      c.api("GET", "/api/github/repos" + (q ? "?q=" + enc(q) : "")).then(function (data) {
        if (mine === seq) showRepos(data, then);
      }).catch(function (e) {
        if (mine !== seq || e.status === 401) return;
        c.clear(options);
        optionButtons = [];
        c.clear(listStatus);
        listStatus.classList.add("form-error");
        c.errorNodes(e).forEach(function (n) {
          listStatus.appendChild(typeof n === "string" ? document.createTextNode(n) : n);
        });
      });
    }

    search.addEventListener("input", function () {
      clearTimeout(timer);
      timer = setTimeout(function () { loadRepos(search.value.trim()); }, SEARCH_DEBOUNCE_MS);
    });
    search.addEventListener("keydown", function (ev) {
      if (ev.key === "ArrowDown" && optionButtons.length) { ev.preventDefault(); rovingTo(0); }
    });

    // -- start
    start.addEventListener("click", async function () {
      if (!chosen || !requestOk()) return;
      error.hidden = true;
      start.disabled = true;
      start.setAttribute("aria-busy", "true");
      start.textContent = "Copying the repository…";
      busyNote.hidden = false;
      try {
        var payload = { repo: chosen.full_name, request: request.value.trim() };
        if (!notify.disabled) payload.notify = notify.checked;
        var b = await c.api("POST", "/api/changes", payload);
        window.location.assign("/b/" + enc(b.id));
      } catch (e) {
        c.clear(error);
        c.errorNodes(e).forEach(function (n) { error.appendChild(typeof n === "string" ? document.createTextNode(n) : n); });
        error.hidden = false;
        start.removeAttribute("aria-busy");
        start.textContent = "Plan this change";
        busyNote.hidden = true;
        refresh();
      }
    });

    refresh();
    // "Start a new change" from a failed change → /?repo=owner/name picks that repo again
    var pre = opts.preselect;
    loadRepos(pre ? pre.split("/")[1] || "" : "", function (repos) {
      if (!pre) return;
      var hit = repos.filter(function (r) { return r.full_name.toLowerCase() === pre.toLowerCase(); })[0];
      if (hit) { choose(hit); request.focus(); }
    });
  }

  // ====================================================================================================
  // Build page: the plan card
  // ====================================================================================================

  function section(title, node) { return el("div", { class: "plan-section" }, [el("h3", { text: title }), node]); }

  function changeBadge(change) {
    var word = change === "modify" ? "change" : change;
    var tone = change === "add" ? "green" : change === "delete" ? "red" : "blue";
    return el("span", { class: "badge badge-" + tone, text: word });
  }

  function filesTable(plan) {
    var rows = (plan.files || []).map(function (f) {
      return el("tr", {}, [
        el("td", { class: "pf-path", dataset: { label: "File" } }, [el("code", { text: f.path })]),
        el("td", { class: "pf-change", dataset: { label: "Change" } }, [changeBadge(f.change)]),
        el("td", { class: "pf-why", dataset: { label: "Why" }, text: f.why || "" }),
      ]);
    });
    return el("table", { class: "plan-files", testid: "plan-files" }, [
      el("thead", {}, [el("tr", {}, [el("th", { text: "File" }), el("th", { text: "Change" }), el("th", { text: "Why" })])]),
      el("tbody", {}, rows),
    ]);
  }

  function testsLine(rc) {
    var plan = rc.plan || {};
    if (plan.test_command) {
      return el("p", { class: "plan-tests", testid: "plan-tests" }, [
        el("code", { text: plan.test_command }), plan.test_reason ? " — " + plan.test_reason : ""]);
    }
    var rule = (rc.detected_test && rc.detected_test.rule) || plan.test_reason || "no test command found";
    return el("p", { class: "plan-tests", testid: "plan-tests",
                     text: "No tests found (" + rule + ") — the pull request will say so." });
  }

  function planBody(rc) {
    var plan = rc.plan || {};
    var box = el("div", { class: "plan-body" });
    box.appendChild(el("p", { class: "plan-summary", testid: "plan-summary" }, [el("strong", { text: plan.summary || "" })]));
    box.appendChild(section("Approach", el("p", { class: "plan-approach", testid: "plan-approach", text: plan.approach || "" })));
    box.appendChild(section("Files", filesTable(plan)));
    box.appendChild(section("Tests code0 will run", testsLine(rc)));
    var risks = plan.risks || [];
    box.appendChild(section("Risks", risks.length
      ? el("ul", { class: "plan-risks", testid: "plan-risks" }, risks.map(function (r) { return el("li", { text: r }); }))
      : el("p", { class: "plan-risks muted", testid: "plan-risks", text: "None listed." })));
    var questions = plan.questions || [];
    if (questions.length) {
      var q = section("Questions for you", el("ul", { class: "plan-questions", testid: "plan-questions" },
        questions.map(function (t) { return el("li", { text: t }); })));
      q.appendChild(el("p", { class: "muted small", text: "Answer them with Ask for changes." }));
      box.appendChild(q);
    }
    if (plan.ui_change) {
      var mock = c.safeHttpUrl(rc.plan_mock_url);
      var mockNode;
      if (mock) {
        mockNode = el("div", { class: "plan-mock-box" }, [
          el("img", { class: "plan-mock", testid: "plan-mock", src: mock, alt: "Mock of the intended design" }),
          el("p", { class: "small" }, [el("a", { href: mock, target: "_blank", rel: "noopener", testid: "plan-mock-link",
                                                text: "Open full size" })]),
        ]);
      } else {
        mockNode = el("p", { class: "muted", testid: "plan-note", text: rc.plan_note || "There is no mock picture." });
      }
      box.appendChild(section("Design mock", mockNode));
      var pages = plan.pages || [];
      if (pages.length) {
        box.appendChild(section("Pages code0 will screenshot", el("ul", { class: "plan-pages", testid: "plan-pages" },
          pages.map(function (p) { return el("li", {}, [(p.label || p.path) + " ", el("code", { text: p.path })]); }))));
      }
    }
    return box;
  }

  function feedbackHistory(rc) {
    var list = rc.feedback || [];
    if (!list.length) return null;
    return el("div", { class: "plan-feedback-history", testid: "plan-feedback-history" }, [
      el("h3", { text: "Changes asked for" }),
      el("ul", {}, list.map(function (f) {
        return el("li", {}, [
          el("span", { class: "muted small", text: (f.by_name || "Someone") + (f.at ? " · " + c.fmtClock(f.at) : "") +
                                                  (f.plan_version ? " · on version " + f.plan_version : "") }),
          el("p", { class: "plan-feedback-text", text: f.text || "" }),
        ]);
      })),
    ]);
  }

  function appendNodes(parent, nodes) {
    nodes.forEach(function (n) { parent.appendChild(typeof n === "string" ? document.createTextNode(n) : n); });
  }

  function approveControls(build, rc, ctx) {
    var box = el("div", { class: "plan-actions" });
    var err = el("p", { class: "form-error", testid: "plan-error", role: "alert", hidden: true });
    var approve = el("button", { type: "button", class: "btn btn-primary", testid: "plan-approve", text: "Approve plan" });
    box.appendChild(el("div", { class: "row" }, [approve]));
    box.appendChild(el("p", { class: "muted small", testid: "plan-branch-note",
      text: "code0 works on branch " + rc.branch + " and opens a pull request into " + rc.base_branch +
            ". Nothing is pushed until the work and tests are done." }));

    function fail(e) {
      c.clear(err);
      appendNodes(err, c.errorNodes(e));
      err.hidden = false;
      approve.disabled = false;
      approve.textContent = "Approve plan";
      if (e.status === 409) ctx.reload();       // the plan changed / was already decided: show what is true now
    }

    approve.addEventListener("click", async function () {
      err.hidden = true;
      approve.disabled = true;
      approve.textContent = "Approving…";
      try {
        var b = await c.api("POST", "/api/builds/" + enc(build.id) + "/plan/approve", { plan_version: rc.plan_version });
        ctx.update(b, "plan");
      } catch (e) { fail(e); }
    });

    if ((rc.revisions_left || 0) <= 0) {
      box.appendChild(el("p", { class: "muted", testid: "plan-no-revisions",
                                text: "This plan can't be revised again — approve it or cancel." }));
    } else {
      var area = el("textarea", { id: "plan-feedback", testid: "plan-feedback", rows: "3", maxlength: String(FEEDBACK_MAX),
                                  placeholder: "e.g. Keep the old endpoint working too", "aria-describedby": "plan-error" });
      var send = el("button", { type: "button", class: "btn", testid: "plan-feedback-submit", text: "Send to code0" });
      send.addEventListener("click", async function () {
        var text = area.value.trim();
        err.hidden = true;
        if (text.length < FEEDBACK_MIN || text.length > FEEDBACK_MAX) {
          err.textContent = "Write your feedback in " + FEEDBACK_MIN + "–" + FEEDBACK_MAX + " characters.";
          err.hidden = false;
          area.setAttribute("aria-invalid", "true");
          area.focus();
          return;
        }
        area.removeAttribute("aria-invalid");
        send.disabled = true;
        send.textContent = "Sending…";
        try {
          var b = await c.api("POST", "/api/builds/" + enc(build.id) + "/plan/revise", { feedback: text });
          ctx.update(b, "plan");
        } catch (e) {
          fail(e);
          send.disabled = false;
          send.textContent = "Send to code0";
        }
      });
      box.appendChild(el("details", { class: "plan-revise", testid: "plan-revise" }, [
        el("summary", { text: "Ask for changes" }),
        el("div", { class: "plan-revise-body" }, [
          el("label", { class: "visually-hidden", for: "plan-feedback", text: "What should change in the plan?" }),
          area,
          el("div", { class: "row between small tight" }, [
            el("span", { class: "muted", testid: "plan-revisions-left",
                         text: rc.revisions_left + " revision" + (rc.revisions_left === 1 ? "" : "s") + " left" }),
            el("span"),
          ]),
          el("div", { class: "row" }, [send]),
        ]),
      ]));
    }
    box.appendChild(err);
    return box;
  }

  // The plan card for the current state, or null. `ctx` = {update(buildDetail, focus), reload()}.
  function planCard(build, ctx) {
    var rc = build.repo_change;
    if (!rc) return null;
    var hasPlan = !!rc.plan && (rc.plan_version || 0) > 0;
    var version = rc.plan_version > 1 ? " · version " + rc.plan_version : "";
    var card = el("section", { class: "card plan-card", testid: "plan-card", dataset: { state: rc.state } });

    if (rc.state === "awaiting_approval" && hasPlan) {
      card.classList.add("needs-card");
      card.appendChild(el("h2", { class: "plan-title", tabindex: "-1" }, ["code0's plan",
        version ? el("span", { class: "muted plan-version", testid: "plan-version", text: version }) : null]));
      card.appendChild(planBody(rc));
      var history = feedbackHistory(rc);
      if (history) card.appendChild(history);
      if (c.isEditor()) {
        card.appendChild(approveControls(build, rc, ctx));
      } else {
        card.appendChild(el("p", { class: "muted", testid: "plan-viewer", text: "An editor can approve this plan." }));
      }
      return card;
    }

    if (rc.state === "planning" && (rc.feedback || []).length) {
      card.appendChild(el("h2", { class: "plan-title", tabindex: "-1", text: "code0 is revising the plan" }));
      card.appendChild(feedbackHistory(rc));
      return card;
    }

    if (!hasPlan) return null;
    // decided or finished: collapsed
    var approved = rc.approved_by && rc.approved_by.name !== undefined;
    var label = approved
      ? "Plan approved by " + (rc.approved_by.name || "someone") + (rc.approved_at ? " · " + c.fmtClock(rc.approved_at) : "")
      : "code0's plan (not approved)";
    var details = el("details", { class: "plan-collapsed" }, [
      el("summary", { testid: "plan-approved", text: label }),
      planBody(rc),
    ]);
    card.appendChild(details);
    var hist = feedbackHistory(rc);
    if (hist) card.appendChild(hist);
    return card;
  }

  function planSignature(build) {
    var rc = build.repo_change;
    if (!rc) return "";
    return JSON.stringify([rc.state, rc.plan_version, rc.revisions_left, rc.plan_mock_url, rc.plan_note,
      rc.approved_by, rc.approved_at, (rc.feedback || []).length, rc.can_approve, c.isEditor(), build.status,
      rc.plan && rc.plan.summary, rc.detected_test]);
  }

  // ====================================================================================================
  // Build page: publishing + pull request panels
  // ====================================================================================================

  function testsSummary(rc) {
    var t = rc.tests;
    if (!t) return null;
    var cmd = t.command ? el("code", { text: t.command }) : null;
    var total = (t.passed || 0) + (t.failed || 0) + (t.errors || 0);
    var counts = [];
    if (typeof t.passed === "number") counts.push(t.passed + " passed");
    if (typeof t.duration_s === "number" && t.duration_s > 0) counts.push(Math.max(1, Math.round(t.duration_s)) + " s");
    var pre = typeof t.pre_existing === "number" ? t.pre_existing : 0;
    if (t.status === "passed" && pre) {
      return ["Tests: " + (typeof t.passed === "number" ? t.passed + " passed; " : "") + pre +
              (pre === 1 ? " was" : " were") + " already failing before this change (not touched)"];
    }
    if (t.status === "passed") {
      return ["Tests passed", cmd ? " — " : "", cmd, counts.length ? " (" + counts.join(", ") + ")" : ""];
    }
    if (t.status === "failed") {
      var bad = (t.failed || 0) + (t.errors || 0);
      return ["Tests failed — the pull request stays a draft",
              pre && bad >= pre ? " (" + (bad - pre) + " new, " + pre + " already failing before)"
                : (bad && total ? " (" + bad + " of " + total + " failed)" : "")];
    }
    if (t.status === "not_run") return ["Tests weren't run: " + (t.note || "no reason was recorded") + "."];
    var rule = t.note || (rc.detected_test && rc.detected_test.rule) || "no test command found";
    return ["No tests found (" + rule + ")"];
  }

  function testsBlock(rc) {
    var parts = testsSummary(rc);
    if (!parts) return null;
    var block = el("div", { class: "pr-tests-block" }, [
      el("p", { class: "pr-tests", testid: "pr-tests" }, parts)]);
    var ids = rc.tests && Array.isArray(rc.tests.pre_existing_ids) ? rc.tests.pre_existing_ids.slice(0, 20) : [];
    if (ids.length) {
      var more = (rc.tests.pre_existing || 0) - ids.length;
      block.appendChild(el("details", { class: "pr-tests-details" }, [
        el("summary", { text: "Tests that were already failing" }),
        el("pre", { class: "tail", testid: "pr-tests-preexisting",
                    text: ids.join("\n") + (more > 0 ? "\n… and " + more + " more" : "") }),
      ]));
    }
    var tail = rc.tests && rc.tests.tail ? String(rc.tests.tail) : "";
    if (tail.trim()) {
      block.appendChild(el("details", { class: "pr-tests-details" }, [
        el("summary", { text: "Last lines of the test output" }),
        el("pre", { class: "tail", testid: "pr-tests-tail", text: tail.split("\n").slice(-40).join("\n") }),
      ]));
    }
    return block;
  }

  function ciLine(rc) {
    var ci = rc.ci;
    if (ci && typeof ci.total === "number") {
      var parts = [(ci.success || 0) + " passed"];
      if (ci.pending) parts.push(ci.pending + " pending");
      if (ci.failed) parts.push(ci.failed + " failed");
      return ci.total + " check" + (ci.total === 1 ? "" : "s") + ": " + parts.join(", ");
    }
    return rc.watch_note || "No checks reported yet.";
  }

  function previewNode(rc) {
    var url = c.safeHttpUrl(rc.preview_url);
    if (url) return el("a", { href: url, target: "_blank", rel: "noopener", testid: "pr-preview-link", text: url });
    if (rc.watch_note && !rc.watching) return document.createTextNode(rc.watch_note);
    return document.createTextNode(rc.watching ? "No preview deploy reported yet" : "This repo's CI didn't report a preview deploy.");
  }

  function shotsBlock(rc) {
    var shots = (rc.shots || []).filter(function (s) { return c.safeHttpUrl(s.before_url) && c.safeHttpUrl(s.after_url); });
    var box = el("div", { class: "pr-shots", testid: "pr-shots" });
    if (!shots.length) {
      box.appendChild(el("p", { class: "muted", testid: "pr-shots-note",
                                text: rc.shots_note || "No screenshots were taken." }));
      return box;
    }
    shots.forEach(function (s) {
      var label = (s.label || s.path || "Page") + (s.path ? " (" + s.path + ")" : "");
      function shotImg(url, kind, testid) {
        var u = c.safeHttpUrl(url);
        return el("figure", { class: "pr-shot" }, [
          el("figcaption", { class: "muted small", text: kind }),
          el("a", { href: u, target: "_blank", rel: "noopener" }, [
            el("img", { src: u, alt: kind + ": " + label, testid: testid, loading: "lazy" })]),
        ]);
      }
      box.appendChild(el("div", { class: "pr-shot-row" }, [
        el("h4", { class: "pr-shot-label", text: label }),
        el("div", { class: "pr-shot-pair" }, [shotImg(s.before_url, "Before", "pr-shot-before"),
                                               shotImg(s.after_url, "After", "pr-shot-after")]),
      ]));
    });
    return box;
  }

  function prPanel(build) {
    var rc = build.repo_change, pr = rc.pr;
    var panel = el("section", { class: "card pr-panel result-ok", testid: "pr-panel" });
    var merged = pr && pr.state && pr.state !== "open";
    var badge = merged ? { text: pr.state === "merged" ? "Merged" : "Closed", tone: "grey" }
      : pr && pr.draft ? { text: "Draft", tone: "grey" } : { text: "Ready for review", tone: "green" };
    panel.appendChild(el("div", { class: "pr-head" }, [
      el("h2", { tabindex: "-1", text: pr ? "Pull request #" + pr.number : "Pull request" }),
      el("span", { class: "badge badge-" + badge.tone, testid: "pr-state", text: badge.text }),
    ]));
    var link = pr ? c.safeHttpUrl(pr.url) : null;
    if (link) {
      panel.appendChild(el("div", { class: "row" }, [
        el("a", { href: link, target: "_blank", rel: "noopener", class: "btn btn-primary", testid: "pr-link",
                  text: "Open on GitHub" })]));
    }
    if (rc.summary) panel.appendChild(el("p", { class: "pr-summary brief-text", testid: "pr-summary", text: rc.summary }));
    var tests = testsBlock(rc);
    if (tests) panel.appendChild(tests);
    panel.appendChild(el("p", { class: "pr-line", testid: "pr-preview-line" }, [
      el("strong", { text: "Preview: " }), el("span", { testid: "pr-preview" }, [previewNode(rc)])]));
    panel.appendChild(el("p", { class: "pr-line", testid: "pr-ci-line" }, [
      el("strong", { text: "CI: " }), el("span", { testid: "pr-ci", text: ciLine(rc) })]));
    panel.appendChild(el("h3", { text: "Screenshots" }));
    panel.appendChild(shotsBlock(rc));
    if ((rc.risks || []).length) {
      panel.appendChild(el("h3", { text: "Risks" }));
      panel.appendChild(el("ul", { class: "pr-risks", testid: "pr-risks" },
        rc.risks.map(function (r) { return el("li", { text: r }); })));
    }
    panel.appendChild(el("p", { class: "muted small", testid: "pr-no-merge",
                                text: "code0 never merges — review and merge it on GitHub." }));
    return panel;
  }

  // ctx: {update(buildDetail), reload()}
  function publishPanel(build, ctx) {
    var rc = build.repo_change;
    var panel = el("section", { class: "card publish-panel result-retrying", testid: "publish-panel" });
    panel.appendChild(el("h2", { tabindex: "-1", text: "Opening the pull request…" }));
    if (rc.publish_error) {
      panel.appendChild(el("p", { class: "form-error", testid: "publish-error", role: "alert", text: rc.publish_error }));
      if (c.isEditor() && rc.can_publish) {
        var err = el("p", { class: "form-error", testid: "publish-retry-error", role: "alert", hidden: true });
        var retry = el("button", { type: "button", class: "btn btn-primary", testid: "publish-retry", text: "Try again" });
        retry.addEventListener("click", async function () {
          err.hidden = true;
          retry.disabled = true;
          retry.textContent = "Trying…";
          try {
            ctx.update(await c.api("POST", "/api/builds/" + enc(build.id) + "/publish", {}), "result");
          } catch (e) {
            c.clear(err);
            appendNodes(err, c.errorNodes(e));
            err.hidden = false;
            retry.disabled = false;
            retry.textContent = "Try again";
            if (e.status === 409) ctx.reload();
          }
        });
        panel.appendChild(el("div", { class: "row" }, [retry]));
        panel.appendChild(err);
      } else if (!c.isEditor()) {
        panel.appendChild(el("p", { class: "muted small", testid: "publish-viewer", text: "An editor can try again." }));
      }
    } else {
      panel.appendChild(el("p", { class: "muted", text: "code0 is pushing branch " + rc.branch + " and opening the pull request." }));
    }
    return panel;
  }

  window.code0repo = {
    setupHome: setupHome, planCard: planCard, planSignature: planSignature, prPanel: prPanel,
    publishPanel: publishPanel, updatedText: updatedText,
  };
})();
