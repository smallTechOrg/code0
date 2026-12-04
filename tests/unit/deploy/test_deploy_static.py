"""Static checks for slice 2D ``deploy/`` — nothing here touches GCP.

``deploy/deploy.sh`` runs only in its default dry-run mode, with a stub ``gcloud`` first on ``PATH``
that records every invocation (the dry run must make none). The printed plan is then checked for the
settings the runner/storage/auth code depends on. The Dockerfile and ignore files are checked as text
(Docker and hadolint are not available here).
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
DEPLOY = ROOT / "deploy"
SCRIPT = DEPLOY / "deploy.sh"
DOCKERFILE = DEPLOY / "Dockerfile"

STUB_GCLOUD = """#!/bin/sh
printf '%s\\n' "$*" >> "$GCLOUD_CALLS"
exit 97
"""


def _run_script(tmp_path: Path, *args: str, env_extra: dict | None = None
                ) -> tuple[subprocess.CompletedProcess, list[str]]:
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    stub = bindir / "gcloud"
    stub.write_text(STUB_GCLOUD)
    stub.chmod(0o755)
    calls = tmp_path / "gcloud_calls.txt"
    calls.write_text("")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CODE0_", "CLAUDE_"))}
    env.update({"PATH": f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}",
                "GCLOUD_CALLS": str(calls)})
    env.update(env_extra or {})
    res = subprocess.run(["bash", str(SCRIPT), *args], cwd=ROOT, env=env, capture_output=True,
                         text=True, timeout=60)
    return res, [line for line in calls.read_text().splitlines() if line.strip()]


@pytest.fixture(scope="module")
def plan(tmp_path_factory) -> str:
    res, calls = _run_script(tmp_path_factory.mktemp("dryrun"))
    assert res.returncode == 0, res.stderr
    assert calls == [], f"dry run executed gcloud: {calls}"
    return res.stdout


def _commands(plan: str, prefix: str) -> list[str]:
    return [line for line in plan.splitlines() if line.startswith(prefix)]


def _one(plan: str, prefix: str) -> str:
    found = _commands(plan, prefix)
    assert len(found) == 1, f"expected one '{prefix}…' line, got {found}"
    return found[0]


def _flag(cmd: str, name: str) -> str:
    m = re.search(rf"(?:^| ){re.escape(name)}(?:=| )(\S+)", cmd)
    assert m, f"{name} missing in: {cmd}"
    return m.group(1)


def _pairs(value: str) -> dict[str, str]:
    return dict(item.split("=", 1) for item in value.split(","))


# ---- deploy.sh: syntax and lint ----------------------------------------------------------------

def test_script_parses():
    res = subprocess.run(["bash", "-n", str(SCRIPT)], capture_output=True, text=True)
    assert res.returncode == 0, res.stderr


@pytest.mark.skipif(shutil.which("shellcheck") is None, reason="shellcheck not installed")
def test_script_is_shellcheck_clean():
    res = subprocess.run(["shellcheck", str(SCRIPT)], capture_output=True, text=True)
    assert res.returncode == 0, res.stdout + res.stderr


def test_script_is_strict_and_executable():
    text = SCRIPT.read_text()
    assert "set -euo pipefail" in text
    assert os.access(SCRIPT, os.X_OK)


# ---- deploy.sh: dry run is the default and executes nothing --------------------------------------

def test_gcloud_stub_records_calls(tmp_path):
    """Sanity for the harness below: the stub on PATH does record a call (so `calls == []` means
    the dry run really ran none)."""
    _run_script(tmp_path, "--only", "verify")  # creates the stub
    env = {**os.environ, "PATH": f"{tmp_path / 'bin'}{os.pathsep}{os.environ['PATH']}",
           "GCLOUD_CALLS": str(tmp_path / "gcloud_calls.txt")}
    res = subprocess.run(["bash", "-c", "gcloud run deploy x"], env=env, capture_output=True)
    assert res.returncode == 97
    assert (tmp_path / "gcloud_calls.txt").read_text().strip() == "run deploy x"


def test_dry_run_is_default_and_runs_no_gcloud(plan):
    assert "DRY RUN" in plan
    assert "gcloud run deploy code0 " in plan


def test_explicit_dry_run_flag_and_only_subset(tmp_path):
    res, calls = _run_script(tmp_path, "--dry-run", "--only", "job,service")
    assert res.returncode == 0, res.stderr
    assert calls == []
    assert "gcloud run jobs deploy code0-worker " in res.stdout
    assert "gcloud run deploy code0 " in res.stdout
    assert "gcloud builds submit" not in res.stdout
    assert "gcloud secrets create" not in res.stdout


def test_unknown_argument_and_step_are_refused(tmp_path):
    res, calls = _run_script(tmp_path, "--yes")
    assert res.returncode == 2 and "unknown argument" in res.stderr
    res, calls = _run_script(tmp_path, "--only", "everything")
    assert res.returncode == 2 and "unknown step" in res.stderr
    assert calls == []


def test_overrides_from_env(tmp_path):
    res, calls = _run_script(tmp_path, env_extra={"PROJECT": "other-proj", "REGION": "europe-west1",
                                                  "PUBLIC_URL": "https://code0.smalltech.in"})
    assert res.returncode == 0, res.stderr
    assert calls == []
    svc = _one(res.stdout, "gcloud run deploy code0 ")
    assert _flag(svc, "--project") == "other-proj"
    assert _flag(svc, "--region") == "europe-west1"
    env = _pairs(_flag(svc, "--set-env-vars"))
    assert env["CODE0_PUBLIC_URL"] == "https://code0.smalltech.in"
    assert env["CODE0_GCP_PROJECT"] == "other-proj"


# ---- deploy.sh: the plan ------------------------------------------------------------------------

def test_service_plan(plan):
    svc = _one(plan, "gcloud run deploy code0 ")
    assert _flag(svc, "--min-instances") == "0"
    assert int(_flag(svc, "--max-instances")) <= 3
    assert _flag(svc, "--timeout") == "3600"
    assert _flag(svc, "--port") == "8080"
    assert " --allow-unauthenticated" in svc
    assert _flag(svc, "--service-account").startswith("code0-run@")
    # Cloud SQL over private IP: Direct VPC egress on the instance's network
    assert _flag(svc, "--network") == "default"
    assert _flag(svc, "--subnet") == "default"
    assert _flag(svc, "--vpc-egress") == "private-ranges-only"
    env = _pairs(_flag(svc, "--set-env-vars"))
    assert env["CODE0_RUNNER"] == "cloudrun"
    assert env["CODE0_STORAGE"] == "gcs"
    assert env["CODE0_ENV"] == "production"
    assert env["CODE0_GCS_BUCKET"] == "code0-builds-ai-agent-boilerplate0"
    assert env["CODE0_GCP_PROJECT"] == "ai-agent-boilerplate0"
    assert env["CODE0_GCP_REGION"] == "us-central1"
    assert env["CODE0_JOB_NAME"] == "code0-worker"
    assert env["CODE0_PUBLIC_URL"].startswith("https://")
    assert env["CODE0_INTERNAL_URL"].startswith("https://")
    assert env["CODE0_ZER0_CLIENT_ID"] == "code0"
    assert env["CODE0_ZER0_ISSUER"].startswith("https://")
    secrets = _pairs(_flag(svc, "--set-secrets"))
    assert secrets["CLAUDE_CODE_OAUTH_TOKEN"] == "code0-claude-oauth-token:latest"
    assert secrets["CODE0_ZER0_CLIENT_SECRET"] == "code0-zer0-client-secret:latest"
    assert secrets["CODE0_SESSION_SECRET"] == "code0-session-secret:latest"
    assert secrets["CODE0_DATABASE_URL"] == "code0-database-url:latest"
    # secrets only via Secret Manager, never as plain env
    assert not {"CLAUDE_CODE_OAUTH_TOKEN", "CODE0_SESSION_SECRET", "CODE0_ZER0_CLIENT_SECRET",
                "CODE0_DATABASE_URL"} & set(env)


def test_job_plan(plan):
    job = _one(plan, "gcloud run jobs deploy code0-worker ")
    assert _flag(job, "--max-retries") == "0"
    assert _flag(job, "--tasks") == "1"
    assert _flag(job, "--task-timeout") in ("86400s", "86400", "24h")
    assert int(_flag(job, "--cpu")) >= 2
    assert _flag(job, "--memory").endswith("Gi") and int(_flag(job, "--memory")[:-2]) >= 4
    assert _flag(job, "--service-account").startswith("code0-worker@")
    assert _flag(job, "--vpc-egress") == "private-ranges-only"
    assert "--args" not in job.split()  # each execution gets `worker run <id>` from the runner
    env = _pairs(_flag(job, "--set-env-vars"))
    assert env["CODE0_RUNNER"] == "cloudrun" and env["CODE0_STORAGE"] == "gcs"
    assert env["CODE0_ENV"] == "production"
    assert env["CODE0_INTERNAL_URL"].startswith("https://")
    secrets = _pairs(_flag(job, "--set-secrets"))
    assert secrets["CLAUDE_CODE_OAUTH_TOKEN"] == "code0-claude-oauth-token:latest"
    assert secrets["CODE0_DATABASE_URL"] == "code0-database-url:latest"
    # the build session shares the worker's container: only what the worker needs
    assert set(secrets) == {"CLAUDE_CODE_OAUTH_TOKEN", "CODE0_DATABASE_URL"}


def test_migrations_and_database_plan(plan):
    mig = _one(plan, "gcloud run jobs deploy code0-migrate ")
    assert _flag(mig, "--command") == "alembic"
    assert _flag(mig, "--args") == "upgrade,head"
    assert _flag(mig, "--vpc-egress") == "private-ranges-only"
    assert "gcloud run jobs execute code0-migrate" in plan
    assert "gcloud sql databases create code0 --instance ai-agent-db" in plan
    assert _pairs(_flag(mig, "--set-secrets")) == {"CODE0_DATABASE_URL": "code0-database-url:latest"}
    # the SQL user is created through the SQL Admin API (password on stdin), never `--password=`
    assert "gcloud sql users create" not in plan and "--password" not in plan
    assert ("--data-binary @- https://sqladmin.googleapis.com/v1/projects/ai-agent-boilerplate0/"
            "instances/ai-agent-db/users") in plan
    assert "sslmode=require" in plan


def test_secrets_and_iam_plan(plan):
    for name in ("code0-claude-oauth-token", "code0-zer0-client-secret", "code0-session-secret",
                 "code0-db-password", "code0-database-url"):
        assert f"gcloud secrets create {name} " in plan
    # the Claude token is a human step — the script never adds a value for it
    assert not any("versions add code0-claude-oauth-token" in line
                   for line in plan.splitlines() if not line.startswith("#"))
    assert "HUMAN STEP (a)" in plan and "HUMAN STEP (b)" in plan
    assert "/auth/zer0/callback" in plan
    job_grants = _commands(plan, "gcloud run jobs add-iam-policy-binding code0-worker ")
    roles = {_flag(c, "--role") for c in job_grants}
    assert roles == {"roles/run.jobsExecutorWithOverrides", "roles/run.viewer"}  # viewer: executions.get
    assert all(_flag(c, "--member") .startswith("serviceAccount:code0-run@") for c in job_grants)
    assert "roles/iam.serviceAccountUser" in plan
    assert "roles/storage.objectAdmin" in plan
    assert "roles/secretmanager.secretAccessor" in plan
    assert "roles/cloudsql.client" not in plan  # private-IP password TCP needs no Cloud SQL IAM
    worker_secrets = [_flag(c, "gcloud secrets add-iam-policy-binding")
                      for c in _commands(plan, "gcloud secrets add-iam-policy-binding ")
                      if "serviceAccount:code0-worker@" in c]
    assert sorted(worker_secrets) == ["code0-claude-oauth-token", "code0-database-url"]
    assert "roles/owner" not in plan and "roles/editor" not in plan
    assert "gcloud builds submit" in plan and "deploy/cloudbuild.yaml" in plan
    assert "--uniform-bucket-level-access" in plan


def test_plan_never_enables_dev_login(plan):
    assert "CODE0_DEV_LOGIN" not in plan
    assert "CODE0_DEV_LOGIN=" not in SCRIPT.read_text()


# ---- Dockerfile + ignore files -------------------------------------------------------------------

def _dockerfile() -> str:
    return DOCKERFILE.read_text()


def test_dockerfile_pins_base_images_and_tools():
    text = _dockerfile()
    assert re.search(r"^ARG PYTHON_IMAGE=python:3\.12\.\d+-slim(-\w+)?$", text, re.M)
    assert re.search(r"^ARG NODE_IMAGE=node:22\.\d+\.\d+-\w+-slim$", text, re.M)
    assert re.search(r"^ARG UV_IMAGE=ghcr\.io/astral-sh/uv:\d+\.\d+\.\d+$", text, re.M)
    assert re.search(r"^ARG CLAUDE_CODE_VERSION=2\.1\.\d+$", text, re.M)
    assert re.search(r"^ARG HARNESS_REF=[0-9a-f]{40}$", text, re.M)
    assert '@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}' in text
    for line in re.findall(r"^FROM\s+(\S+)", text, re.M):
        assert ":latest" not in line and (line.startswith("${") or ":" in line), line
    assert "uv sync --frozen --no-dev" in text


def test_dockerfile_runs_as_non_root_with_writable_home():
    text = _dockerfile()
    users = re.findall(r"^USER\s+(\S+)", text, re.M)
    assert users and users[-1] not in ("root", "0"), users
    assert "--create-home" in text and "HOME=/home/code0" in text
    assert text.index("USER code0") < text.index("ENTRYPOINT")


def test_dockerfile_bakes_harness_and_entrypoint():
    text = _dockerfile()
    assert "claude plugin marketplace add" in text
    assert "claude plugin install zero-shot-harness@zero-shot-harness" in text
    assert "CODE0_HARNESS_DIR=" in text
    assert "CODE0_HOST=0.0.0.0" in text and "CODE0_PORT=8080" in text
    entry = re.findall(r"^ENTRYPOINT\s+(.+)$", text, re.M)
    assert entry and '"python", "-m", "code0"' in entry[-1]
    assert not re.search(r"^CMD\b", text, re.M)  # job executions pass `worker run <id>` as args
    assert "PATH=/app/.venv/bin:$PATH" in text


def test_dockerfile_has_no_secrets():
    text = _dockerfile()
    for line in re.findall(r"^(?:ARG|ENV)\b.*$", text, re.M):
        assert not re.search(r"TOKEN|SECRET|PASSWORD|API_KEY|DATABASE_URL", line, re.I), line
    assert "CODE0_DEV_LOGIN" not in text
    assert "CODE0_ENV=" not in text  # production is set by deploy.sh, never baked in
    assert not re.search(r"COPY\s+\.env|COPY\s+\.\s", text)


@pytest.mark.parametrize("name", [".dockerignore", ".gcloudignore"])
def test_ignore_files_exclude_secrets_and_local_state(name):
    lines = {ln.strip() for ln in (ROOT / name).read_text().splitlines()}
    for entry in (".env", "data/", ".venv/", ".claude/"):
        assert entry in lines, f"{name} must exclude {entry}"


# ---- deploy.sh --apply against stubs: secrets never on argv or in a trace -------------------------

SENTINEL_PW = "SENTINELpw0123456789abcdef"
SENTINEL_TOKEN = "SENTINELtok-ya29.abcdefghijklmnop"

APPLY_STUB_GCLOUD = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >> "$STUB_DIR/argv"
case "$1 $2 $3" in
  "config get-value project") echo "$STUB_PROJECT"; exit 0 ;;
  "secrets versions access") printf '%s' "$STUB_PW"; exit 0 ;;
  "auth print-access-token"*) printf '%s\n' "$STUB_TOKEN"; exit 0 ;;
  "secrets versions list")
    case " $STUB_NO_VERSION " in *" $4 "*) exit 0 ;; esac
    echo "projects/p/secrets/$4/versions/1"; exit 0 ;;
  "secrets versions add") cat > "$STUB_DIR/added_$4"; exit 0 ;;
  "sql users list") [ "${STUB_USER_EXISTS:-0}" = 1 ] && echo code0; exit 0 ;;
  "run services describe") echo "$STUB_URL"; exit 0 ;;
esac
exit 0
"""

