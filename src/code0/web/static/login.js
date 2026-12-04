// Sign-in page: show the Zer0 button / "not configured" text and the dev box from server flags.
(function () {
  "use strict";
  var body = document.body;
  var params = new URLSearchParams(window.location.search);
  var next = params.get("next") || "/";
  if (next.charAt(0) !== "/" || next.charAt(1) === "/") next = "/";
  var zer0 = document.getElementById("signin-zer0");
  if (body.dataset.zer0 === "1") {
    zer0.href = "/auth/zer0/start?next=" + encodeURIComponent(next);
    zer0.hidden = false;
  } else {
    document.getElementById("signin-not-configured").hidden = false;
  }
  if (body.dataset.dev === "1") {
    document.getElementById("dev-next").value = next;
    document.getElementById("dev-login-form").hidden = false;
  }
  var err = params.get("error");
  if (err) {
    var box = document.querySelector('[data-testid="login-error"]');
    box.textContent = err.slice(0, 300);
    box.hidden = false;
  }
})();
