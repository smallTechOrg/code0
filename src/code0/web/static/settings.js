// Settings (Phase 4, admins only): the team's Claude login — which login builds use, where it is kept,
// save (password field; never shown again), "Test login" and remove. Every server string is rendered
// with textContent; the token is never read back from the API (it never returns it).
(function () {
  "use strict";
  var c = window.code0;
  var TOKEN_MIN = 20, TOKEN_MAX = 1000;
  var status = null;

  function $(id) { return document.getElementById(id); }

  function fmtDay(iso) {
    if (!iso) return "";
    return new Date(iso).toLocaleDateString([], { day: "numeric", month: "short" });
  }

  function sourceText(st) {
    if (st.source === "tenant") {
      var saved = [];
      if (st.updated_at) saved.push("saved " + fmtDay(st.updated_at));
      if (st.updated_by && st.updated_by.name) saved.push("by " + st.updated_by.name);
      return "This team's own Claude login" + (saved.length ? " (" + saved.join(" ") + ")" : "");
    }
    if (st.source === "owner") {
      return st.shared ? "smallTech's shared Claude login" : "smallTech's Claude login (set by the code0 operator)";
    }
    return "No Claude login — builds can't start";
  }

  function storeText(store) {
    if (store === "secretmanager") return "Saved in Secret Manager";
    if (store === "db") return "Saved encrypted in the database";
    return "This code0 uses one shared Claude login set by smallTech; team logins are turned off.";
  }

  function checkLine(check) {
    var line = $("claude-token-check");
    line.className = "";
    if (status && status.shared) {
      line.className = "muted";
      line.textContent = "Test login checks your team's own login.";
      return;
    }
    if (status && status.source === "none") {
      line.className = "muted";
      line.textContent = "Save a login first.";
      return;
    }
    if (!check) { line.textContent = ""; return; }
    line.className = check.ok ? "ok-line" : "bad-line";
    line.dataset.ok = check.ok ? "1" : "0";
    line.textContent = (check.message || (check.ok ? "Claude login works" : "Claude didn't answer")) +
      (check.at ? " · " + c.fmtAgo(check.at) : "");
  }

  function showError(message) {
    var box = $("claude-login-error");
    box.textContent = message || "";
    box.hidden = !message;
  }

  function render(st) {
    status = st;
    $("claude-login-loading").hidden = true;
    $("claude-login-body").hidden = false;
    $("claude-login-source").textContent = sourceText(st);
    $("claude-login-source").dataset.source = st.source;
    $("claude-login-store").textContent = storeText(st.store);
    var problem = $("claude-login-problem");
    problem.textContent = st.problem || "";
    problem.hidden = !st.problem;
    var perTeam = st.store !== "env";
    $("claude-token-form").hidden = !perTeam;
    $("claude-token-remove").hidden = !(perTeam && st.source === "tenant");
    $("claude-token-test").disabled = st.source === "none" || !!st.shared;
    $("claude-shared-note").hidden = !st.shared;
    $("claude-default-note").hidden = !st.default_for_others;
    $("claude-current").hidden = !perTeam && st.source === "none";
    $("claude-current").classList.toggle("is-last", !perTeam);   // env store: no empty ruled row below
    checkLine(st.check);
  }

  async function load() {
    try {
      render(await c.api("GET", "/api/tenant/claude"));
    } catch (e) {
      if (e.status === 401) return;
      $("claude-login-loading").textContent = e.status === 403
        ? "Only code0 admins can change settings" : "Couldn't load the Claude login: " + e.message;
    }
  }

  function setup() {
    var form = $("claude-token-form");
    var input = $("claude-token-input");
    var save = $("claude-token-save");
    var saved = $("claude-token-saved");
    input.addEventListener("input", function () { saved.hidden = true; input.removeAttribute("aria-invalid"); });
    form.addEventListener("submit", async function (ev) {
      ev.preventDefault();
      showError("");
      saved.hidden = true;
      var token = input.value.trim();
      if (token.length < TOKEN_MIN || token.length > TOKEN_MAX || /\s/.test(token)) {
        input.setAttribute("aria-invalid", "true");
        showError("Paste the whole token: " + TOKEN_MIN + "–" + TOKEN_MAX + " characters with no spaces or line breaks.");
        input.focus();
        return;
      }
      save.disabled = true;
      save.textContent = "Saving…";
      try {
        var st = await c.api("PUT", "/api/tenant/claude", { token: token });
        input.value = "";      // never kept on the page after saving
        render(st);
        saved.hidden = false;
      } catch (e) {
        showError(e.message);
      }
      save.disabled = false;
      save.textContent = "Save";
    });

    var test = $("claude-token-test");
    test.addEventListener("click", async function () {
      showError("");
      test.disabled = true;
      test.textContent = "Testing…";
      var line = $("claude-token-check");
      line.className = "muted";
      line.textContent = "Asking Claude…";
      try {
        var res = await c.api("POST", "/api/tenant/claude/check");
        checkLine({ ok: !!res.ok, message: res.message, at: new Date().toISOString() });
      } catch (e) {
        checkLine(status ? status.check : null);
        showError(e.message);   // e.g. "Try again in a minute."
      }
      test.textContent = "Test login";
      test.disabled = !!status && (status.source === "none" || !!status.shared);
    });

    var remove = $("claude-token-remove");
    remove.addEventListener("click", async function () {
      var msg = status && status.default_for_others
        ? "Remove this login? Teams without their own login will use the code0 operator's login."
        : "Remove this team's Claude login? New builds will use smallTech's shared login and take turns with other teams.";
      if (!window.confirm(msg)) return;
      showError("");
      remove.disabled = true;
      try {
        render(await c.api("DELETE", "/api/tenant/claude"));
        $("claude-token-saved").hidden = true;
      } catch (e) {
        showError(e.message);
      }
      remove.disabled = false;
    });
  }

  // Round 2 R3: read-only — whether GitHub works for this admin through Zer0 (code0 stores no GitHub key).
  async function loadGitHub() {
    var loading = $("github-loading");
    try {
      var st = await c.api("GET", "/api/github/status");
      loading.hidden = true;
      if (st.available) {
        $("github-account-name").textContent = st.account || "your team's GitHub";
        $("github-account").hidden = false;
      } else {
        $("github-message").textContent = st.message || "GitHub isn't available for your team yet.";
        $("github-message").hidden = false;
        $("github-zer0-message").textContent = st.zer0_message || "";
        $("github-zer0-message").hidden = !st.zer0_message;
      }
    } catch (e) {
      if (e.status === 401) return;
      loading.textContent = "Couldn't check GitHub: " + e.message;
    }
  }

  async function main() {
    var me;
    try {
      me = await c.boot();
    } catch (e) {
      if (e.status !== 401) c.showError("Couldn't load your account: " + e.message);
      return;
    }
    $("settings-title").textContent = "Settings — " + (me.tenant || "");
    document.title = "Settings — " + (me.tenant || "code0");
    setup();
    load();
    loadGitHub();
  }

  main();
})();
