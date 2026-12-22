"""Round 2 R2-C — the two-tenant world and the isolation matrix (spec/roadmap.md → R2-C).

``world`` = tenant ``smalltech`` (A, the owner tenant) and tenant ``acme`` (B). Per tenant: an editor,
an admin and a viewer session, and

- ``succeeded`` — a fixture bundle (``mvp_fastapi``) at ``builds/<id>/repo.bundle``, ``demo_status=ready``,
  one ``exports`` row (``export_id``);
- ``failed`` — a gated commit (``gate_pass`` + ``commit``);
- ``queued``;
- ``intake`` — one pending intake card (``card_id``);
- ``running`` — a live bridge token (``token``) and an unused claim code (``claim``);
- notification prefs (``User.notify_default``).

B has its own saved Claude login (``db`` store, saved through ``tenants.service.save_token``), so the
pre-R2-D login gate lets B create builds.

``CROSS_TENANT_MATRIX`` maps every ``/api`` and ``/internal`` route (``"METHOD /path"``) and every MCP
tool (``"mcp:<tool>"``) to the test that covers it (``(file, test name)``); a route marked
``no_tenant_data`` carries the reason it holds no tenant data (it still has a refusal case).
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import NamedTuple

import pytest

HERE = Path(__file__).resolve().parent
FIXTURES = HERE.parents[1] / "fixtures"
GIT_ENV = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@example.com", "GIT_CONFIG_GLOBAL": os.devnull,
           "GIT_CONFIG_NOSYSTEM": "1"}
UNKNOWN_ID = "b_zzzzzzzzzz"
A_TENANT = "smalltech"
B_TENANT = "acme"
B_LOGIN = "sk-ant-oat01-ACME-OWN-LOGIN-" + "Qz9" * 10


# ---- the isolation matrix -----------------------------------------------------------------------------


class Case(NamedTuple):
    file: str                      # a test module in this directory
    test: str                      # the test function that covers the route / tool
    no_tenant_data: str | None = None   # why the route holds no tenant data (still has a refusal case)


API, SSE, EXPORT, INTERNAL = ("test_cross_tenant_api.py", "test_cross_tenant_sse.py",
                              "test_cross_tenant_export_download.py", "test_cross_tenant_internal.py")
MCP, SETTINGS, DEMOS = ("test_cross_tenant_mcp.py", "test_cross_tenant_settings_notify.py",
                        "test_demos_public.py")
GITHUB = "test_cross_tenant_github.py"   # Round 2 R3 (R3-C)
REPO = "test_cross_tenant_repo.py"       # Round 2 R3 (R3-E, R3-G)


def _bridge(method: str, tail: str, test: str = "test_bridge_endpoints_refuse_another_builds_token"):
    return f"{method} /internal/builds/{{build_id}}/{tail}", Case(INTERNAL, test)


CROSS_TENANT_MATRIX: dict[str, Case] = {
    # -- /api: builds
    "GET /api/builds": Case(API, "test_list_shows_only_the_session_tenants_builds"),
    "POST /api/builds": Case(API, "test_create_ignores_a_tenant_body_field"),
    "GET /api/builds/{build_id}": Case(API, "test_detail_of_another_tenants_build_is_the_unknown_id_404"),
    "POST /api/builds/{build_id}/questions/{card_id}/answer": Case(API, "test_answer_cross_tenant"),
    "POST /api/builds/{build_id}/cancel": Case(API, "test_cancel_cross_tenant_leaves_the_build_alone"),
    "POST /api/builds/{build_id}/intake/retry": Case(API, "test_intake_retry_cross_tenant"),
    "POST /api/builds/{build_id}/retry": Case(API, "test_retry_cross_tenant_calls_nothing_writes_nothing"),
    "POST /api/builds/{build_id}/iterate": Case(API, "test_iterate_cross_tenant_calls_nothing_writes_nothing"),
    "POST /api/builds/{build_id}/notify": Case(SETTINGS, "test_notify_toggle_cross_tenant"),
    "GET /api/builds/{build_id}/events": Case(SSE, "test_events_of_another_tenants_build_is_404_before_any_byte"),
    "POST /api/builds/{build_id}/export/github": Case(EXPORT, "test_export_cross_tenant_into_each_teams_own_org"),
    "GET /api/builds/{build_id}/exports/{export_id}": Case(EXPORT, "test_export_status_cross_tenant"),
    "GET /api/builds/{build_id}/download.zip": Case(EXPORT, "test_download_cross_tenant_reads_no_storage"),
    # -- /api: the person and the team
    "GET /api/claude/status": Case(SETTINGS, "test_claude_status_is_the_session_tenants_only"),
    "GET /api/me": Case(API, "test_me_is_the_sessions_own_user"),
    "PUT /api/me/prefs": Case(API, "test_prefs_change_only_the_sessions_own_row"),
    "GET /api/tenant/claude": Case(SETTINGS, "test_tenant_claude_status_is_the_session_tenants_own"),
    "PUT /api/tenant/claude": Case(SETTINGS, "test_tenant_claude_put_touches_only_its_own_tenant"),
    "DELETE /api/tenant/claude": Case(SETTINGS, "test_tenant_claude_delete_leaves_the_other_login"),
    "POST /api/tenant/claude/check": Case(SETTINGS, "test_tenant_claude_check_runs_on_its_own_login"),
    # -- /api: GitHub via Zer0 (R3-C)
    "GET /api/github/status": Case(GITHUB, "test_status_uses_only_the_session_tenants_delegation"),
    "GET /api/github/repos": Case(GITHUB, "test_repos_never_include_another_tenants_repos"),
    # -- /api: repo changes (R3-E)
    "POST /api/changes": Case(REPO, "test_start_change_resolves_repos_only_in_the_session_tenants_org"),
    "POST /api/builds/{build_id}/plan/approve": Case(REPO, "test_approve_cross_tenant_is_the_unknown_id_404"),
    "POST /api/builds/{build_id}/plan/revise": Case(REPO, "test_revise_cross_tenant_is_the_unknown_id_404"),
    "POST /api/builds/{build_id}/publish": Case(REPO, "test_publish_cross_tenant_is_the_unknown_id_404"),
    # -- /internal
    **dict([
        _bridge("POST", "questions"), _bridge("GET", "questions/{card_id}"),
        _bridge("POST", "questions/{card_id}/assume"), _bridge("POST", "finished"),
        _bridge("POST", "heartbeat"), _bridge("GET", "state"), _bridge("POST", "events"),
        _bridge("GET", "events"), _bridge("POST", "session"), _bridge("POST", "claude-status"),
        _bridge("POST", "transition"), _bridge("POST", "checkpoint"),
        _bridge("POST", "storage/grants"),
    ]),
    "POST /internal/builds/{build_id}/claim": Case(INTERNAL, "test_claim_code_of_another_build_is_403"),
    "POST /internal/builds/{build_id}/repo-plan": Case(REPO, "test_repo_plan_refuses_another_builds_token"),
    "POST /internal/builds/{build_id}/repo-result": Case(REPO, "test_repo_result_refuses_another_builds_token"),
    "GET /internal/blob/{key:path}": Case(
        INTERNAL, "test_local_blob_url_is_bound_to_one_key",
        "a blob is addressed by its HMAC-signed key; no session or tenant is involved"),
    "PUT /internal/blob/{key:path}": Case(
        INTERNAL, "test_local_blob_url_is_bound_to_one_key",
        "a blob is addressed by its HMAC-signed key; no session or tenant is involved"),
    "POST /internal/tick": Case(
        INTERNAL, "test_tick_and_demos_lookup_refuse_a_session_cookie",
        "the tick runs for every tenant and returns counts only; Google-signed scheduler token only"),
    "GET /internal/demos/{build_id}": Case(
        INTERNAL, "test_demos_lookup_answers_only_four_keys",
        "answers {build_id, ref, kind, bundle} only; Google-signed demos token only"),
    # -- MCP tools
    "mcp:list_builds": Case(MCP, "test_list_builds_is_the_identitys_tenant_only"),
    "mcp:get_build": Case(MCP, "test_get_build_of_another_tenant_is_no_such_build"),
    "mcp:get_status": Case(MCP, "test_get_status_of_another_tenants_build_or_change_is_no_such_build"),
    "mcp:start_build": Case(MCP, "test_start_build_runs_in_the_identitys_tenant"),
    # Round 2 R4 (R4-B)
    "mcp:start_repo_change": Case(MCP, "test_start_repo_change_runs_in_the_identitys_tenant_and_repo_scope"),
    "mcp:approve_repo_change": Case(MCP, "test_approve_repo_change_of_another_tenant_is_no_such_change"),
    "mcp:publish_repo_change": Case(MCP, "test_publish_repo_change_of_another_tenant_is_no_such_change"),
    # Round 2 R4 (R4-D): code questions
    "mcp:ask_code": Case(MCP, "test_ask_code_runs_in_the_identitys_tenant_and_a_question_is_its_askers_only"),
    "POST /internal/asks/{ask_id}/claim": Case(MCP, "test_ask_claim_code_of_another_ask_is_403"),
    "POST /internal/asks/{ask_id}/answer": Case(MCP, "test_ask_answer_refuses_another_asks_token"),
}


# Public routes outside ``/api/`` and ``/internal/`` that hold tenant data behind an unguessable link (R3-G):
# not in the matrix (the inventory walks only the two guarded prefixes), listed here with the reason and the test.
PUBLIC_BY_KEY: dict[str, tuple[str, str]] = {
    "GET /shots/{build_id}/{key}/{name}": (
        "public by key: the 32-byte repo_changes.shots_key in the link is the capability (like demos); GitHub's "
        "image proxy sends no cookie", "test_cross_tenant_repo.py::test_public_shots_are_reachable_only_with_their_own_key"),
}


@pytest.fixture
def matrix() -> dict[str, Case]:
    return CROSS_TENANT_MATRIX


# ---- the credential store (B's own login) -------------------------------------------------------------


@pytest.fixture(autouse=True)
def _db_store(monkeypatch):
    from code0.config import reset_settings
    from code0.tenants.store import reset_store

    monkeypatch.setenv("CODE0_CREDENTIALS_STORE", "db")
    reset_settings()
    reset_store()
    yield
    reset_store()


# ---- the world ----------------------------------------------------------------------------------------


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True,
                   env={**os.environ, **GIT_ENV})


def _store_bundle(tmp_path: Path, build_id: str) -> None:
    from code0.storage import bundle_key, get_storage

    repo = tmp_path / "src" / build_id
    shutil.copytree(FIXTURES / "mvp_fastapi", repo, ignore=shutil.ignore_patterns(
        ".venv", "data", "__pycache__"))
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "mvp")
    bundle = tmp_path / f"{build_id}.bundle"
    _git(repo, "bundle", "create", str(bundle), "--all")
    get_storage().put_file(bundle_key(build_id), bundle)


def _person(user, role: str) -> SimpleNamespace:
    from code0.auth.sessions import create_session
    from code0.db.engine import session_scope

    with session_scope() as s:
        cookie, row = create_session(s, user.id, role)
        return SimpleNamespace(user_id=user.id, sub=user.sub, email=user.email, name=user.name,
                               tenant=user.tenant, role=role, cookie=cookie,
                               h={"Cookie": f"code0_session={cookie}", "X-CSRF-Token": row.csrf_token})


def _make_tenant(name: str, title: str, tmp_path: Path, make_user, make_build) -> SimpleNamespace:
    from code0 import events, questions
    from code0.builds import queue, worker_ops
    from code0.db.engine import session_scope
    from code0.db.models import Build, CardSource, Export, utcnow

    people = {}
    for role in ("editor", "admin", "viewer"):
        user = make_user(email=f"{role}@{name}.example", name=f"{role.title()} of {name}", tenant=name)
        people[role] = _person(user, role)
    editor = people["editor"]

    class Maker:
        def __init__(self):
            self.n = 0

        def __call__(self, status: str, **fields):
            self.n += 1
            now = utcnow()
            defaults = dict(title=f"{title} {status}", brief=f"{title} brief", stage="queued",
                            queued_at=now)
            defaults.update(fields)
            user = SimpleNamespace(id=editor.user_id)
            return make_build(idea=f"{title} idea {status}", status=status, tenant=name, user=user,
                              **defaults)

    mk = Maker()
    now = utcnow()
    succeeded = mk("succeeded", stage="done", started_at=now, finished_at=now, demo_status="ready",
                   bundle_kind="repo", result_summary=f"{title} result")
    _store_bundle(tmp_path, succeeded.id)
    failed = mk("failed", stage="done", started_at=now, finished_at=now, failure_kind="crashed",
                failure_reason="boom", output_tail="tail")
    queued = mk("queued")
    intake = mk("intake", stage="intake", queued_at=None)
    token = f"tok-{name}-" + uuid.uuid4().hex
    running = mk("running", stage="phase", started_at=now, heartbeat_at=now,
                 bridge_token_hash=queue.hash_token(token))
    with session_scope() as s:
        events.append(s, failed.id, "gate_pass", "Tests: 5 passed", {})
        events.append(s, failed.id, "commit", "Committed: phase-1: MVP", {"sha": "abc1234"})
        card = questions.create_card(s, intake.id, CardSource.intake,
                                     [{"question": f"What is {title} for?", "options": [],
                                       "multi_select": False, "default": []}], round=1)
        card_id = str(card.id)
        claim = worker_ops.issue_claim(s.get(Build, running.id))
        export = Export(build_id=succeeded.id, root_build_id=succeeded.id, status="done",
                        repo_full_name=f"org/{name}-app", repo_url=f"https://github.com/org/{name}-app",
                        pushed_sha="a" * 40, created_by=editor.user_id, created_at=now,
                        finished_at=now)
        s.add(export)
        s.flush()
        export_id = str(export.id)
    return SimpleNamespace(name=name, title=title, editor=editor, admin=people["admin"],
                           viewer=people["viewer"], succeeded=succeeded, failed=failed, queued=queued,
                           intake=intake, running=running, token=token, claim=claim, card_id=card_id,
                           export_id=export_id, builds=[succeeded, failed, queued, intake, running])


@pytest.fixture
def world(tmp_path, make_user, make_build):
    from code0.tenants import service

    a = _make_tenant(A_TENANT, "Smalltech Payroll", tmp_path, make_user, make_build)
    b = _make_tenant(B_TENANT, "Acme Rocket", tmp_path, make_user, make_build)
    service.save_token(B_TENANT, B_LOGIN, b.admin.user_id)    # B's own saved login
    return SimpleNamespace(A=a, B=b)


@pytest.fixture
def github_world(world, fake_exchange, fake_github):
    """``world`` + a live Zer0 delegation for every person and a fake GitHub connection per tenant
    (``smalltech`` -> ``smallTechOrg``, ``acme`` -> ``acme-org``), one repository in each org (R3-C)."""
    from datetime import timedelta

    from code0.db.engine import session_scope
    from code0.db.models import utcnow
    from code0.github import access, delegations
    from code0.github.exchange import Delegation

    fake_exchange.connected.update({A_TENANT: "smallTechOrg", B_TENANT: "acme-org"})
    for tenant in (world.A, world.B):
        for person in (tenant.editor, tenant.admin, tenant.viewer):
            who = SimpleNamespace(id=person.user_id, tenant=person.tenant)
            with session_scope() as s:
                delegations.save(s, who, Delegation(
                    token=fake_exchange.make_delegation(person.tenant, person.sub),
                    expires_at=utcnow() + timedelta(hours=12)))
    fake_github.stub_repo("smallTechOrg/payroll")
    fake_github.stub_repo("acme-org/rocket")
    access.reset_caches()
    return world


@pytest.fixture
def repo_world(github_world, fake_github, make_build):
    """``github_world`` + Round 2 R3-E: a real fake repository per org (``smallTechOrg/ledger``,
    ``acme-org/greeter``) and, per tenant, ``.change`` (a repo change in ``awaiting_approval`` on its own
    org's repository) and ``.planning`` (a ``running`` plan session holding a live bridge token
    ``.planning_token``)."""
    import secrets as _secrets

    from code0.builds import queue
    from code0.db.engine import session_scope
    from code0.db.models import RepoChange, utcnow

    repo_dir = FIXTURES / "repo_pyapp"
    fake_github.seed_repo("smallTechOrg/ledger", repo_dir)
    fake_github.seed_repo("acme-org/greeter", repo_dir)
    plan = {"summary": "Change the home heading", "approach": "Change the HEADING constant and its test.",
            "files": [{"path": "greet/app.py", "change": "modify", "why": "the heading"}], "risks": [],
            "questions": [], "test_command": None, "test_reason": "", "ui_change": False, "pages": [],
            "app_command": None, "mock_html": None}

    def change(tenant, repo: str, status: str, token: str | None = None):
        now = utcnow()
        fields = dict(kind="repo_change", status=status, skip_intake=True, bundle_kind="base", queued_at=now,
                      title=f"{repo}: heading", stage="queued", user=SimpleNamespace(id=tenant.editor.user_id))
        if token:
            fields.update(started_at=now, heartbeat_at=now, bridge_token_hash=queue.hash_token(token))
        b = make_build(idea="heading", tenant=tenant.name, **fields)
        waiting = status == "awaiting_approval"
        row = dict(build_id=b.id, tenant=tenant.name, repo_full_name=repo, repo_id=11,
                   repo_url=f"https://github.com/{repo}", base_branch="main", base_sha="a" * 40,
                   branch=f"code0/{b.id}", request="Change the home heading", next_session="plan",
                   shots_key=_secrets.token_urlsafe(32), plan=dict(plan) if waiting else None,
                   plan_version=1 if waiting else 0)
        with session_scope() as s:
            s.add(RepoChange(**row))
        return b

    w = github_world
    for tenant, org, repo in ((w.A, "smallTechOrg", "smallTechOrg/ledger"), (w.B, "acme-org", "acme-org/greeter")):
        tenant.repo = repo
        tenant.change = change(tenant, repo, "awaiting_approval")
        tenant.planning_token = f"tok-plan-{tenant.name}-" + _secrets.token_hex(8)
        tenant.planning = change(tenant, repo, "running", tenant.planning_token)
    return w


# ---- helpers ------------------------------------------------------------------------------------------


@pytest.fixture
def snap():
    """``snap(build_id)`` → everything stored about one build (columns, events, cards) for byte-for-byte
    "unchanged" assertions."""
    from sqlalchemy import select

    from code0.db.engine import session_scope
    from code0.db.models import Build, Event, QuestionCard

    def _snap(build_id: str) -> dict:
        with session_scope() as s:
            b = s.get(Build, build_id)
            cols = {c.key: getattr(b, c.key) for c in Build.__mapper__.column_attrs}
            evs = [(e.seq, e.kind, e.title) for e in s.execute(
                select(Event).where(Event.build_id == build_id).order_by(Event.seq)).scalars()]
            cards = [(str(c.id), c.status, c.answers) for c in s.execute(
                select(QuestionCard).where(QuestionCard.build_id == build_id)
                .order_by(QuestionCard.id)).scalars()]
            return {"cols": cols, "events": evs, "cards": cards}

    return _snap


@pytest.fixture
def build_count():
    from sqlalchemy import func, select

    from code0.db.engine import session_scope
    from code0.db.models import Build

    def _count() -> int:
        with session_scope() as s:
            return s.execute(select(func.count()).select_from(Build)).scalar_one()

    return _count


def assert_unknown_404(resp, unknown):
    """``resp`` is the 404 the unknown-id request got, byte for byte."""
    assert resp.status_code == 404, resp.text
    assert unknown.status_code == 404
    assert resp.content == unknown.content, (resp.text, unknown.text)


# ---- MCP (the zer0 conftest's real SDK client + fake signer) -------------------------------------------


def _load_zer0_conftest():
    name = "code0_tests_zer0_conftest"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, HERE.parent / "zer0" / "conftest.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


Z = _load_zer0_conftest()
MCP_TOKEN = Z.MCP_TOKEN
signer = Z.signer
mcp_on = Z.mcp_on
mcp_app = Z.mcp_app
zer0 = Z.zer0
mcp_github_world = Z.github_world   # R4-B: signer + fake exchange + fake GitHub behind MCP identities
all_logs = Z.all_logs
text_of = Z.text_of
auth_lines = Z.auth_lines


# ---- fake GitHub (export) ------------------------------------------------------------------------------

GH_TOKEN = "ghp_SENTINEL_tenancy_token_" + "Z" * 12


def load_fake_github():
    name = "code0_tests_fake_github"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, FIXTURES / "fake_github.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


@pytest.fixture
def github_on(tmp_path, monkeypatch):
    """The fake GitHub with ``CODE0_GITHUB_TOKEN`` set: A (the owner tenant) may export, B may not."""
    from code0.config import reset_settings

    fake = load_fake_github().FakeGitHub(token=GH_TOKEN, root=tmp_path / "github").start()
    monkeypatch.setenv("CODE0_GITHUB_TOKEN", GH_TOKEN)
    monkeypatch.setenv("CODE0_GITHUB_API_URL", fake.url)
    monkeypatch.delenv("CODE0_GITHUB_ORG", raising=False)
    monkeypatch.delenv("CODE0_GITHUB_PRIVATE", raising=False)
    reset_settings()
    try:
        yield fake
    finally:
        fake.stop()