APPLY_STUB_CURL = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >> "$STUB_DIR/argv"
body=0
for a in "$@"; do
  case "$a" in
    @-) body=1 ;;
    @/*) cat "${a#@}" >> "$STUB_DIR/curl_headers" ;;
  esac
done
if [ "$body" = 1 ]; then
  cat > "$STUB_DIR/curl_body"
  printf '{\n  "kind": "sql#operation",\n  "name": "op-123",\n  "status": "PENDING"\n}\n'
fi
exit 0
"""


def _run_apply(tmp_path: Path, *args: str, **stub_env: str):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    for name, text in (("gcloud", APPLY_STUB_GCLOUD), ("curl", APPLY_STUB_CURL)):
        (bindir / name).write_text(text)
        (bindir / name).chmod(0o755)
    stub = tmp_path / "stub"
    stub.mkdir()
    (stub / "argv").write_text("")
    cloudsdk = tmp_path / "cloudsdk"
    cloudsdk.mkdir()
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("CODE0_", "CLAUDE_", "CLOUDSDK_", "GOOGLE_"))}
    env.update({"PATH": f"{bindir}{os.pathsep}{os.environ.get('PATH', '')}",
                "CLOUDSDK_CONFIG": str(cloudsdk), "STUB_DIR": str(stub),
                "STUB_PROJECT": "ai-agent-boilerplate0", "STUB_PW": SENTINEL_PW,
                "STUB_TOKEN": SENTINEL_TOKEN,
                "STUB_URL": "https://code0-870371939888.us-central1.run.app", **stub_env})
    # Safety: APPLY mode must only ever reach the stubs, never a real gcloud/curl.
    for tool in ("gcloud", "curl"):
        found = subprocess.run(["bash", "-c", f"command -v {tool}"], env=env, capture_output=True,
                               text=True).stdout.strip()
        if found != str(bindir / tool):
            pytest.fail(f"refusing to run --apply: {tool} resolves to {found!r}, not the stub")
    res = subprocess.run(["bash", "-x", str(SCRIPT), "--apply", *args], cwd=ROOT, env=env,
                         capture_output=True, text=True, timeout=120)
    return res, stub


def test_apply_under_xtrace_never_exposes_password_or_token(tmp_path):
    res, stub = _run_apply(tmp_path, "--only", "secrets,database,iam,job,verify",
                           STUB_NO_VERSION="code0-database-url")
    assert res.returncode == 0, res.stdout + res.stderr
    argv = (stub / "argv").read_text()
    assert "sql users list" in argv and "secrets versions access" in argv  # the paths ran
    assert "auth print-access-token" in argv and "sql operations wait op-123" in argv
    for secret in (SENTINEL_PW, SENTINEL_TOKEN, "SENTINEL"):
        assert secret not in res.stdout and secret not in res.stderr
        assert secret not in argv, f"{secret} on an argv"
    # …yet the values were delivered, via stdin / a header file only:
    assert (stub / "curl_body").read_text().strip() == f'{{"name":"code0","password":"{SENTINEL_PW}"}}'
    assert (stub / "curl_headers").read_text().strip() == f"Authorization: Bearer {SENTINEL_TOKEN}"
    assert (stub / "added_code0-database-url").read_text() == (
        f"postgresql+psycopg://code0:{SENTINEL_PW}@10.110.112.7:5432/code0?sslmode=require")
    assert not (stub / "added_code0-db-password").exists()  # existing password kept


def test_apply_refuses_new_password_when_user_exists_without_one(tmp_path):
    res, stub = _run_apply(tmp_path, "--only", "secrets,database",
                           STUB_NO_VERSION="code0-db-password code0-database-url",
                           STUB_USER_EXISTS="1")
    assert res.returncode == 1
    assert "already exists" in res.stderr and "code0-db-password" in res.stderr
    assert not (stub / "added_code0-db-password").exists()
    assert not (stub / "curl_body").exists()


def test_apply_database_step_refuses_without_password_version(tmp_path):
    res, stub = _run_apply(tmp_path, "--only", "database", STUB_NO_VERSION="code0-db-password")
    assert res.returncode == 1 and "no enabled version" in res.stderr
    assert not (stub / "curl_body").exists()


def test_apply_refuses_password_unsafe_for_url_or_json(tmp_path):
    res, stub = _run_apply(tmp_path, "--only", "database", STUB_PW='bad"pw@with/odd chars')
    assert res.returncode == 1 and "must be 16+ characters" in res.stderr
    assert "bad" not in res.stderr and not (stub / "curl_body").exists()


def test_apply_refuses_multi_line_password(tmp_path):
    """Regression (audit R1): ``grep -Eqx`` passed when ANY line matched, so a two-line password
    whose first line is valid got through (and would break the JSON body / URL). Exactly one line,
    matching the pattern, is required."""
    two_lines = f"{SENTINEL_PW}\n{SENTINEL_PW}"
    res, stub = _run_apply(tmp_path, "--only", "database", STUB_PW=two_lines)
    assert res.returncode == 1 and "must be 16+ characters" in res.stderr
    assert "SENTINEL" not in res.stdout + res.stderr
    assert not (stub / "curl_body").exists()
    # a single valid line (with or without the trailing newline) still passes the check
    for i, value in enumerate((SENTINEL_PW, SENTINEL_PW + "\n")):
        (tmp_path / f"ok{i}").mkdir()
        ok, _ = _run_apply(tmp_path / f"ok{i}", "--only", "database", STUB_PW=value)
        assert ok.returncode == 0, ok.stderr
