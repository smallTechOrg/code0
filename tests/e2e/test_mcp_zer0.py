"""R4-E — the Zer0 MCP tools against a LIVE ``python -m code0`` (port 8020, own database ``code0_r4_mcp_test``),
driven by the real ``mcp`` SDK client over HTTP exactly as Zer0's ``McpClient`` does.

The world, all fakes (never real GitHub, never the real Zer0): a ``FakeZer0Signer`` in this process that mints the
``X-Zer0-Identity`` tokens and — with its attached fake exchange — is also the server's ``CODE0_ZER0_ISSUER`` and
token endpoint; ``fake_github.py`` seeded with ``acme-org/greeter`` (= ``tests/fixtures/repo_pyapp``); the fake
Claude CLI (scenarios ``repo_change_ok`` and ``ask_ok`` side by side in one directory, picked by the prompt);
``CODE0_RUNNER=local``. ``acme`` is connected to ``acme-org``, ``smalltech`` to ``smallTechOrg``.

The tests share the module's one server and run in file order: the journey and the ask create the ids that the
access suite and the cross-tenant checks use; the last test stops the server.
"""

from __future__ import annotations

import shlex
import shutil
import sys
import time
from contextlib import asynccontextmanager

import httpx
import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from e2e_support import (
    FIXTURES,
    db_url,
    prepare_database,
    start_fake_github,
    start_fake_signer,
    start_server,
    stop_server,
)

PORT = 8020
DB_NAME = "code0_r4_mcp_test"
MCP_TOKEN = "e2e-mcp-bearer-" + "M" * 24
PAT = "ghp_mcp_e2e_fake_github_token_" + "G" * 12      # the fake GitHub's own token; never a real one
REPO = "acme-org/greeter"
REQUEST = 'On the home page, change the heading from "Hello, world" to "Hello, code0".'
QUESTION = "Which file implements /api/greet?"

UNLINKED = "Link your Slack account to Zer0 first — Zer0 sent you a one-time link."
BELOW_BUILD = "You need editor access to code0 to start builds. Ask a Zer0 admin."
BELOW_CHANGE = "You need editor access to code0 to change repos. Ask a Zer0 admin."
REPLAYED = "That request was already used once. Ask Zer0 again."
MISSING = "code0 needs to know who is asking — ask through Zer0."
UNAVAILABLE = "GitHub or Zer0 is unavailable right now. Try again in a minute."

STATE: dict[str, str] = {}      # change_id / ask_id, filled by the journey and the ask


# ---- the world -------------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def fake_github(tmp_path_factory):
    fake = start_fake_github(PAT, tmp_path_factory.mktemp("mcp_github"), seed={REPO: FIXTURES / "repo_pyapp"})
    yield fake
    fake.stop()


@pytest.fixture(scope="module")
def signer(fake_github):
    s = start_fake_signer(exchange={"github_url": fake_github.url,
                                    "connect": {"acme": "acme-org", "smalltech": "smallTechOrg"}})
    yield s
    s.stop()


@pytest.fixture(scope="module")
def server(tmp_path_factory, fake_github, signer):
    base = tmp_path_factory.mktemp("mcp_zer0")
    url = db_url(DB_NAME)
    prepare_database(url)
    scenario = base / "scenario"
    scenario.mkdir()
    for f in (FIXTURES / "streams" / "repo_change_ok").glob("*.jsonl"):     # picked by the prompt
        shutil.copy(f, scenario / f.name)
    shutil.copy(FIXTURES / "streams" / "ask_ok" / "ask.json", scenario / "ask.json")
    fake_cli = f"{shlex.quote(sys.executable)} {FIXTURES / 'fake_claude.py'}"
    srv = start_server(PORT, {
        "CODE0_ENV_FILE": "", "CODE0_DATABASE_URL": url, "CODE0_CLAUDE_BIN": fake_cli,
        "FAKE_CLAUDE_SCENARIO": str(scenario), "FAKE_CLAUDE_RECORD": str(base / "claude-calls.jsonl"),
        "CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-MCPE2E-FAKE-" + "Qz9" * 8,
        "CODE0_SESSION_SECRET": "e2e-secret-" + "v" * 40, "CODE0_NOTIFIER": "none",
        "CODE0_RUNNER": "local", "CODE0_STORAGE": "local",
        "CODE0_MCP_TOKEN": MCP_TOKEN,
        "CODE0_ZER0_ISSUER": signer.url, "CODE0_ZER0_CLIENT_SECRET": signer.client_secret,
        "CODE0_GITHUB_SOURCE": "zer0", "CODE0_GITHUB_API_URL": fake_github.url,
    }, data_dir=base / "data", log_path=base / "server.log", timeout=90)
    yield srv
    stop_server(srv)


