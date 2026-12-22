"""Helpers for the R3-G tests: a repo change in ``publishing`` whose ``repo.bundle`` is a real branch
``code0/<id>`` on top of a fake GitHub repository's ``main`` — as the change session would have left it —
with the result the worker would have posted. Load with ``load_fixture_module("publish_support",
"publish_support.py")``."""

from __future__ import annotations

import os
import secrets
import subprocess
from pathlib import Path
from types import SimpleNamespace

GIT_ENV = {**{k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
           "GIT_AUTHOR_NAME": "code0", "GIT_AUTHOR_EMAIL": "code0@example.com",
           "GIT_COMMITTER_NAME": "code0", "GIT_COMMITTER_EMAIL": "code0@example.com",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
PNG = b"\x89PNG\r\n\x1a\n" + b"\0" * 32

PLAN = {
    "summary": "Change the home heading to Hello there",
    "approach": "Change the HEADING constant in greet/app.py and update the home page test.",
    "files": [{"path": "greet/app.py", "change": "modify", "why": "the heading lives here"},
              {"path": "tests/test_app.py", "change": "modify", "why": "the test pins the heading"}],
    "risks": ["Anything that matches the old heading text breaks."], "questions": [],
    "test_command": "python3 -m unittest discover -s tests -q", "test_reason": "unittest in tests/",
    "ui_change": True, "pages": [{"path": "/", "label": "Home"}], "app_command": "python3 -m greet.app",
    "mock_html": "<p>mock</p>"}


def git(cwd, *args, check=True) -> str:
    out = subprocess.run(["git", *args], cwd=cwd, env=GIT_ENV, check=check, capture_output=True, text=True)
    return out.stdout.strip()


def default_craft(work: Path, build_id: str) -> None:
    """Two commits on ``code0/<id>``: the heading and its test."""
    app = work / "greet" / "app.py"
    app.write_text(app.read_text().replace("Hello, world", "Hello there"))
    git(work, "commit", "-aqm", "Change the home heading")
    test = work / "tests" / "test_app.py"
    test.write_text(test.read_text() + "\n# heading is now Hello there\n")
    git(work, "commit", "-aqm", "Update the heading test")


def craft_workflow(work: Path, build_id: str) -> None:
    default_craft(work, build_id)
    (work / ".github" / "workflows").mkdir(parents=True)
    (work / ".github" / "workflows" / "ci.yml").write_text("name: ci\non: push\njobs: {}\n")
    git(work, "add", "-A")
    git(work, "commit", "-qm", "edit the CI workflow")


def craft_code0_path(work: Path, build_id: str) -> None:
    default_craft(work, build_id)
    (work / ".code0").mkdir()
    (work / ".code0" / "plan.md").write_text("secret plan\n")
    git(work, "add", "-f", ".code0/plan.md")
    git(work, "commit", "-qm", "commit .code0")


def craft_symlink(work: Path, build_id: str) -> None:
    """``.github/hooks`` as a symbolic link (outside ``workflows/``, so only the symlink rule catches it)."""
    default_craft(work, build_id)
    (work / ".github").mkdir()
    os.symlink("../greet", work / ".github" / "hooks")
    git(work, "add", "-A")
    git(work, "commit", "-qm", "add a symlink under .github")


def craft_big_file(work: Path, build_id: str) -> None:
    default_craft(work, build_id)
    with open(work / "big.bin", "wb") as f:
        f.truncate(51 * 1024 * 1024)
        f.seek(0)
        f.write(secrets.token_bytes(1024))
    git(work, "add", "big.bin")
    git(work, "commit", "-qm", "add a 51 MB file")


def craft_unrelated(work: Path, build_id: str) -> None:
    """A branch that does not descend from ``base_sha`` (an orphan history)."""
    git(work, "checkout", "-q", "--orphan", "tmp-orphan")
    git(work, "rm", "-rqf", ".")
    (work / "x.txt").write_text("unrelated\n")
    git(work, "add", "x.txt")
    git(work, "commit", "-qm", "unrelated root")
    git(work, "branch", "-M", f"code0/{build_id}")


def make_publishing(make_build, fake_github, tmp_path: Path, *, tenant: str, user_id, repo: str,
                    tests_status: str = "passed", craft=default_craft, plan: dict | None = None,
                    shots: bool = True, notify: bool = False, extra_result: dict | None = None,
                    record_head: str | None = None, status: str = "publishing", rc_fields: dict | None = None):
    """A ``publishing`` repo change of ``tenant`` on ``repo`` (a repository of ``fake_github``): the build, its
    ``repo_changes`` row (acting user = approver = ``user_id``), ``repo.bundle`` in storage and — with
    ``shots`` — one before/after pair for page ``/``. → ``(build, head_sha, base_sha)``."""
    from code0.db.engine import session_scope
    from code0.db.models import RepoChange, utcnow
    from code0.storage import bundle_key, get_storage

    now = utcnow()
    base_sha = fake_github.ref(repo, "refs/heads/main")
    plan = dict(PLAN if plan is None else plan)
    b = make_build(idea="heading", tenant=tenant, kind="repo_change", status=status, skip_intake=True,
                   bundle_kind="base", queued_at=now, stage="publishing", title=f"{repo}: heading", notify=notify,
                   user=SimpleNamespace(id=user_id))
    work = tmp_path / f"work-{b.id}"
    git(tmp_path, "clone", "-q", str(fake_github.bare_path(repo)), str(work))
    git(work, "checkout", "-q", "-b", f"code0/{b.id}")
    craft(work, b.id)
    head = git(work, "rev-parse", "HEAD")
    bundle = tmp_path / f"{b.id}.bundle"
    git(work, "bundle", "create", str(bundle), "--all")
    get_storage().put_file(bundle_key(b.id), bundle)
    result = {"head_sha": record_head or head, "summary": "Changed the home page heading to Hello there.",
              "risks": ["anything that matches the old heading text breaks."],
              "tests": {"command": "python3 -m unittest discover -s tests -q", "status": tests_status,
                        "exit_code": 0 if tests_status == "passed" else 1, "passed": 2 if tests_status == "passed" else 1,
                        "failed": 0 if tests_status == "passed" else 1, "errors": 0, "duration_s": 0.4,
                        "tail": "Ran 2 tests in 0.004s\n\nOK\n" if tests_status == "passed"
                        else "FAIL: test_heading\nAssertionError\n\nFAILED (failures=1)\n", "note": None},
              "shots": [], "shots_note": None}
    if shots:
        for n in ("before-1.png", "after-1.png"):
            get_storage().put_bytes(f"builds/{b.id}/shots/{n}", PNG)
        result["shots"] = [{"label": "Home", "path": "/", "before_key": f"builds/{b.id}/shots/before-1.png",
                            "after_key": f"builds/{b.id}/shots/after-1.png"}]
    result.update(extra_result or {})
    row = dict(build_id=b.id, tenant=tenant, repo_full_name=repo, repo_id=fake_github.repos[repo]["id"],
               repo_url=f"https://github.com/{repo}", base_branch="main", base_sha=base_sha, branch=f"code0/{b.id}",
               request="Change the home heading to Hello there", next_session="change", plan=plan, plan_version=1,
               approved_by=user_id, approved_at=now, approved_plan_version=1, acting_user_id=user_id,
               shots_key=secrets.token_urlsafe(32), result=result, next_publish_at=now,
               detected_test={"command": "python3 -m unittest discover -s tests -q", "rule": "unittest in tests/"})
    row.update(rc_fields or {})
    with session_scope() as s:
        s.add(RepoChange(**row))
    return b, head, base_sha
