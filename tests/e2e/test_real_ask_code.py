"""R4 gate — ONE REAL ``ask_code``, with the real Claude CLI, over MCP against a live ``python -m code0`` on port
8021 (own database ``code0_r4_real_test``). GitHub is ``fake_github.py`` seeded with ``acme-org/greeter`` =
``tests/fixtures/repo_pyapp``; Zer0 is the fake signer + fake token exchange connecting ``acme`` → ``acme-org``
(never real GitHub, never the real Zer0).

Skipped unless ``CODE0_REAL_CLAUDE=1`` and ``CODE0_REAL_E2E=1`` (it spends one real, short session of quota):

    CODE0_REAL_CLAUDE=1 CODE0_REAL_E2E=1 uv run pytest tests/e2e/test_real_ask_code.py -q -s

The server reads ``.env`` (Claude token) but uses its own database, a temp data dir, ``CODE0_NOTIFIER=log``, the
local runner and local storage, ``CODE0_GITHUB_SOURCE=zer0``; every worker starts through
``tests/e2e/worker_env_probe.py`` wrapping the real worker.

Steps: a linked ``acme`` VIEWER calls ``ask_code`` (``running`` → poll ``get_status`` ≤ 10 min). Asserts: status
``answered``; the answer names ``greet/app.py`` and ``Hello, Ada`` (or ``Hello, <name>``); ``files`` has
``greet/app.py`` with a ``/blob/<base_sha>/`` URL; ≤ 3000 characters; the worker holds no GitHub credential and no
secret (the probe records names only; locally the worker also inherits plain ``CODE0_*`` settings — Cloud Run's job
gets only ``CODE0_ASK_CLAIM`` / ``CODE0_STORAGE`` / ``CODE0_INTERNAL_URL`` — so every other ``CODE0_*`` name must not
look like a secret); the logs hold one ``claude_call`` of kind ``ask`` and one ``ask_answered`` (the roadmap's
"event=ask outcome=answered" is how the code logs it); nothing is in storage outside ``asks/<id>/``.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from contextlib import asynccontextmanager

import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from e2e_support import (
    FIXTURES,
    db_url,
    prepare_database,
    read_worker_probe,
    start_fake_github,
    start_fake_signer,
    start_server,
    stop_server,
    worker_probe_env,
)

pytestmark = [pytest.mark.real_claude, pytest.mark.real_e2e, pytest.mark.timeout(30 * 60)]

PORT = 8021
DB_NAME = "code0_r4_real_test"
REPO = "acme-org/greeter"
PAT = "ghp_real_ask_fake_github_token_" + "R" * 12      # the fake GitHub's own token; never a real one
MCP_TOKEN = "real-ask-mcp-bearer-" + "M" * 24
QUESTION = "What does GET /api/greet?name=Ada return, and which file implements it?"
ANSWER_BUDGET_S = 10 * 60
POLL_S = 5
ALLOWED_CODE0 = {"CODE0_ASK_CLAIM", "CODE0_STORAGE", "CODE0_INTERNAL_URL"}
SECRETISH = re.compile(r"TOKEN|SECRET|KEY|PASSWORD|DATABASE|CREDENTIAL|CLAIM")
GITHUB_CONFIG_NAMES = {"CODE0_GITHUB_API_URL", "CODE0_GITHUB_SOURCE"}


@pytest.fixture(scope="module")
def fake_github(tmp_path_factory):
    fake = start_fake_github(PAT, tmp_path_factory.mktemp("real_ask_github"), seed={REPO: FIXTURES / "repo_pyapp"})
    yield fake
    fake.stop()


@pytest.fixture(scope="module")
def signer(fake_github):
    s = start_fake_signer(exchange={"github_url": fake_github.url, "connect": {"acme": "acme-org"}})
    yield s
    s.stop()


@pytest.fixture(scope="module")
def server(tmp_path_factory, fake_github, signer):
    base = tmp_path_factory.mktemp("real_ask_code")
    url = db_url(DB_NAME)
    prepare_database(url)
    probe = base / "worker-probe.jsonl"
    srv = start_server(PORT, {
        "CODE0_ENV_FILE": None,      # read .env (the Claude token) from the project root
        "CODE0_CLAUDE_BIN": None,    # the real CLI
        "CODE0_DATABASE_URL": url,
        "CODE0_NOTIFIER": "log",
        "CODE0_RUNNER": "local", "CODE0_STORAGE": "local",
        "CODE0_MCP_TOKEN": MCP_TOKEN,
        "CODE0_ZER0_ISSUER": signer.url, "CODE0_ZER0_CLIENT_SECRET": signer.client_secret,
        "CODE0_GITHUB_SOURCE": "zer0", "CODE0_GITHUB_API_URL": fake_github.url,
        **worker_probe_env(probe),
    }, data_dir=base / "data", log_path=base / "server.log", timeout=90)
    srv.probe = probe
    print(f"\nserver log: {srv.log_path}\ndata dir:   {srv.data_dir}")
    yield srv
    stop_server(srv)


@asynccontextmanager
async def _session(server, identity: str):
    headers = {"Authorization": f"Bearer {MCP_TOKEN}", "X-Zer0-Identity": identity}
    async with httpx2.AsyncClient(headers=headers, timeout=300) as http:
        async with Client(streamable_http_client(server.url + "/mcp", http_client=http),
                          mode="legacy", cache=None) as client:
            yield client


def _events(log_text: str, event: str, **fields) -> list[dict]:
    out = []
    for line in log_text.splitlines():
        line = line.strip()
        if line.startswith("{") and event in line:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if rec.get("event") == event and all(rec.get(k) == v for k, v in fields.items()):
                out.append(rec)
    return out


async def test_real_ask_code_answers_about_the_fixture_repo(server, signer, fake_github):
    base_sha = fake_github.bare_ref(REPO)
    assert base_sha

    def viewer() -> str:       # a fresh identity (jti) per call; a linked acme viewer
        return signer.mint_identity(role="viewer", tenant="acme", sub="u_vera_acme_0000001")

    async with _session(server, viewer()) as client:
        result = await client.call_tool("ask_code", {"repo": REPO, "question": QUESTION})
    text = "\n".join(c.text for c in result.content if getattr(c, "type", None) == "text")
    assert result.is_error is False, text
    out = result.structured_content
    ask_id = out["ask_id"]
    print(f"ask {ask_id}: first status {out['status']!r}")

    deadline = time.monotonic() + ANSWER_BUDGET_S
    while out["status"] not in ("answered", "failed"):
        assert time.monotonic() < deadline, f"{ask_id} still {out['status']} after {ANSWER_BUDGET_S}s"
        await asyncio.sleep(POLL_S)
        async with _session(server, viewer()) as client:
            polled = await client.call_tool("get_status", {"id": ask_id})
        assert polled.is_error is False, polled.content
        out = polled.structured_content

    assert out["status"] == "answered", out
    answer = out["answer"]
    print(f"answer ({len(answer)} chars): {answer[:300]!r}")
    assert len(answer) <= 3000
    assert "greet/app.py" in answer, answer
    assert "Hello, Ada" in answer or "Hello, <name>" in answer or "Hello, {name}" in answer, answer
    paths = {f["path"]: f for f in out["files"]}
    assert "greet/app.py" in paths, out["files"]
    assert f"/blob/{base_sha}/" in paths["greet/app.py"]["url"], paths["greet/app.py"]
    assert out["base_sha"] == base_sha

    # the worker: no GitHub credential, no secret
    probes = read_worker_probe(server.probe, ask_id)
    assert len(probes) == 1, probes
    rec = probes[0]
    assert rec["argv"][0] == "ask", rec
    assert set(rec["github_like"]) <= GITHUB_CONFIG_NAMES, rec                 # settings, never a credential
    names = set(rec["code0_names"])
    assert {"CODE0_ASK_CLAIM", "CODE0_INTERNAL_URL"} <= names and rec["storage"] == "service", rec
    assert not [n for n in names - ALLOWED_CODE0 if SECRETISH.search(n)], names - ALLOWED_CODE0
    assert rec["present"] and set(rec["present"]) <= {"CODE0_INTERNAL_URL"}, rec["present"]

    # the logs
    log = server.log_text()
    calls = _events(log, "claude_call", kind="ask")
    assert len(calls) == 1, calls
    assert len(_events(log, "ask_answered")) == 1, "want one ask_answered line"

    # nothing in storage outside asks/<id>/ (and no GitHub token or delegation on disk)
    bucket = server.data_dir / "bucket"
    stray = [str(p.relative_to(bucket)) for p in bucket.rglob("*")
             if p.is_file() and not str(p.relative_to(bucket)).startswith(f"asks/{ask_id}/")]
    assert stray == [], stray
    for f in sorted(server.data_dir.rglob("*")):
        if f.is_file() and f.stat().st_size < 50 * 1024 * 1024:
            data = f.read_bytes()
            assert b"ghs_fake_" not in data and b"z0d_" not in data, f"a token reached {f}"