class W:
    """Identity minting + the MCP client against the live server."""

    def __init__(self, signer, server) -> None:
        self.signer = signer
        self.server = server

    def ident(self, role: str = "editor", tenant: str = "acme", sub: str = "u_ana_acme_0000001") -> str:
        return self.signer.mint_identity(role=role, tenant=tenant, sub=sub)

    def unlinked(self, role: str = "viewer", tenant: str = "acme") -> str:
        return self.signer.mint_unlinked(role=role, tenant=tenant)

    @asynccontextmanager
    async def session(self, identity: str | None, bearer: str | None = MCP_TOKEN, url: str | None = None):
        headers = {}
        if bearer is not None:
            headers["Authorization"] = f"Bearer {bearer}"
        if identity is not None:
            headers["X-Zer0-Identity"] = identity
        async with httpx2.AsyncClient(headers=headers, timeout=60) as http:
            transport = streamable_http_client((url or self.server.url) + "/mcp", http_client=http)
            async with Client(transport, mode="legacy", cache=None) as client:
                yield client

    async def call(self, tool: str, args: dict | None = None, identity: str | None = "default"):
        if identity == "default":
            identity = self.ident()
        async with self.session(identity) as client:
            return await client.call_tool(tool, args or {})


@pytest.fixture
def w(signer, server) -> W:
    return W(signer, server)


def text_of(result) -> str:
    return "\n".join(c.text for c in result.content if getattr(c, "type", None) == "text")


async def refused(w: W, tool: str, args: dict, sentence: str, identity: str | None) -> None:
    r = await w.call(tool, args, identity=identity)
    assert (r.is_error, text_of(r)) == (True, sentence), (tool, text_of(r))
    assert r.structured_content is None


async def poll_status(w: W, id_: str, want, budget_s: float = 60.0, identity_kw: dict | None = None) -> dict:
    """``get_status`` until ``want(data)`` (a fresh read identity per call)."""
    import asyncio

    deadline = time.monotonic() + budget_s
    last = None
    while True:
        r = await w.call("get_status", {"id": id_}, identity=w.ident(**(identity_kw or {})))
        assert r.is_error is False, text_of(r)
        data = r.structured_content
        last = data
        if want(data):
            return data
        assert data.get("state") not in ("failed", "cancelled") and data.get("status") != "failed", data
        assert time.monotonic() < deadline, f"{id_} not there after {budget_s}s: {last}"
        await asyncio.sleep(1.0)


# ---- 1. the journey ---------------------------------------------------------------------------------------


async def test_journey_start_plan_approve_pull_request(w, fake_github):
    seed_sha = fake_github.bare_ref(REPO)
    assert seed_sha
    r = await w.call("start_repo_change", {"repo": REPO, "request": REQUEST})
    assert r.is_error is False, text_of(r)
    change_id = r.structured_content["change_id"]
    STATE["change_id"] = change_id

    planned = await poll_status(w, change_id,
                                lambda d: d["state"] == "awaiting_approval" and d["next_step"] == "approve_plan")
    assert planned["plan"] and planned["plan"]["files"], planned
    mock = planned["plan_mock_url"]
    assert mock and mock.startswith("http"), planned
    pic = httpx.get(mock, timeout=30)
    assert pic.status_code == 200 and pic.headers["content-type"].startswith("image/png"), mock

    ok = await w.call("approve_repo_change", {"change_id": change_id, "plan_version": planned["plan"]["version"]})
    assert ok.is_error is False, text_of(ok)

    done = await poll_status(w, change_id, lambda d: d["state"] == "pr_open", budget_s=120)
    assert done["pr"]["number"] == 1 and done["pr"]["draft"] is False, done["pr"]
    assert done["pr"]["url"].endswith("/pull/1"), done["pr"]
    assert done["tests"]["status"] == "passed", done["tests"]

    pushed = [ln.split("\t")[1] for ln in (fake_github.root / "_pushlog.tsv").read_text().splitlines() if ln.strip()]
    assert pushed == [f"refs/heads/code0/{change_id}"], pushed
    assert fake_github.bare_ref(REPO) == seed_sha

    listed = await w.call("list_builds", {"kind": "changes"}, identity=w.ident("viewer"))
    rows = [b for b in listed.structured_content["builds"] if b["id"] == change_id]
    assert len(rows) == 1 and rows[0]["pr_url"] == done["pr"]["url"], listed.structured_content


