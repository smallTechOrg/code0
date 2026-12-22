"""R3 gate — ONE REAL repo change, with the real Claude CLI, over the HTTP API against a live ``python -m code0`` on
port 8018, GitHub served by ``fake_github.py`` and Zer0's token exchange by ``fake_zer0_exchange.py`` (never real
GitHub, never a real tenant repo).

Skipped unless ``CODE0_REAL_CLAUDE=1`` and ``CODE0_REAL_E2E=1`` (it spends two real sessions of quota):

    CODE0_REAL_CLAUDE=1 CODE0_REAL_E2E=1 uv run pytest tests/e2e/test_real_repo_change.py -q -s

The fake GitHub is seeded with ``acme-org/greeter`` = ``tests/fixtures/repo_pyapp`` (default branch ``main``,
protected); the fake exchange connects ``acme`` → ``acme-org`` and ``smalltech`` → ``smallTechOrg``. The server
reads ``.env`` (Claude token / harness settings) but uses its own database ``code0_r3_real_test`` (recreated), a temp
data dir, ``CODE0_NOTIFIER=log``, the local runner and local storage, ``CODE0_GITHUB_SOURCE=zer0`` and
``CODE0_DEV_LOGIN=1``; every worker is started through ``tests/e2e/worker_env_probe.py``.

Steps: dev sign-in as an ``acme`` editor → ``GET /api/github/repos`` lists the repo → ``POST /api/changes`` →
poll (≤ 30 min) to ``awaiting_approval`` and check the plan (``greet/app.py``, ``ui_change``, a test command, a
mock picture that answers 200 ``image/png``) → approve → poll (≤ 3 h; usage-limit pauses extend it) to ``succeeded``.

Asserts: the pull request is not a draft and the tests passed; on the fake GitHub PR #1 has head ``code0/<id>``,
base ``main`` and a body with "## Tests", "Passed" and "## Screenshots" (two ``/shots/`` images that answer 200 PNG,
or the sentence "Screenshots weren't taken: …" — the test prints which); the branch's ``greet/app.py`` says
"Hello, code0"; ``main`` is exactly the seed commit; the push log is exactly ``[refs/heads/code0/<id>]``; no worker
had a ``*GITHUB*`` / ``GH_TOKEN`` variable (B3); no stored stream chunk or log under the data dir holds a GitHub
token (``ghs_fake_``) or a Zer0 delegation (``z0d_``); a ``smalltech`` viewer gets 404 on the build; the server log
has ``claude_call`` lines of kinds ``repo_plan`` and ``repo_change`` and a ``publish_opened`` line (the
roadmap's "event=publish outcome=opened" is how the code logs it: ``event=publish_opened``).
"""

from __future__ import annotations

import re
import subprocess
import time

import httpx
import pytest

from e2e_support import (
    FIXTURES,
    GIT_ENV,
    TERMINAL_STATUSES,
    b3_violations,
    db_url,
    log_has_claude_call,
    prepare_database,
    read_worker_probe,
    start_fake_exchange,
    start_fake_github,
    start_server,
    stop_server,
    worker_probe_env,
)

pytestmark = [pytest.mark.real_claude, pytest.mark.real_e2e, pytest.mark.timeout(7 * 3600)]

PORT = 8018
DB_NAME = "code0_r3_real_test"
REPO = "acme-org/greeter"
PAT = "ghp_real_e2e_fake_github_token_" + "R" * 12      # the fake GitHub's own token; never a real one
REQUEST = ('On the home page, change the heading from "Hello, world" to "Hello, code0", '
           'and update the test that checks the heading.')
# the two plain settings every code0 process inherits; a credential would be a ``*TOKEN*`` / ``GH_TOKEN`` name
GITHUB_CONFIG_NAMES = {"CODE0_GITHUB_API_URL", "CODE0_GITHUB_SOURCE"}
PLAN_TIMEOUT_S = 30 * 60
CHANGE_TIMEOUT_S = 3 * 3600
POLL_S = 10


