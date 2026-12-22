// Landing / sign-in page: show the Zer0 button / "not configured" text and the dev box from server flags.
(function () {
  "use strict";
  var body = document.body;
  var params = new URLSearchParams(window.location.search);
  var next = params.get("next") || "/";
  // same rule as the server's safe_next: path-only, no "//" or "/\", no backslash or control characters
  if (next.charAt(0) !== "/" || next.charAt(1) === "/" || next.charAt(1) === "\\" || /[\\\u0000-\u001f\u007f]/.test(next)) next = "/";
  var zer0 = document.getElementById("signin-zer0");
  if (body.dataset.zer0 === "1") {
    // the home page ("/") needs no ?next=; any other safe path rides along
    var href = next === "/" ? "/auth/zer0/start" : "/auth/zer0/start?next=" + encodeURIComponent(next).replace(/%2F/g, "/");
    zer0.href = href;
    zer0.hidden = false;
    document.getElementById("signin-hint").hidden = false;
    var head = document.getElementById("header-signin");
    head.href = href;
    head.hidden = false;
  } else {
    document.getElementById("signin-not-configured").hidden = false;
  }
  if (body.dataset.dev === "1") {
    document.getElementById("dev-next").value = next;
    document.getElementById("dev-login-form").hidden = false;
  }
  // Only known codes show text (fixed wording); anything else in ?error= is ignored, so a crafted
  // link can't put arbitrary words on the sign-in page.
  var ERRORS = {
    signin_failed: "Sign-in didn't complete. Please try again.",
    session_expired: "Your session ended. Please sign in again.",
    not_allowed: "You don't have access to code0. Ask a Zer0 admin to add you."
  };
  var err = params.get("error");
  if (err && Object.prototype.hasOwnProperty.call(ERRORS, err)) {
    var box = document.querySelector('[data-testid="login-error"]');
    box.textContent = ERRORS[err];
    box.hidden = false;
  }
})();
