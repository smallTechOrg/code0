"""Static checks for slice 2D ``deploy/`` — nothing here touches GCP. Phase 4 (slice 4B): the default
plan is the B3 worker-isolation plan (spec/architecture.md → "Phase 4 deploy plan"); ``B3=0`` restores
the Phase 2 job settings for a rollback. Phase 5 (slice 5D): the ``code0-demos`` service (role-less SA,
no secrets, no VPC), the ``code0-tick`` scheduler job, service concurrency 250 and the new env, the job
timeout 23 400 s (spec/architecture.md → "Phase 5 deploy plan").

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
README = DEPLOY / "README.md"

PROJECT = "ai-agent-boilerplate0"
SERVICE_URL = "https://code0-870371939888.us-central1.run.app"
DEMOS_URL = "https://code0-demos-870371939888.us-central1.run.app"
DEMOS_SA = f"code0-demos@{PROJECT}.iam.gserviceaccount.com"
SCHEDULER_SA = f"code0-scheduler@{PROJECT}.iam.gserviceaccount.com"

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
    # Phase 4: the MCP bearer and the GitHub token live on the service only
    assert secrets["CODE0_MCP_TOKEN"] == "code0-mcp-token:latest"
    assert secrets["CODE0_GITHUB_TOKEN"] == "code0-github-token:latest"
    assert env["CODE0_CREDENTIALS_STORE"] == "secretmanager"
    assert env["CODE0_SERVICE_ACCOUNT_EMAIL"].startswith("code0-run@")   # signs the worker's URLs
    # Phase 5: concurrency 250 (M5) and the four new env values
    assert _flag(svc, "--concurrency") == "250"
    assert env["CODE0_JOB_TIMEOUT_S"] == "23400"
    assert env["CODE0_DEMOS_URL"] == DEMOS_URL
    assert env["CODE0_DEMOS_SA_EMAIL"] == DEMOS_SA
    assert env["CODE0_SCHEDULER_SA_EMAIL"] == SCHEDULER_SA
    assert "86400" not in svc
    # secrets only via Secret Manager, never as plain env
    assert not {"CLAUDE_CODE_OAUTH_TOKEN", "CODE0_SESSION_SECRET", "CODE0_ZER0_CLIENT_SECRET",
                "CODE0_DATABASE_URL", "CODE0_MCP_TOKEN", "CODE0_GITHUB_TOKEN"} & set(env)


def test_job_plan(plan):
    """B3 (slice 4B gate item 5): the build job holds no secret and has no VPC."""
    job = _one(plan, "gcloud run jobs deploy code0-worker ")
    assert _flag(job, "--max-retries") == "0"
    assert _flag(job, "--tasks") == "1"
    assert _flag(job, "--task-timeout") == "23400s"      # Phase 5 (H3): 6 h active cap + 30 min
    assert int(_flag(job, "--cpu")) >= 2
    assert _flag(job, "--memory").endswith("Gi") and int(_flag(job, "--memory")[:-2]) >= 4
    assert _flag(job, "--service-account").startswith("code0-worker@")
    assert "--args" not in job.split()  # each execution gets `worker run <id>` from the runner
    words = job.split()
    for flag in ("--set-secrets", "--update-secrets", "--network", "--subnet", "--vpc-egress",
                 "--vpc-connector"):
        assert flag not in words, flag
    assert "--clear-secrets" in words and "--clear-network" in words
    env = _pairs(_flag(job, "--set-env-vars"))
    assert env == {"CODE0_ENV": "production", "CODE0_STORAGE": "service",
                   "CODE0_INTERNAL_URL": env["CODE0_INTERNAL_URL"], "CODE0_LOG_LEVEL": "INFO"}
    assert env["CODE0_INTERNAL_URL"].startswith("https://")
    # nothing secret, no DB, no bucket, no Zer0 settings in plain env either
    assert not any(k.startswith(("CODE0_GCS", "CODE0_ZER0", "CODE0_DATABASE")) for k in env)
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in job


def test_b3_0_restores_the_phase_2_job_for_a_rollback(tmp_path):
    res, calls = _run_script(tmp_path, "--only", "iam,job,service", env_extra={"B3": "0"})
    assert res.returncode == 0, res.stderr
    assert calls == []
    job = _one(res.stdout, "gcloud run jobs deploy code0-worker ")
    assert _flag(job, "--vpc-egress") == "private-ranges-only"
    assert set(_pairs(_flag(job, "--set-secrets"))) == {"CLAUDE_CODE_OAUTH_TOKEN", "CODE0_DATABASE_URL"}
    assert _pairs(_flag(job, "--set-env-vars"))["CODE0_STORAGE"] == "gcs"
    assert "remove-iam-policy-binding" not in res.stdout
    assert "serviceAccountTokenCreator" not in res.stdout
    worker = [c for c in _commands(res.stdout, "gcloud ") if "serviceAccount:code0-worker@" in c]
    assert any("roles/storage.objectAdmin" in c for c in worker)
    res, _ = _run_script(tmp_path, env_extra={"B3": "2"})
    assert res.returncode == 2


def test_migrations_and_database_plan(plan):
    mig = _one(plan, "gcloud run jobs deploy code0-migrate ")
    assert _flag(mig, "--service-account").startswith("code0-run@")   # B3: only code0-run reads the DB URL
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
                 "code0-db-password", "code0-database-url", "code0-mcp-token", "code0-github-token",
                 "code0-claude-token-smalltech"):
        assert f"gcloud secrets create {name} " in plan
    # human values: the script never adds a value for the Claude, GitHub or tenant tokens
    for name in ("code0-claude-oauth-token", "code0-github-token", "code0-claude-token-"):
        assert not any(f"versions add {name}" in line
                       for line in plan.splitlines() if not line.startswith("#")), name
    assert "versions add code0-mcp-token" in plan                       # generated (64 hex)
    assert "HUMAN STEP (a)" in plan and "HUMAN STEP (b)" in plan and "HUMAN STEP (c)" in plan
    assert "/auth/zer0/callback" in plan
    job_grants = _commands(plan, "gcloud run jobs add-iam-policy-binding code0-worker ")
    roles = {_flag(c, "--role") for c in job_grants}
    assert roles == {"roles/run.jobsExecutorWithOverrides", "roles/run.viewer"}  # viewer: executions.get
    assert all(_flag(c, "--member") .startswith("serviceAccount:code0-run@") for c in job_grants)
    assert "roles/iam.serviceAccountUser" in plan
    assert "roles/storage.objectAdmin" in plan
    assert "roles/secretmanager.secretAccessor" in plan
    assert "roles/cloudsql.client" not in plan  # private-IP password TCP needs no Cloud SQL IAM
    assert "roles/owner" not in plan and "roles/editor" not in plan
    assert "gcloud builds submit" in plan and "deploy/cloudbuild.yaml" in plan
    assert "--uniform-bucket-level-access" in plan


def test_iam_plan_strips_the_job_sa_and_lets_code0_run_sign(plan):
    """B3 (slice 4B gate item 5): the job SA ends with no role; code0-run may sign as itself only."""
    worker = "serviceAccount:code0-worker@"
    adds = [c for c in _commands(plan, "gcloud ") if "add-iam-policy-binding" in c and worker in c]
    assert adds == []                                     # nothing is ever granted to the job SA
    removals = [c for c in _commands(plan, "gcloud ") if "remove-iam-policy-binding" in c]
    assert all(worker in c for c in removals)
    bucket = [c for c in removals if c.startswith("gcloud storage buckets remove-iam-policy-binding ")]
    assert len(bucket) == 1 and _flag(bucket[0], "--role") == "roles/storage.objectAdmin"
    assert "gs://code0-builds-ai-agent-boilerplate0" in bucket[0]
    secrets = sorted(c.split()[3] for c in removals if c.startswith("gcloud secrets remove-"))
    assert secrets == ["code0-claude-oauth-token", "code0-database-url"]
    assert all(_flag(c, "--role") == "roles/secretmanager.secretAccessor"
               for c in removals if c.startswith("gcloud secrets remove-"))
    [tc] = [c for c in _commands(plan, "gcloud iam service-accounts add-iam-policy-binding ")
            if "serviceAccountTokenCreator" in c]
    assert tc.split()[4].startswith("code0-run@")         # the resource: code0-run itself …
    assert _flag(tc, "--member").startswith("serviceAccount:code0-run@")   # … granted to itself
    # tenant Claude logins: code0-run reads, adds and disables versions
    tenant = [c for c in _commands(plan, "gcloud secrets add-iam-policy-binding code0-claude-token-smalltech ")]
    assert {_flag(c, "--role") for c in tenant} == {"roles/secretmanager.secretAccessor",
                                                    "roles/secretmanager.secretVersionAdder",
                                                    "roles/secretmanager.secretVersionManager"}
    service_secrets = {c.split()[3] for c in _commands(plan, "gcloud secrets add-iam-policy-binding ")
                       if "serviceAccount:code0-run@" in c}
    assert {"code0-github-token", "code0-mcp-token", "code0-database-url"} <= service_secrets
    # the verify step lists the read-only checks the PENDING-DEPLOY gate runs
    assert "gcloud storage buckets get-iam-policy gs://code0-builds-ai-agent-boilerplate0" in plan
    assert "gcloud secrets get-iam-policy code0-database-url" in plan


def test_tenants_are_configurable_and_validated(tmp_path):
    res, calls = _run_script(tmp_path, "--only", "secrets,iam", env_extra={"TENANTS": "smalltech acme"})
    assert res.returncode == 0 and calls == []
    for t in ("smalltech", "acme"):
        assert f"gcloud secrets create code0-claude-token-{t} " in res.stdout
    res, _ = _run_script(tmp_path, env_extra={"TENANTS": "bad;name"})
    assert res.returncode == 2 and "bad tenant name" in res.stderr


def test_plan_never_enables_dev_login(plan):
    assert "CODE0_DEV_LOGIN" not in plan
    assert "CODE0_DEV_LOGIN=" not in SCRIPT.read_text()


# ---- deploy.sh: the Phase 5 plan (slice 5D) --------------------------------------------------------

def _gcloud_lines(plan: str) -> list[str]:
    """Every executable gcloud command of the plan (comments excluded)."""
    return [line for line in plan.splitlines() if line.startswith("gcloud ")]


def _steps(plan: str) -> list[str]:
    return re.findall(r"^## step: (\S+)$", plan, re.M)


def test_phase5_steps_run_demos_before_service_and_scheduler_after(plan):
    assert _steps(plan) == ["apis", "registry", "bucket", "accounts", "secrets", "database", "iam",
                            "image", "migrate", "job", "demos", "service", "scheduler", "verify"]


def test_phase5_plan_contains_exactly_the_spec_commands(plan):
    """spec/architecture.md → "Phase 5 deploy plan": every new/changed command, verbatim (the spec's
    unquoted ``--format=value(…)`` arguments are shell-quoted here so the lines can be pasted)."""
    image = re.search(r"image=(\S+)", plan).group(1)
    expected = [
        f"gcloud iam service-accounts create code0-demos --display-name 'code0 demos (Cloud Run; no roles)' --project {PROJECT}",
        f"gcloud iam service-accounts create code0-scheduler --display-name 'code0 tick (Cloud Scheduler invoker)' --project {PROJECT}",
        f"gcloud run deploy code0-demos --image {image} --project {PROJECT} --region us-central1 "
        f"--service-account {DEMOS_SA} --args demos --port 8080 "
        "--cpu 2 --memory 4Gi --min-instances 0 --max-instances 1 --concurrency 200 --timeout 3600 "
        "--execution-environment gen2 --cpu-boost --allow-unauthenticated --clear-network --clear-secrets "
        f"--set-env-vars CODE0_ENV=production,CODE0_INTERNAL_URL={SERVICE_URL},CODE0_DEMOS_URL={DEMOS_URL},"
        "CODE0_DEMO_MAX_RUNNING=3,CODE0_DEMO_IDLE_MIN=15,CODE0_DEMO_FIRST_HITS_PER_MIN=6,"
        "CODE0_DEMO_MAX_QUEUED=12,CODE0_LOG_LEVEL=INFO",
        f"gcloud run services add-iam-policy-binding code0 --project {PROJECT} --region us-central1 "
        f"--member serviceAccount:{SCHEDULER_SA} --role roles/run.invoker",
        f"gcloud scheduler jobs create http code0-tick --project {PROJECT} --location us-central1 "
        f"--schedule '* * * * *' --time-zone Etc/UTC --uri {SERVICE_URL}/internal/tick "
        f"--http-method POST --oidc-service-account-email {SCHEDULER_SA} "
        f"--oidc-token-audience {SERVICE_URL} --attempt-deadline 300s --max-retry-attempts 0",
        f"gcloud run services describe code0-demos --project {PROJECT} --region us-central1 "
        "--format='value(status.url)'",
        f"curl -fsS {DEMOS_URL}/health",
        f"curl -sS -o /dev/null -w '%{{http_code}} %{{redirect_url}}\\n' {SERVICE_URL}/apps/b_aaaaaaaaaa/",
        f"gcloud projects get-iam-policy {PROJECT} --flatten='bindings[].members' "
        f"--filter='bindings.members:serviceAccount:{DEMOS_SA}' --format='value(bindings.role)'",
        f"gcloud run services describe code0-demos --project {PROJECT} --region us-central1 --format=json",
        f"gcloud scheduler jobs describe code0-tick --project {PROJECT} --location us-central1 "
        "--format='value(state)'",
    ]
    lines = [line.split("   # ")[0] for line in plan.splitlines()]
    for cmd in expected:
        assert cmd in lines, f"missing from the plan:\n{cmd}"
    assert "gcloud scheduler jobs update http code0-tick" in plan       # the existing-job form is named
    apis = _one(plan, "gcloud services enable ")
    assert " cloudscheduler.googleapis.com " in apis


def test_phase5_demos_service_has_no_secret_no_vpc_and_only_its_env(plan):
    demos = _one(plan, "gcloud run deploy code0-demos ")
    words = demos.split()
    assert _flag(demos, "--service-account") == DEMOS_SA
    assert _flag(demos, "--args") == "demos"
    assert "--clear-network" in words and "--clear-secrets" in words and "--allow-unauthenticated" in words
    for flag in ("--set-secrets", "--update-secrets", "--network", "--subnet", "--vpc-egress",
                 "--vpc-connector", "--network-tags", "--add-cloudsql-instances", "--command"):
        assert flag not in words, flag
    env = _pairs(_flag(demos, "--set-env-vars"))
    assert env == {"CODE0_ENV": "production", "CODE0_INTERNAL_URL": SERVICE_URL, "CODE0_DEMOS_URL": DEMOS_URL,
                   "CODE0_DEMO_MAX_RUNNING": "3", "CODE0_DEMO_IDLE_MIN": "15",
                   "CODE0_DEMO_FIRST_HITS_PER_MIN": "6", "CODE0_DEMO_MAX_QUEUED": "12",
                   "CODE0_LOG_LEVEL": "INFO"}
    assert not re.search(r"SECRET|TOKEN|DATABASE|PASSWORD|GCS|BUCKET|ZER0", demos.split("--set-env-vars")[1])


def test_phase5_demos_sa_has_no_iam_binding_anywhere(plan):
    """B2: code0-demos holds no role — no binding of any kind names it (as member or resource)."""
    for line in _gcloud_lines(plan):
        if "iam-policy-binding" in line or "--role" in line:
            assert "code0-demos" not in line, line
    # the only commands naming the demos SA's email: the demos deploy, the service env, the verify read
    naming = [line for line in plan.splitlines() if not line.startswith("#") and "code0-demos@" in line]
    assert len(naming) == 3, naming
    assert any(line.startswith("gcloud projects get-iam-policy ") for line in naming)


def test_phase5_scheduler_sa_only_gets_run_invoker_on_the_code0_service(plan):
    member = f"serviceAccount:{SCHEDULER_SA}"
    grants = [line for line in _gcloud_lines(plan) if member in line and "--role" in line]
    assert grants == [f"gcloud run services add-iam-policy-binding code0 --project {PROJECT} --region "
                      f"us-central1 --member {member} --role roles/run.invoker"]
    tick = _one(plan, "gcloud scheduler jobs create http code0-tick ")
    assert _flag(tick, "--oidc-service-account-email") == SCHEDULER_SA
    assert _flag(tick, "--oidc-token-audience") == SERVICE_URL
    assert _flag(tick, "--uri") == f"{SERVICE_URL}/internal/tick"
    assert _flag(tick, "--http-method") == "POST"
    assert _flag(tick, "--attempt-deadline") == "300s"
    assert _flag(tick, "--max-retry-attempts") == "0"
    assert "--schedule '* * * * *'" in tick and _flag(tick, "--time-zone") == "Etc/UTC"


def test_phase5_no_86400_left_in_the_default_plan(plan):
    assert "86400" not in plan
    assert "86400" not in "\n".join(line for line in SCRIPT.read_text().splitlines()
                                     if not line.lstrip().startswith("#"))


def test_phase5_rollback_knob_restores_the_long_job_timeout(tmp_path):
    """A rollback to a pre-Phase-5 image (pauses inside the execution) needs the old 24 h timeout."""
    res, calls = _run_script(tmp_path, "--only", "job,service", env_extra={"JOB_TIMEOUT_S": "86400"})
    assert res.returncode == 0 and calls == []
    assert _flag(_one(res.stdout, "gcloud run jobs deploy code0-worker "), "--task-timeout") == "86400s"
    svc = _one(res.stdout, "gcloud run deploy code0 ")
    assert _pairs(_flag(svc, "--set-env-vars"))["CODE0_JOB_TIMEOUT_S"] == "86400"


def test_phase5_names_are_overridable(tmp_path):
    res, calls = _run_script(tmp_path, "--only", "accounts,demos,service,scheduler", env_extra={
        "DEMOS_SERVICE": "d0", "DEMOS_SA_NAME": "d0-sa", "SCHEDULER_SA_NAME": "s0-sa",
        "SCHEDULER_JOB": "t0", "DEMOS_URL": "https://demos.example"})
    assert res.returncode == 0 and calls == []
    demos = _one(res.stdout, "gcloud run deploy d0 ")
    assert _flag(demos, "--service-account") == f"d0-sa@{PROJECT}.iam.gserviceaccount.com"
    assert _pairs(_flag(demos, "--set-env-vars"))["CODE0_DEMOS_URL"] == "https://demos.example"
    env = _pairs(_flag(_one(res.stdout, "gcloud run deploy code0 "), "--set-env-vars"))
    assert env["CODE0_DEMOS_URL"] == "https://demos.example"
    assert env["CODE0_SCHEDULER_SA_EMAIL"] == f"s0-sa@{PROJECT}.iam.gserviceaccount.com"
    assert "gcloud scheduler jobs create http t0 " in res.stdout


def test_phase5_demos_and_scheduler_steps_alone_make_no_gcloud_call(tmp_path):
    for only in ("demos", "scheduler", "verify", "accounts", "apis"):
        res, calls = _run_script(tmp_path, "--only", only)
        assert res.returncode == 0, res.stderr
        assert calls == [], (only, calls)


def test_dockerfile_import_check_covers_the_demos_app():
    assert "code0.demos.app" in _dockerfile()


def test_readme_documents_the_phase5_resources_costs_and_rollback():
    text = README.read_text()
    for needle in ("code0-demos", "code0-scheduler", "code0-tick", "cloudscheduler.googleapis.com",
                   "--only apis,accounts,image,migrate", "--only job,demos,service",
                   "--only scheduler,verify", "23400", "--concurrency", "JOB_TIMEOUT_S=86400",
                   "gcloud scheduler jobs pause code0-tick"):
        assert needle in text, needle
    costs = text[text.index("Phase 5"):]
    assert re.search(r"code0-demos.*\$", costs) and re.search(r"code0-tick.*\$", costs)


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


def test_dockerfile_marks_claude_onboarding_done_for_the_runtime_user():
    """Token-only auth with a fresh HOME needs ``~/.claude.json`` = ``{"hasCompletedOnboarding":true}``
    (else ``claude -p`` → "Not logged in"); written as the runtime user, 0600, after the plugin
    install (which may create the file), before the entrypoint."""
    text = _dockerfile()
    runs = re.findall(r"^RUN\b(?:.*\\\n)*.*$", text, re.M)
    step = [r for r in runs if ".claude.json" in r and "hasCompletedOnboarding" in r]
    assert len(step) == 1, step
    step_at = text.index(step[0])
    assert text.index("USER code0") < step_at  # owned by code0, not root
    assert "HOME=/home/code0" in text[:step_at]
    assert text.index("claude plugin install") < step_at < text.index("ENTRYPOINT")
    assert "~/.claude.json" in step[0] or "/home/code0/.claude.json" in step[0]
    assert "['hasCompletedOnboarding'] = True" in step[0]
    assert "chmod 600 /home/code0/.claude.json" in step[0]
    assert not re.search(r"^USER\s+(root|0)\b", text[step_at:], re.M)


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
case " $* " in
  *" projects get-iam-policy "*)
    if [ "${STUB_PROJECT_POLICY_FAILS:-0}" = 1 ]; then
      echo "ERROR: (gcloud) PERMISSION_DENIED: getIamPolicy" >&2; exit 1
    fi
    [ -n "${STUB_DEMOS_ROLES:-}" ] && printf '%s\n' "$STUB_DEMOS_ROLES"
    exit 0 ;;
  *" run services describe code0-demos "*)
    [ "${STUB_DEMOS_MISSING:-0}" = 1 ] && { echo "ERROR: (gcloud) Cannot find service [code0-demos]" >&2; exit 1; }
    case " $* " in
      *" --format=json "*) printf '%s\n' "${STUB_DEMOS_JSON:-{\"metadata\": {\"annotations\": {}}, \"spec\": {}}}" ;;
      *) printf '%s\n' "${STUB_DEMOS_URL:-https://code0-demos-870371939888.us-central1.run.app}" ;;
    esac
    exit 0 ;;
  *" scheduler jobs describe "*"status.code"*)
    [ "${STUB_TICK_STATUS_FAILS:-0}" = 1 ] && { echo "ERROR: (gcloud) PERMISSION_DENIED" >&2; exit 1; }
    printf '%s\n' "${STUB_TICK_STATUS-$(printf '\t%s' "$(date -u +%Y-%m-%dT%H:%M:%S.000000Z)")}"; exit 0 ;;
  *" scheduler jobs describe "*)
    [ "${STUB_TICK_MISSING:-0}" = 1 ] && exit 1
    printf '%s\n' "${STUB_TICK_STATE:-ENABLED}"; exit 0 ;;
  *" secrets list "*)
    [ "${STUB_SECRETS_LIST_FAILS:-0}" = 1 ] && { echo "ERROR: (gcloud) PERMISSION_DENIED: secrets.list" >&2; exit 1; }
    printf '%s\n' "${STUB_SECRETS_LIST-projects/870371939888/secrets/code0-claude-oauth-token
projects/870371939888/secrets/code0-database-url
projects/870371939888/secrets/code0-mcp-token}"
    exit 0 ;;
  *" remove-iam-policy-binding "*)
    if [ "${STUB_REMOVE_FAILS:-0}" = 1 ]; then
      printf '%s\n' "${STUB_REMOVE_ERR:-ERROR: Policy binding with the specified principal, role, and condition not found!}" >&2
      exit 1
    fi ;;
  *" get-iam-policy "*)
    if [ -n "${STUB_POLICY_FAILS:-}" ]; then
      case " $* " in *" $STUB_POLICY_FAILS "*)
        echo "ERROR: (gcloud) PERMISSION_DENIED: Permission denied on resource" >&2; exit 1 ;; esac
    fi
    if [ -n "${STUB_DEMOS_MEMBER_IN:-}" ]; then
      case " $* " in *" $STUB_DEMOS_MEMBER_IN "*)
        echo '{"bindings": [{"role": "roles/iam.serviceAccountTokenCreator", "members": ["serviceAccount:code0-demos@ai-agent-boilerplate0.iam.gserviceaccount.com"]}]}'
        exit 0 ;; esac
    fi
    if [ -n "${STUB_POLICY_JSON:-}" ]; then printf '%s\n' "$STUB_POLICY_JSON"; else echo '{"bindings": []}'; fi
    exit 0 ;;
esac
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
out="" url="" prev=""
for a in "$@"; do
  [ "$prev" = "-o" ] && out="$a"
  case "$a" in http*) url="$a" ;; esac
  prev="$a"
done
case "$url" in
  *code0-demos*/apps/*)
    [ "${STUB_DEMOS_PROBE_FAILS:-0}" = 1 ] && { echo "curl: (28) Operation timed out" >&2; exit 28; }
    if [ -n "$out" ] && [ "$out" != /dev/null ]; then
      printf '%s' "${STUB_DEMOS_PROBE_BODY:-<h1>This demo isn't available</h1><p>This demo isn't available: No demo for this build.</p>}" > "$out"
    fi
    printf '%s' "${STUB_DEMOS_PROBE_CODE:-404}"; exit 0 ;;
esac
body=0
for a in "$@"; do
  case "$a" in
    @-) body=1 ;;
    @/*) cat "${a#@}" >> "$STUB_DIR/curl_headers" ;;
    -w) printf '%s' "${STUB_APPS_ANSWER:-307 https://code0-demos-870371939888.us-central1.run.app/apps/b_aaaaaaaaaa/}"; exit 0 ;;
    */health) [ "${STUB_HEALTH_FAILS:-0}" = 1 ] && case "$a" in *code0-demos*) exit 22 ;; esac ;;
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


def test_apply_iam_removals_are_idempotent_and_job_needs_no_claude_token(tmp_path):
    """A binding that is already gone is not an error; the B3 job deploys without the Claude secret."""
    res, stub = _run_apply(tmp_path, "--only", "iam,job", STUB_REMOVE_FAILS="1",
                           STUB_NO_VERSION="code0-claude-oauth-token")
    assert res.returncode == 0, res.stdout + res.stderr
    argv = (stub / "argv").read_text()
    assert argv.count("remove-iam-policy-binding") == 3
    assert "already removed" in res.stdout
    assert "run jobs deploy code0-worker" in argv and "--clear-secrets" in argv


def test_apply_iam_removal_permission_denied_aborts(tmp_path):
    """Regression (4B audit B1): a removal that failed for any reason other than "binding not found"
    used to be reported as "already removed". PERMISSION_DENIED must abort the deploy."""
    res, stub = _run_apply(tmp_path, "--only", "iam,job", STUB_REMOVE_FAILS="1",
                           STUB_REMOVE_ERR="ERROR: (gcloud.secrets.remove-iam-policy-binding) "
                                           "PERMISSION_DENIED: Permission 'secretmanager.secrets."
                                           "setIamPolicy' denied for resource")
    assert res.returncode != 0
    assert "already removed" not in res.stdout
    assert "IAM binding removal failed" in res.stderr and "PERMISSION_DENIED" in res.stderr
    argv = (stub / "argv").read_text()
    assert argv.count("remove-iam-policy-binding") == 1      # stopped at the first failure
    assert "run jobs deploy code0-worker" not in argv        # nothing after it ran


@pytest.mark.parametrize("err", [
    "ERROR: (gcloud.secrets.remove-iam-policy-binding) NOT_FOUND: Secret "
    "[projects/870371939888/secrets/code0-database-url] not found or has no versions.",
    "ERROR: (gcloud) There was a problem refreshing your current auth tokens: network unreachable",
    "ERROR: (gcloud) The project property is set to the empty string, which is invalid.",
])
def test_apply_iam_removal_other_failures_abort(tmp_path, err):
    """A missing resource (wrong project), a network or a config error is not "already removed"."""
    res, _ = _run_apply(tmp_path, "--only", "iam", STUB_REMOVE_FAILS="1", STUB_REMOVE_ERR=err)
    assert res.returncode != 0
    assert "already removed" not in res.stdout
    assert "IAM binding removal failed" in res.stderr


def test_apply_iam_removal_binding_not_found_is_tolerated(tmp_path):
    res, stub = _run_apply(tmp_path, "--only", "iam", STUB_REMOVE_FAILS="1",
                           STUB_REMOVE_ERR="ERROR: Policy binding with the specified principal, role, "
                                           "and condition not found!")
    assert res.returncode == 0, res.stdout + res.stderr
    assert res.stdout.count("already removed") == 3
    assert (stub / "argv").read_text().count("remove-iam-policy-binding") == 3


def test_apply_verify_ok_when_policies_are_clean(tmp_path):
    res, stub = _run_apply(tmp_path, "--only", "verify")
    assert res.returncode == 0, res.stdout + res.stderr
    assert res.stdout.count("ok: no code0-worker member") == 3
    # Phase 5: + the project policy read for code0-demos (B3's three + 1); 5E: + the code0-run and
    # code0-worker SA policies, the bucket and the three listed code0-* secrets for code0-demos (+ 6)
    assert (stub / "argv").read_text().count("get-iam-policy") == 10
    for ok in ("ok: code0-demos holds no project role", "ok: code0-demos has no secret and no VPC",
               "ok: code0-tick is ENABLED", "code0-demos URL ok", "/apps/b_aaaaaaaaaa/ → 307"):
        assert ok in res.stdout, ok
    assert res.stdout.count("ok: no code0-demos member in: gcloud ") == 6
    assert "→ 404 \"no demo\"" in res.stdout and "WARN tick" not in res.stdout


def test_apply_verify_unreadable_policy_is_a_failure_not_ok(tmp_path):
    """Regression (4B audit B1): ``gcloud … get-iam-policy 2>/dev/null | grep -q`` printed "ok" when
    gcloud itself failed. An unreadable policy is now reported as a failure and exits non-zero."""
    res, _ = _run_apply(tmp_path, "--only", "verify", STUB_POLICY_FAILS="code0-database-url")
    assert res.returncode != 0
    assert "ok: no code0-worker member in: gcloud secrets get-iam-policy code0-database-url" \
        not in res.stdout
    assert "could not read the IAM policy" in res.stderr
    assert "FAILED: unverified" in res.stdout
    # the other two (readable, clean) policies are still checked and reported
    assert res.stdout.count("ok: no code0-worker member") == 2


def test_apply_verify_leftover_member_fails(tmp_path):
    res, _ = _run_apply(tmp_path, "--only", "verify", STUB_POLICY_JSON=(
        '{"bindings": [{"role": "roles/storage.objectAdmin", "members": '
        '["serviceAccount:code0-worker@ai-agent-boilerplate0.iam.gserviceaccount.com"]}]}'))
    assert res.returncode != 0
    assert "still appears" in res.stdout and "ok: no code0-worker" not in res.stdout


def test_generated_db_password_meets_cloud_sql_policy():
    """ai-agent-db enforces Cloud SQL's password policy (lower, upper, digit, non-alphanumeric).

    A hex-only password was refused with INVALID_PASSWORD on the first real deploy, so the generator
    must satisfy the policy AND stay within the [A-Za-z0-9._~-] set the URL/JSON composition relies on.
    """
    src = SCRIPT.read_text()
    funcs = "\n".join(
        line for line in src.splitlines()
        if line.startswith("random_hex()") or line.startswith("random_db_password()")
    )
    assert "random_db_password()" in funcs
    out = subprocess.run(
        ["bash", "-c", funcs + "\nfor i in 1 2 3 4 5; do random_db_password 24; echo; done"],
        capture_output=True, text=True, check=True,
    ).stdout.split()
    assert len(out) == 5 and len(set(out)) == 5
    for pw in out:
        assert re.fullmatch(r"[A-Za-z0-9._~-]{16,}", pw)
        assert re.search("[a-z]", pw) and re.search("[A-Z]", pw)
        assert re.search("[0-9]", pw) and re.search("[^A-Za-z0-9]", pw)
    assert 'random_db_password 24 | add_secret_value "$SECRET_DB_PASSWORD"' in src


def test_service_step_retires_old_revisions_but_never_the_serving_one():
    """A no-traffic revision kept running its intake loop with an exhausted token (seen live)."""
    src = SCRIPT.read_text()
    assert "status.latestReadyRevisionName" in src
    assert 'gcloud run revisions delete "$rev"' in src
    assert '[ "$rev" != "$serving" ] || continue' in src
    plan = subprocess.run(["bash", str(SCRIPT)], capture_output=True, text=True, cwd=ROOT).stdout
    assert "delete every revision of code0 except the serving one" in plan
    assert "revisions delete" not in plan   # dry-run never lists or deletes anything


# ---- deploy.sh --apply against recording stubs: Phase 5 (slice 5D) ------------------------------------

def test_apply_verify_fails_when_the_demos_sa_holds_a_project_role(tmp_path):
    res, _ = _run_apply(tmp_path, "--only", "verify", STUB_DEMOS_ROLES="roles/storage.objectViewer")
    assert res.returncode == 1
    assert "must hold no role" in res.stderr and "roles/storage.objectViewer" in res.stderr
    assert "ok: code0-demos holds no project role" not in res.stdout


def test_apply_verify_fails_when_the_project_policy_cannot_be_read(tmp_path):
    res, _ = _run_apply(tmp_path, "--only", "verify", STUB_PROJECT_POLICY_FAILS="1")
    assert res.returncode == 1
    assert "could not read the project IAM policy" in res.stderr
    assert "ok: code0-demos holds no project role" not in res.stdout


@pytest.mark.parametrize("answer", ["200 ", "302 https://code0-demos-870371939888.us-central1.run.app/apps/b_aaaaaaaaaa/",
                                    "307 https://evil.example/apps/b_aaaaaaaaaa/", "000 "])
def test_apply_verify_fails_when_apps_is_not_a_307_to_the_demos_origin(tmp_path, answer):
    res, _ = _run_apply(tmp_path, "--only", "verify", STUB_APPS_ANSWER=answer)
    assert res.returncode == 1, res.stdout
    assert "FAILED:" in res.stdout and "not 307" in res.stdout


@pytest.mark.parametrize("described", [
    '{"spec": {"template": {"spec": {"containers": [{"env": [{"name": "X", "valueFrom": {"secretKeyRef": {"name": "s"}}}]}]}}}}',
    '{"spec": {"template": {"metadata": {"annotations": {"run.googleapis.com/network-interfaces": "[]"}}}}}',
    '{"spec": {"template": {"metadata": {"annotations": {"run.googleapis.com/vpc-access-egress": "all-traffic"}}}}}',
])
def test_apply_verify_fails_when_the_demos_service_has_a_secret_or_vpc(tmp_path, described):
    res, _ = _run_apply(tmp_path, "--only", "verify", STUB_DEMOS_JSON=described)
    assert res.returncode == 1
    assert "has a secret or a VPC setting" in res.stdout


def test_apply_verify_fails_when_the_tick_is_not_enabled_or_demos_health_fails(tmp_path):
    res, _ = _run_apply(tmp_path, "--only", "verify", STUB_TICK_STATE="PAUSED")
    assert res.returncode == 1 and "expected ENABLED" in res.stdout
    (tmp_path / "h").mkdir()
    res, _ = _run_apply(tmp_path / "h", "--only", "verify", STUB_HEALTH_FAILS="1")
    assert res.returncode == 1 and "/health did not answer" in res.stdout


def test_apply_service_refuses_without_the_demos_service(tmp_path):
    """The code0 service refuses to start without CODE0_DEMOS_URL: never switch it over before the
    demos service exists at that URL."""
    res, stub = _run_apply(tmp_path, "--only", "service", STUB_DEMOS_MISSING="1")
    assert res.returncode == 1
    assert "--only demos" in res.stderr
    assert "run deploy code0 " not in (stub / "argv").read_text()
    (tmp_path / "m").mkdir()
    res, stub = _run_apply(tmp_path / "m", "--only", "demos,service",
                           STUB_DEMOS_URL="https://code0-demos-abc-uc.a.run.app")
    assert res.returncode == 1 and "is not among code0-demos's URLs" in res.stderr
    argv = (stub / "argv").read_text()
    assert "run deploy code0-demos " in argv and "run deploy code0 " not in argv


def test_apply_on_an_existing_deployment_updates_in_order(tmp_path):
    """Everything exists already (the stubs answer every describe): demos is deployed (gcloud run deploy
    is create-or-update), its URL read back, then the service; the tick job is UPDATED, not created; no
    binding ever names code0-demos."""
    res, stub = _run_apply(tmp_path, "--only", "accounts,job,demos,service,scheduler,verify")
    assert res.returncode == 0, res.stdout + res.stderr
    argv = (stub / "argv").read_text().splitlines()
    gcl = [a for a in argv if not a.startswith(("-", "http"))]
    demos_at = next(i for i, a in enumerate(gcl) if a.startswith("run deploy code0-demos "))
    check_at = next(i for i, a in enumerate(gcl) if i > demos_at and a.startswith("run services describe code0-demos "))
    service_at = next(i for i, a in enumerate(gcl) if a.startswith("run deploy code0 "))
    assert demos_at < check_at < service_at
    assert not any(a.startswith("iam service-accounts create") for a in gcl)    # existing SAs kept
    assert any(a.startswith("scheduler jobs update http code0-tick ") for a in gcl)
    assert not any(a.startswith("scheduler jobs create") for a in gcl)
    assert not any("iam-policy-binding" in a and "code0-demos" in a for a in gcl)
    assert "--clear-network" in gcl[demos_at] and "--clear-secrets" in gcl[demos_at]
    assert "--task-timeout 23400s" in "\n".join(gcl)


def test_apply_on_a_fresh_project_creates_the_sas_and_the_tick(tmp_path):
    res, stub = _run_apply(tmp_path, "--only", "scheduler", STUB_TICK_MISSING="1")
    assert res.returncode == 0, res.stdout + res.stderr
    argv = (stub / "argv").read_text()
    assert "scheduler jobs create http code0-tick " in argv
    assert "--oidc-service-account-email code0-scheduler@" in argv
    assert "scheduler jobs update" not in argv


# ---- slice 5E: the 5D-audit verify probes and the H3 wording ------------------------------------------

def test_phase5e_plan_contains_the_verify_commands_and_never_runs_the_tick(plan):
    """spec/architecture.md → "Phase 5 deploy plan" → the 5E additions, verbatim."""
    expected = [
        f"curl -sS -o /tmp/code0_demos_probe.html -w '%{{http_code}}\\n' {DEMOS_URL}/apps/b_aaaaaaaaaa/",
        f"gcloud scheduler jobs describe code0-tick --project {PROJECT} --location us-central1 "
        "--format='value(status.code,lastAttemptTime)'",
        f"gcloud iam service-accounts get-iam-policy code0-run@{PROJECT}.iam.gserviceaccount.com "
        f"--project {PROJECT} --format=json",
        f"gcloud iam service-accounts get-iam-policy code0-worker@{PROJECT}.iam.gserviceaccount.com "
        f"--project {PROJECT} --format=json",
        f"gcloud storage buckets get-iam-policy gs://code0-builds-{PROJECT} --project {PROJECT} --format=json",
        f"gcloud secrets list --project {PROJECT} --filter='name~/secrets/code0-' --format='value(name)'",
        f"gcloud secrets get-iam-policy <name> --project {PROJECT} --format=json",
    ]
    lines = [line.split("   # ")[0] for line in plan.splitlines()]
    for cmd in expected:
        assert cmd in lines, f"missing from the plan:\n{cmd}"
    verify = plan[plan.index("## step: verify"):]
    assert verify.index("--format='value(state)'") < verify.index("value(status.code,lastAttemptTime)")
    assert "gcloud scheduler jobs run" not in plan
    code = "\n".join(line for line in SCRIPT.read_text().splitlines() if not line.lstrip().startswith("#"))
    assert "scheduler jobs run" not in code


def test_h3_wording_says_from_5f_on():
    """A pause "checkpoints and exits" only from 5F on — both files say so wherever they say it."""
    for path in (SCRIPT, README):
        text = " ".join(path.read_text().split())
        text = text.replace(" # ", " ")                     # deploy.sh comments wrap across lines
        hits = [m.start() for m in re.finditer("checkpoints and exits", text)]
        assert hits, path
        for at in hits:
            assert "from 5F on" in text[max(0, at - 80):at], (path, text[max(0, at - 80):at + 30])
    assert "apply the `job` and `service` steps only from an image that contains 5F" in README.read_text()


def test_apply_verify_5e_ok_with_a_404_probe_and_clean_policies(tmp_path):
    res, stub = _run_apply(tmp_path, "--only", "verify")
    assert res.returncode == 0, res.stdout + res.stderr
    argv = (stub / "argv").read_text()
    assert f"{DEMOS_URL}/apps/b_aaaaaaaaaa/" in argv
    for pol in (f"iam service-accounts get-iam-policy code0-run@{PROJECT}.iam.gserviceaccount.com",
                f"iam service-accounts get-iam-policy code0-worker@{PROJECT}.iam.gserviceaccount.com",
                f"storage buckets get-iam-policy gs://code0-builds-{PROJECT}",
                "secrets get-iam-policy code0-claude-oauth-token", "secrets get-iam-policy code0-database-url",
                "secrets get-iam-policy code0-mcp-token"):
        assert f"ok: no code0-demos member in: gcloud {pol}" in res.stdout, pol
    assert "secrets list --project ai-agent-boilerplate0 --filter=name~/secrets/code0- --format=value(name)" in argv
    assert "scheduler jobs run" not in argv
    assert "ok: code0-tick last attempted" in res.stdout


@pytest.mark.parametrize("code,body,why", [
    ("503", "<h1>Demos are unavailable right now</h1>", "Demos are unavailable"),
    ("200", "<h1>Fixture FastAPI MVP says hello</h1>", "not the 404"),
    ("404", "<h1>Not found</h1><p>There is nothing here.</p>", "not the 404"),   # not the "no demo" page
    ("000", "", "not the 404"),
])
def test_apply_verify_5e_fails_unless_the_demos_probe_is_the_no_demo_404(tmp_path, code, body, why):
    res, _ = _run_apply(tmp_path, "--only", "verify", STUB_DEMOS_PROBE_CODE=code, STUB_DEMOS_PROBE_BODY=body)
    assert res.returncode == 1, res.stdout
    assert "FAILED:" in res.stdout and why in res.stdout
    assert "(code0 accepted the demos token)" not in res.stdout


def test_apply_verify_5e_fails_when_the_demos_probe_gets_no_answer(tmp_path):
    res, _ = _run_apply(tmp_path, "--only", "verify", STUB_DEMOS_PROBE_FAILS="1")
    assert res.returncode == 1 and "curl exit 28" in res.stdout


@pytest.mark.parametrize("where", [
    f"code0-run@{PROJECT}.iam.gserviceaccount.com", f"code0-worker@{PROJECT}.iam.gserviceaccount.com",
    f"gs://code0-builds-{PROJECT}", "code0-mcp-token", "code0-claude-oauth-token",
])
def test_apply_verify_5e_fails_when_code0_demos_is_a_member_anywhere(tmp_path, where):
    res, _ = _run_apply(tmp_path, "--only", "verify", STUB_DEMOS_MEMBER_IN=where)
    assert res.returncode == 1, res.stdout
    assert "must be a member of no binding" in res.stderr and where in res.stderr
    assert "FAILED: code0-demos is a member in: gcloud" in res.stdout
    assert res.stdout.count("ok: no code0-demos member in: gcloud ") == 5     # the other five are clean


@pytest.mark.parametrize("where", [
    f"code0-run@{PROJECT}.iam.gserviceaccount.com", f"code0-worker@{PROJECT}.iam.gserviceaccount.com",
    f"gs://code0-builds-{PROJECT}", "code0-mcp-token",
])
def test_apply_verify_5e_fails_when_a_policy_cannot_be_read(tmp_path, where):
    res, _ = _run_apply(tmp_path, "--only", "verify", STUB_POLICY_FAILS=where)
    assert res.returncode == 1, res.stdout
    assert "could not read the IAM policy" in res.stderr and where in res.stderr
    assert "FAILED: unverified" in res.stdout


@pytest.mark.parametrize("stub_env,message", [
    ({"STUB_SECRETS_LIST_FAILS": "1"}, "the secret list did not answer"),
    ({"STUB_SECRETS_LIST": ""}, "named no code0-* secret"),
])
def test_apply_verify_5e_fails_when_the_secret_list_cannot_be_read(tmp_path, stub_env, message):
    res, stub = _run_apply(tmp_path, "--only", "verify", **stub_env)
    assert res.returncode == 1, res.stdout
    assert message in res.stdout
    assert "secrets get-iam-policy code0-mcp-token" not in (stub / "argv").read_text()


def _ago(seconds: int) -> str:
    from datetime import UTC, datetime, timedelta

    return (datetime.now(UTC) - timedelta(seconds=seconds)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


@pytest.mark.parametrize("status,warning", [
    (lambda: f"13\t{_ago(30)}", "last attempt failed (status.code 13)"),
    (lambda: f"\t{_ago(900)}", "is older than 5 min"),
    (lambda: f"5\t{_ago(900)}", "is older than 5 min"),
    (lambda: "", "has no attempt yet"),
    (lambda: "\tyesterday", "has no attempt yet"),
])
def test_apply_verify_5e_tick_health_only_warns(tmp_path, status, warning):
    res, _ = _run_apply(tmp_path, "--only", "verify", STUB_TICK_STATUS=status())
    assert res.returncode == 0, res.stdout + res.stderr
    assert "WARN tick: " in res.stdout and warning in res.stdout
    assert "ok: code0-tick last attempted" not in res.stdout


def test_apply_verify_5e_unreadable_tick_status_only_warns(tmp_path):
    res, _ = _run_apply(tmp_path, "--only", "verify", STUB_TICK_STATUS_FAILS="1")
    assert res.returncode == 0, res.stdout + res.stderr
    assert "WARN tick: could not read code0-tick's last attempt" in res.stdout


def test_apply_verify_5e_a_recent_successful_attempt_is_ok(tmp_path):
    res, _ = _run_apply(tmp_path, "--only", "verify", STUB_TICK_STATUS=f"0\t{_ago(40)}")
    assert res.returncode == 0 and "ok: code0-tick last attempted" in res.stdout
    assert "WARN tick" not in res.stdout