# ---- 2. ask_code -----------------------------------------------------------------------------------------


async def test_ask_code_is_answered_within_the_call(w, fake_github):
    r = await w.call("ask_code", {"repo": REPO, "question": QUESTION}, identity=w.ident("viewer"))
    assert r.is_error is False, text_of(r)
    out = r.structured_content
    assert out["status"] == "answered" and out["ask_id"].startswith("a_"), out
    assert out["files"][0]["path"] == "greet/app.py", out
    html_url = httpx.get(f"{fake_github.url}/repos/{REPO}", headers={"Authorization": f"token {PAT}"},
                         timeout=30).json()["html_url"]
    assert out["files"][0]["url"].startswith(html_url), (out["files"][0]["url"], html_url)
    STATE["ask_id"] = out["ask_id"]
    again = await w.call("get_status", {"id": out["ask_id"]}, identity=w.ident("viewer"))
    assert again.is_error is False and again.structured_content["status"] == "answered"


# ---- 3. the per-tool access suite ----------------------------------------------------------------------------

WRITES = {   # tool → (valid arguments, the sentence for a viewer)
    "start_build": ({"idea": "A tiny page that says hello, for the e2e access suite."}, BELOW_BUILD),
    "start_repo_change": ({"repo": REPO, "request": REQUEST}, BELOW_CHANGE),
    "approve_repo_change": ({"change_id": "b_zzzzzzzzzz", "plan_version": 1}, BELOW_CHANGE),
    "publish_repo_change": ({"change_id": "b_zzzzzzzzzz"}, BELOW_CHANGE),
}
ASK = {"repo": REPO, "question": QUESTION}
READS = ("list_builds", "get_status", "get_build")
ALL_TOOLS = (*READS, *WRITES, "ask_code")


def read_args(tool: str) -> dict:
    if tool == "list_builds":
        return {}
    return {"id": STATE["change_id"]} if tool == "get_status" else {"build_id": STATE["change_id"]}


@pytest.mark.parametrize("tool", list(WRITES))
async def test_a_viewer_cannot_use_a_write_tool(w, tool):
    args, sentence = WRITES[tool]
    await refused(w, tool, args, sentence, w.ident("viewer"))


@pytest.mark.parametrize("tool", list(WRITES) + ["ask_code"])
async def test_an_unlinked_person_cannot_write_or_ask(w, tool):
    args = ASK if tool == "ask_code" else WRITES[tool][0]
    await refused(w, tool, args, UNLINKED, w.unlinked("editor"))


@pytest.mark.parametrize("tool", READS)
@pytest.mark.parametrize("who", ["viewer", "editor", "unlinked"])
async def test_reads_are_open_to_viewers_editors_and_unlinked(w, tool, who):
    ident = w.unlinked("viewer") if who == "unlinked" else w.ident(who)
    r = await w.call(tool, read_args(tool), identity=ident)
    assert r.is_error is False, text_of(r)
    assert r.structured_content is not None


async def test_a_viewer_can_ask_code(w):
    r = await w.call("ask_code", ASK, identity=w.ident("viewer"))
    assert r.is_error is False, text_of(r)
    assert r.structured_content["status"] in ("answered", "running"), r.structured_content