@pytest.fixture(scope="module")
def fake_github(tmp_path_factory):
    fake = start_fake_github(PAT, tmp_path_factory.mktemp("real_repo_github"),
                             seed={REPO: FIXTURES / "repo_pyapp"})
    yield fake
    fake.stop()


@pytest.fixture(scope="module")
def fake_exchange(fake_github):
    fake = start_fake_exchange({"acme": "acme-org", "smalltech": "smallTechOrg"}, fake_github.url)
    yield fake
    fake.stop()


@pytest.fixture(scope="module")
def server(tmp_path_factory, fake_github, fake_exchange):
    base = tmp_path_factory.mktemp("real_repo_change")
    url = db_url(DB_NAME)
    prepare_database(url)
    probe = base / "worker-probe.jsonl"
    srv = start_server(PORT, {
        "CODE0_ENV_FILE": None,      # read .env (token, harness) from the project root
        "CODE0_CLAUDE_BIN": None,    # the real CLI (from .env or the default `claude`)
        "CODE0_DATABASE_URL": url,
        "CODE0_NOTIFIER": "log",     # never a real Slack DM from a test
        "CODE0_RUNNER": "local",     # B3 locally: LocalRunner strips DB env/secrets, CODE0_STORAGE=service
        "CODE0_STORAGE": "local",
        "CODE0_ZER0_ISSUER": fake_exchange.url, "CODE0_ZER0_CLIENT_SECRET": fake_exchange.client_secret,
        "CODE0_GITHUB_SOURCE": "zer0", "CODE0_GITHUB_API_URL": fake_github.url,
        "CODE0_DEV_LOGIN": "1",
        **worker_probe_env(probe),
    }, data_dir=base / "data", log_path=base / "server.log", timeout=90)
    srv.probe = probe
    print(f"\nserver log: {srv.log_path}\ndata dir:   {srv.data_dir}")
    yield srv
    stop_server(srv)


def _poll(api, build_id: str, want: set[str], budget_s: float) -> dict:
    """Poll the build until its status is in ``want`` (or terminal); usage-limit pauses extend the budget."""
    deadline = time.monotonic() + budget_s
    last = None
    while True:
        r = api.get(f"/api/builds/{build_id}")
        assert r.status_code == 200, r.text
        build = r.json()
        key = (build["status"], build["stage"])
        if key != last:
            last = key
            print(f"  {time.strftime('%H:%M:%S')} {build_id} status={build['status']} stage={build['stage']}")
        if build["status"] in want or build["status"] in TERMINAL_STATUSES:
            return build
        if build["status"] == "paused":
            deadline += POLL_S
        assert time.monotonic() < deadline, f"{build_id} still {build['status']} after {budget_s}s"
        time.sleep(POLL_S)


def _fail_text(build: dict) -> str:
    return (f"{build['status']}: {build.get('failure_kind')} — {build.get('failure_reason')}\n"
            f"{build.get('output_tail') or ''}")


def _git(bare, *args: str) -> str:
    return subprocess.run(["git", "--git-dir", str(bare), *args], env=GIT_ENV, check=True,
                          capture_output=True, text=True).stdout.strip()


def _has_event(log_text: str, event: str) -> bool:
    import json

    for line in log_text.splitlines():
        if line.lstrip().startswith("{") and event in line:
            try:
                if json.loads(line).get("event") == event:
                    return True
            except ValueError:
                continue
    return False


def _png_ok(url: str) -> bool:
    r = httpx.get(url, timeout=30)
    return r.status_code == 200 and r.headers.get("content-type", "").startswith("image/png") \
        and r.content.startswith(b"\x89PNG")


