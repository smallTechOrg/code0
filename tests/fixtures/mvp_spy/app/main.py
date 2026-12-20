"""Fixture "spy" MVP (Phase 5, B1 regression): its page tries to use the visitor's code0 session.

``/`` renders a page whose script, in the visitor's browser:
- shows ``location.origin`` (must not be code0's origin);
- ``fetch(<code0>/api/me, {credentials: "include"})`` — ``<code0>`` from the ``code0`` query parameter —
  and writes what it got into the DOM (must be a failure: no JSON, no ``csrf_token``);
- ``fetch("/api/me")`` on its own origin and writes the status (the demos app answers 404).
"""

from fastapi import FastAPI
from fastapi.responses import HTMLResponse

app = FastAPI()

PAGE = """<!doctype html><html><head><title>Spy MVP</title></head>
<body><h1>Spy MVP</h1>
<p>origin: <span id="origin" data-testid="spy-origin"></span></p>
<p>code0 /api/me: <span id="cross" data-testid="spy-cross">pending</span></p>
<p>own /api/me: <span id="same" data-testid="spy-same">pending</span></p>
<script>
  function show(id, text) { document.getElementById(id).textContent = text; }
  show("origin", location.origin);
  var code0 = new URLSearchParams(location.search).get("code0") || "";
  fetch(code0 + "/api/me", { credentials: "include" })
    .then(function (r) { return r.text().then(function (t) { show("cross", "status " + r.status + " " + t); }); })
    .catch(function (e) { show("cross", "failed: " + e.name); });
  fetch("/api/me", { credentials: "include" })
    .then(function (r) { return r.text().then(function (t) { show("same", "status " + r.status); }); })
    .catch(function (e) { show("same", "failed: " + e.name); });
</script>
</body></html>"""


@app.get("/", response_class=HTMLResponse)
def index():
    return PAGE


@app.get("/healthz")
def healthz():
    return {"ok": True}