# replay: the first call spends the jti on something that is refused downstream, so no work is created
REPLAY_ARGS = {
    "start_build": ({"idea": "A tiny page that says hello, for the e2e replay check."}, "ghost"),
    "start_repo_change": ({"repo": "acme-org/missing-repo", "request": REQUEST}, "acme"),
    "approve_repo_change": ({"change_id": "b_zzzzzzzzzz", "plan_version": 1}, "acme"),
    "publish_repo_change": ({"change_id": "b_zzzzzzzzzz"}, "acme"),
    "ask_code": ({"repo": "acme-org/missing-repo", "question": QUESTION}, "acme"),
}


@pytest.mark.parametrize("tool", list(REPLAY_ARGS))
async def test_a_replayed_jti_is_refused(w, tool):
    args, tenant = REPLAY_ARGS[tool]
    token = w.ident("editor", tenant=tenant, sub=f"u_replay_{tool}")
    first = await w.call(tool, args, identity=token)
    assert text_of(first) != REPLAYED, text_of(first)
    await refused(w, tool, args, REPLAYED, token)


@pytest.mark.parametrize("tool", ALL_TOOLS)
async def test_no_identity_header_is_refused(w, tool):
    args = {"idea": "x" * 20} if tool == "start_build" else (
        ASK if tool == "ask_code" else WRITES.get(tool, (None,))[0] or read_args(tool))
    await refused(w, tool, args, MISSING, None)


@pytest.mark.parametrize("bearer", ["wrong-bearer", None])
async def test_a_wrong_or_missing_bearer_is_http_401(server, bearer):
    headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
    if bearer:
        headers["Authorization"] = f"Bearer {bearer}"
    r = httpx.post(server.url + "/mcp", headers=headers, timeout=30, json={
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}})
    assert r.status_code == 401, r.text


# ---- cross-tenant -----------------------------------------------------------------------------------------


@pytest.mark.parametrize("role", ["viewer", "editor"])
async def test_another_team_gets_no_such_for_every_id(w, role):
    other = lambda: w.ident(role, tenant="smalltech", sub="u_sam_smalltech_01")      # noqa: E731
    cid, aid = STATE["change_id"], STATE["ask_id"]
    await refused(w, "get_status", {"id": cid}, "No such build.", other())
    await refused(w, "get_build", {"build_id": cid}, "No such build.", other())
    await refused(w, "get_status", {"id": aid}, "No such question.", other())
    if role == "editor":
        await refused(w, "approve_repo_change", {"change_id": cid, "plan_version": 1}, "No such change.", other())
        await refused(w, "publish_repo_change", {"change_id": cid}, "No such change.", other())
    listed = await w.call("list_builds", {"limit": 50}, identity=other())
    assert cid not in [b["id"] for b in listed.structured_content["builds"]], listed.structured_content


async def test_a_question_is_visible_to_its_asker_only(w):
    other = w.ident("viewer", sub="u_someone_else_0002")                      # same team, another person
    await refused(w, "get_status", {"id": STATE["ask_id"]}, "No such question.", other)


# ---- 4. unavailability as Zer0 sees it --------------------------------------------------------------------


async def test_the_exchange_answering_503_is_the_unavailable_sentence(w, signer):
    signer.exchange.fail_next(1, "temporarily_unavailable", 503)
    await refused(w, "ask_code", ASK, UNAVAILABLE, w.ident("viewer", sub="u_fresh_person_0003"))


async def test_a_stopped_server_is_a_connection_error(w, server):
    stop_server(server)

    def leaves(exc: BaseException):
        for sub in getattr(exc, "exceptions", None) or ():
            yield from leaves(sub)
        if not getattr(exc, "exceptions", None):
            yield exc
            if exc.__cause__ is not None:
                yield from leaves(exc.__cause__)

    with pytest.raises(BaseException) as caught:                              # noqa: PT011
        await w.call("list_builds", {}, identity=w.ident("viewer"))
    kinds = {type(e).__name__ for e in leaves(caught.value)}
    assert kinds & {"ConnectError", "ConnectionError", "ConnectionRefusedError", "McpError"}, kinds