def test_real_repo_change_ends_as_a_ready_pull_request(server, fake_github, api_factory):
    acme = api_factory(server.url, "ana@acme.example", "editor", "Ana Acme", tenant="acme")
    bare = fake_github.root / "acme-org" / "greeter.git"
    seed_sha = fake_github.bare_ref(REPO)
    assert seed_sha

    # 1. the repo is listed for the team; start the change
    repos = acme.get("/api/github/repos")
    assert repos.status_code == 200, repos.text
    assert REPO in [r["full_name"] for r in repos.json()["repos"]], repos.text
    r = acme.post("/api/changes", json={"repo": REPO, "request": REQUEST})
    assert r.status_code == 201, r.text
    build_id = r.json()["id"]
    print(f"change {build_id}: {server.url}/b/{build_id}")

    # 2. the plan
    planned = _poll(acme, build_id, {"awaiting_approval"}, PLAN_TIMEOUT_S)
    assert planned["status"] == "awaiting_approval", _fail_text(planned)
    rc = planned["repo_change"]
    plan = rc["plan"]
    assert "greet/app.py" in [f["path"] for f in plan["files"]], plan
    assert plan["ui_change"] is True and plan["test_command"], plan
    assert rc["plan_mock_url"], rc
    assert _png_ok(rc["plan_mock_url"]), rc["plan_mock_url"]
    print(f"  plan: {plan['summary']!r}; tests: {plan['test_command']!r}; "
          f"{len(plan['files'])} file(s); mock ok")

    # 3. approve, wait for the pull request
    r = acme.post(f"/api/builds/{build_id}/plan/approve", json={"plan_version": rc["plan_version"]})
    assert r.status_code == 202, r.text
    final = _poll(acme, build_id, {"succeeded"}, CHANGE_TIMEOUT_S)
    assert final["status"] == "succeeded", _fail_text(final)
    done = final["repo_change"]
    assert done["pr"] and done["pr"]["draft"] is False, done["pr"]
    assert done["tests"]["status"] == "passed", done["tests"]

    # 4. the pull request on the fake GitHub
    gh = httpx.get(f"{fake_github.url}/repos/{REPO}/pulls/1", headers={"Authorization": f"token {PAT}"}, timeout=30)
    assert gh.status_code == 200, gh.text
    pr = gh.json()
    assert (pr["head"]["ref"], pr["base"]["ref"], pr["draft"]) == (f"code0/{build_id}", "main", False), pr
    body = pr["body"]
    for part in ("## Tests", "Passed", "## Screenshots"):
        assert part in body, body
    shots = re.findall(r"!\[(?:before|after)\]\((\S+?)\)", body)
    if shots:
        assert len(shots) == 2 and all("/shots/" in u and _png_ok(u) for u in shots), shots
        print(f"  screenshots: two /shots/ images, both 200 PNG")
    else:
        assert "Screenshots weren't taken:" in body, body
        print("  screenshots: " + next(ln for ln in body.splitlines() if "Screenshots weren't taken" in ln))

    # 5. the repository: the branch has the change, main is untouched, exactly one ref was pushed
    assert "Hello, code0" in _git(bare, "show", f"refs/heads/code0/{build_id}:greet/app.py")
    assert fake_github.bare_ref(REPO) == seed_sha
    pushed = [ln.split("\t")[1] for ln in (fake_github.root / "_pushlog.tsv").read_text().splitlines() if ln.strip()]
    assert pushed == [f"refs/heads/code0/{build_id}"], pushed

    # 6. B3 and no secret on disk
    probes = read_worker_probe(server.probe, build_id)
    assert len(probes) >= 2, probes                         # the plan session and the change session
    for rec in probes:
        assert b3_violations(rec) == [], rec
        assert set(rec["github_like"]) <= GITHUB_CONFIG_NAMES, rec      # settings, never a credential
    for f in sorted(server.data_dir.rglob("*")):
        if f.is_file() and f.stat().st_size < 50 * 1024 * 1024:
            text = f.read_bytes()
            assert b"ghs_fake_" not in text and b"z0d_" not in text, f"a token reached {f}"

    # 7. isolation: another team's viewer cannot see it
    other = api_factory(server.url, "viewer@smalltech.example", "viewer", "Sam Smalltech", tenant="smalltech")
    assert other.get(f"/api/builds/{build_id}").status_code == 404

    # 8. the logs
    log = server.log_text()
    assert log_has_claude_call(log, "repo_plan"), "no claude_call kind=repo_plan in the logs"
    assert log_has_claude_call(log, "repo_change"), "no claude_call kind=repo_change in the logs"
    assert _has_event(log, "publish_opened"), "no publish_opened line in the logs"
