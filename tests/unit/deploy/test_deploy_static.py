"""Static checks for ``deploy/`` — nothing here touches GCP. Round 2 R1-D: ``deploy.sh`` is an image
build + rollout only (spec/architecture.md → "R1 deploy plan"): steps ``image migrate job demos service
verify``, every rollout an ``update`` (never a create), no secret value handled, the custom domain
``https://code0.smalltech.in`` as ``CODE0_PUBLIC_URL``. The creation steps (apis, registry, bucket,
accounts, secrets, database, iam, scheduler) moved to smallTechOrg/infra ``product_code0.tf``.

``deploy/deploy.sh`` runs in its default dry-run mode with a stub ``gcloud`` first on ``PATH`` that records
every invocation (the dry run must make none), and under ``--apply`` only against recording stubs. The
Dockerfile and ignore files are checked as text (Docker and hadolint are not available here).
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
    assert "gcloud run services update code0 " in plan


def test_explicit_dry_run_flag_and_only_subset(tmp_path):
    res, calls = _run_script(tmp_path, "--dry-run", "--only", "job,service")
    assert res.returncode == 0, res.stderr
    assert calls == []
    assert "gcloud run jobs update code0-worker " in res.stdout
    assert "gcloud run services update code0 " in res.stdout
    assert "gcloud builds submit" not in res.stdout


def test_unknown_argument_and_step_are_refused(tmp_path):
    res, calls = _run_script(tmp_path, "--yes")
    assert res.returncode == 2 and "unknown argument" in res.stderr
    res, calls = _run_script(tmp_path, "--only", "everything")
    assert res.returncode == 2 and "unknown step" in res.stderr
    assert calls == []


@pytest.mark.parametrize("removed", ["apis", "registry", "bucket", "accounts", "secrets", "database", "iam",
                                     "scheduler"])
def test_removed_steps_exit_2_with_the_infra_pointer(tmp_path, removed):
    res, calls = _run_script(tmp_path, "--only", removed)
    assert res.returncode == 2 and calls == []
    assert (f"step {removed} is owned by smallTechOrg/infra (product_code0.tf); "
            "deploy.sh only rolls out images") in res.stderr
    res, calls = _run_script(tmp_path, "--apply", "--only", f"image,{removed}")
    assert res.returncode == 2 and calls == []          # refused before any gcloud call, even with --apply


def test_overrides_from_env(tmp_path):
    res, calls = _run_script(tmp_path, env_extra={"PROJECT": "other-proj", "REGION": "europe-west1",
                                                  "PUBLIC_URL": "https://code0.example.org"})
    assert res.returncode == 0, res.stderr
    assert calls == []
    svc = _one(res.stdout, "gcloud run services update code0 ")
    assert _flag(svc, "--project") == "other-proj"
    assert _flag(svc, "--region") == "europe-west1"
    env = _pairs(_flag(svc, "--set-env-vars"))
    assert env["CODE0_PUBLIC_URL"] == "https://code0.example.org"
    assert env["CODE0_GCP_PROJECT"] == "other-proj"
    assert "domain-mappings describe --domain code0.example.org " in res.stdout


# ---- deploy.sh: the plan ------------------------------------------------------------------------

def _gcloud_lines(plan: str) -> list[str]:
    """Every executable gcloud command of the plan (comments excluded)."""
    return [line for line in plan.splitlines() if line.startswith("gcloud ")]


def _steps(plan: str) -> list[str]:
    return re.findall(r"^## step: (\S+)$", plan, re.M)


def test_steps_are_image_migrate_job_demos_service_verify(plan):
    assert _steps(plan) == ["image", "migrate", "job", "demos", "service", "verify"]


FORBIDDEN = ["services enable", "artifacts repositories create", "buckets create", "service-accounts create",
             "secrets create", "versions add", "versions access", "add-iam-policy-binding",
             "remove-iam-policy-binding", "sql databases", "sql users", "scheduler jobs create",
             "scheduler jobs update", "domain-mappings create", "gcloud run deploy", "gcloud run jobs deploy",
             "--allow-unauthenticated"]


def test_plan_creates_nothing(plan):
    for needle in FORBIDDEN:
        assert needle not in plan, needle
    code = "\n".join(line for line in SCRIPT.read_text().splitlines() if not line.lstrip().startswith("#"))
    for needle in ("gcloud run deploy", "gcloud run jobs deploy", "--allow-unauthenticated", "secrets create",
                   "services enable", "scheduler jobs create", "scheduler jobs update", "domain-mappings create"):
        assert needle not in code, needle
    # the removed creation steps are replaced by the pointer comment
    assert "owned by smallTechOrg/infra product_code0.tf" in SCRIPT.read_text()


def test_script_handles_no_secret_value():
    text = SCRIPT.read_text()
    assert "versions access" not in text and "versions add" not in text
    for gone in ("add_secret_value", "random_hex", "random_db_password", "secret_value()", "db_url_value",
                 "create_sql_user", "sqladmin", "$B3", "B3=", "TENANTS", "sql_user_exists", "run_removal"):
        assert gone not in text, gone
    assert "secret_has_version()" in text            # the one read-only secret check that stays


def test_service_plan(plan):
    svc = _one(plan, "gcloud run services update code0 ")
    assert _flag(svc, "--min-instances") == "0"
    assert _flag(svc, "--max-instances") == "1"
    assert _flag(svc, "--timeout") == "3600"
    assert _flag(svc, "--port") == "8080"
    assert _flag(svc, "--cpu") == "1" and _flag(svc, "--memory") == "2Gi"
    assert _flag(svc, "--execution-environment") == "gen2" and "--cpu-boost" in svc.split()
    assert _flag(svc, "--service-account").startswith("code0-run@")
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
    assert env["CODE0_PUBLIC_URL"] == "https://code0.smalltech.in"      # the canonical host
    assert env["CODE0_INTERNAL_URL"] == SERVICE_URL                    # still the run.app URL
    assert env["CODE0_ZER0_CLIENT_ID"] == "code0"
    assert env["CODE0_ZER0_ISSUER"].startswith("https://")
    secrets = _pairs(_flag(svc, "--set-secrets"))
    assert secrets["CLAUDE_CODE_OAUTH_TOKEN"] == "code0-claude-oauth-token:latest"
    assert secrets["CODE0_ZER0_CLIENT_SECRET"] == "code0-zer0-client-secret:latest"
    assert secrets["CODE0_SESSION_SECRET"] == "code0-session-secret:latest"
    assert secrets["CODE0_DATABASE_URL"] == "code0-database-url:latest"
    assert secrets["CODE0_MCP_TOKEN"] == "code0-mcp-token:latest"
    assert secrets["CODE0_GITHUB_TOKEN"] == "code0-github-token:latest"
    assert env["CODE0_CREDENTIALS_STORE"] == "secretmanager"
    assert env["CODE0_SERVICE_ACCOUNT_EMAIL"].startswith("code0-run@")   # signs the worker's URLs
    assert _flag(svc, "--concurrency") == "250"
    assert env["CODE0_JOB_TIMEOUT_S"] == "23400"
    assert env["CODE0_DEMOS_URL"] == DEMOS_URL
    assert env["CODE0_DEMOS_SA_EMAIL"] == DEMOS_SA
    assert env["CODE0_SCHEDULER_SA_EMAIL"] == SCHEDULER_SA
    assert "86400" not in svc and "--allow-unauthenticated" not in svc
    # secrets only via Secret Manager, never as plain env
    assert not {"CLAUDE_CODE_OAUTH_TOKEN", "CODE0_SESSION_SECRET", "CODE0_ZER0_CLIENT_SECRET",
                "CODE0_DATABASE_URL", "CODE0_MCP_TOKEN", "CODE0_GITHUB_TOKEN"} & set(env)


def test_job_plan(plan):
    """B3: the build job holds no secret and has no VPC."""
    job = _one(plan, "gcloud run jobs update code0-worker ")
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
                   "CODE0_INTERNAL_URL": SERVICE_URL, "CODE0_LOG_LEVEL": "INFO"}
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in job


def test_migrate_plan(plan):
    mig = _one(plan, "gcloud run jobs update code0-migrate ")
    assert _flag(mig, "--service-account").startswith("code0-run@")   # only code0-run reads the DB URL
    assert _flag(mig, "--command") == "alembic"
    assert _flag(mig, "--args") == "upgrade,head"
    assert _flag(mig, "--vpc-egress") == "private-ranges-only"
    assert _flag(mig, "--task-timeout") == "600s"
    assert _pairs(_flag(mig, "--set-secrets")) == {"CODE0_DATABASE_URL": "code0-database-url:latest"}
    assert _pairs(_flag(mig, "--set-env-vars")) == {"CODE0_ENV": "production"}
    execute = _one(plan, "gcloud run jobs execute code0-migrate ")
    assert execute.endswith("--wait")
    assert plan.index(mig) < plan.index(execute)


def test_image_and_revision_cleanup_lines(plan):
    submit = _one(plan, "gcloud builds submit ")
    assert "--config deploy/cloudbuild.yaml" in submit and "_IMAGE=" in submit
    assert "# then delete every revision of code0 except the serving one" in plan


def test_demos_plan_sets_everything_the_app_needs_but_no_secret_and_no_vpc(plan):
    """Terraform creates code0-demos with a placeholder image: this rollout sets image, args, env,
    concurrency and resources — and clears (never sets) secrets and VPC."""
    demos = _one(plan, "gcloud run services update code0-demos ")
    words = demos.split()
    assert "/code0/code0:" in _flag(demos, "--image")
    assert _flag(demos, "--service-account") == DEMOS_SA
    assert _flag(demos, "--args") == "demos"
    assert _flag(demos, "--port") == "8080"
    assert _flag(demos, "--cpu") == "2" and _flag(demos, "--memory") == "4Gi"
    assert _flag(demos, "--min-instances") == "0" and _flag(demos, "--max-instances") == "1"
    assert _flag(demos, "--concurrency") == "200" and _flag(demos, "--timeout") == "3600"
    assert _flag(demos, "--execution-environment") == "gen2" and "--cpu-boost" in words
    assert "--clear-network" in words and "--clear-secrets" in words
    assert "--allow-unauthenticated" not in words
    for flag in ("--set-secrets", "--update-secrets", "--network", "--subnet", "--vpc-egress",
                 "--vpc-connector", "--network-tags", "--add-cloudsql-instances", "--command"):
        assert flag not in words, flag
    env = _pairs(_flag(demos, "--set-env-vars"))
    assert env == {"CODE0_ENV": "production", "CODE0_INTERNAL_URL": SERVICE_URL, "CODE0_DEMOS_URL": DEMOS_URL,
                   "CODE0_DEMO_MAX_RUNNING": "3", "CODE0_DEMO_IDLE_MIN": "15",
                   "CODE0_DEMO_FIRST_HITS_PER_MIN": "6", "CODE0_DEMO_MAX_QUEUED": "12",
                   "CODE0_LOG_LEVEL": "INFO"}
    assert not re.search(r"SECRET|TOKEN|DATABASE|PASSWORD|GCS|BUCKET|ZER0", demos.split("--set-env-vars")[1])


def test_plan_matches_the_spec_commands(plan):
    """spec/architecture.md → "R1 deploy plan": the commands, verbatim."""
    image = re.search(r"image=(\S+)", plan).group(1)
    lines = [line.split("   # ")[0] for line in plan.splitlines()]
    expected = [
        f"gcloud builds submit --project {PROJECT} --region us-central1 --config deploy/cloudbuild.yaml "
        f"--substitutions _IMAGE={image} .",
        f"gcloud run jobs execute code0-migrate --project {PROJECT} --region us-central1 --wait",
        f"gcloud run services update code0-demos --image {image} --project {PROJECT} --region us-central1 "
        f"--service-account {DEMOS_SA} --args demos --port 8080 "
        "--cpu 2 --memory 4Gi --min-instances 0 --max-instances 1 --concurrency 200 --timeout 3600 "
        "--execution-environment gen2 --cpu-boost --clear-network --clear-secrets "
        f"--set-env-vars CODE0_ENV=production,CODE0_INTERNAL_URL={SERVICE_URL},CODE0_DEMOS_URL={DEMOS_URL},"
        "CODE0_DEMO_MAX_RUNNING=3,CODE0_DEMO_IDLE_MIN=15,CODE0_DEMO_FIRST_HITS_PER_MIN=6,"
        "CODE0_DEMO_MAX_QUEUED=12,CODE0_LOG_LEVEL=INFO",
        f"curl -sS -o /dev/null -w '%{{http_code}} %{{redirect_url}}\\n' {SERVICE_URL}/login",
        "curl -fsS https://code0.smalltech.in/health",
        f"gcloud beta run domain-mappings describe --domain code0.smalltech.in --project {PROJECT} "
        "--region us-central1 --flatten='status.conditions[]' --filter='status.conditions.type=Ready' "
        "--format='value(status.conditions.status)'",
    ]
    for cmd in expected:
        assert cmd in lines, f"missing from the plan:\n{cmd}"
    assert "302 https://code0.smalltech.in/login (fail closed)" in plan
    assert plan.count("warn only") >= 3          # the domain health, the mapping and the tick attempt


def test_plan_never_enables_dev_login(plan):
    assert "CODE0_DEV_LOGIN" not in plan
    assert "CODE0_DEV_LOGIN=" not in SCRIPT.read_text()


def test_no_binding_is_ever_written_and_demos_sa_is_named_only_where_expected(plan):
    assert "iam-policy-binding" not in plan
    naming = [line for line in plan.splitlines() if not line.startswith("#") and "code0-demos@" in line]
    assert len(naming) == 3, naming        # the demos update, the service env, the project policy read
    assert any(line.startswith("gcloud projects get-iam-policy ") for line in naming)


def test_no_86400_left_in_the_default_plan(plan):
    assert "86400" not in plan
    assert "86400" not in "\n".join(line for line in SCRIPT.read_text().splitlines()
                                     if not line.lstrip().startswith("#"))


def test_rollback_knob_restores_the_long_job_timeout(tmp_path):
    """A rollback to a pre-Phase-5 image (pauses inside the execution) needs the old 24 h timeout."""
    res, calls = _run_script(tmp_path, "--only", "job,service", env_extra={"JOB_TIMEOUT_S": "86400"})
    assert res.returncode == 0 and calls == []
    assert _flag(_one(res.stdout, "gcloud run jobs update code0-worker "), "--task-timeout") == "86400s"
    svc = _one(res.stdout, "gcloud run services update code0 ")
    assert _pairs(_flag(svc, "--set-env-vars"))["CODE0_JOB_TIMEOUT_S"] == "86400"


def test_public_url_rollback_to_the_run_app_url(tmp_path):
    res, calls = _run_script(tmp_path, "--only", "service", env_extra={"PUBLIC_URL": SERVICE_URL})
    assert res.returncode == 0 and calls == []
    env = _pairs(_flag(_one(res.stdout, "gcloud run services update code0 "), "--set-env-vars"))
    assert env["CODE0_PUBLIC_URL"] == SERVICE_URL and env["CODE0_INTERNAL_URL"] == SERVICE_URL


def test_names_are_overridable(tmp_path):
    res, calls = _run_script(tmp_path, "--only", "demos,service", env_extra={
        "DEMOS_SERVICE": "d0", "DEMOS_SA_NAME": "d0-sa", "SCHEDULER_SA_NAME": "s0-sa",
        "DEMOS_URL": "https://demos.example"})
    assert res.returncode == 0 and calls == []
    demos = _one(res.stdout, "gcloud run services update d0 ")
    assert _flag(demos, "--service-account") == f"d0-sa@{PROJECT}.iam.gserviceaccount.com"
    assert _pairs(_flag(demos, "--set-env-vars"))["CODE0_DEMOS_URL"] == "https://demos.example"
    env = _pairs(_flag(_one(res.stdout, "gcloud run services update code0 "), "--set-env-vars"))
    assert env["CODE0_DEMOS_URL"] == "https://demos.example"
    assert env["CODE0_SCHEDULER_SA_EMAIL"] == f"s0-sa@{PROJECT}.iam.gserviceaccount.com"


def test_every_step_alone_makes_no_gcloud_call_in_a_dry_run(tmp_path):
    for only in ("image", "migrate", "job", "demos", "service", "verify"):
        res, calls = _run_script(tmp_path, "--only", only)
        assert res.returncode == 0, res.stderr
        assert calls == [], (only, calls)


def test_dockerfile_import_check_covers_the_demos_app():
    assert "code0.demos.app" in DOCKERFILE.read_text()


def test_readme_documents_the_ownership_split_the_domain_and_the_rollout():
    text = README.read_text()
    for needle in ("product_code0.tf", "https://code0.smalltech.in", "code0-demos", "code0-tick",
                   "--only job,demos,service", "23400", "JOB_TIMEOUT_S=86400", "concurrency 250",
                   "never creates", "Revisions", "WARN domain", "302", "handles **no secret value at all**",
                   "PUBLIC_URL=https://code0-870371939888.us-central1.run.app"):
        assert needle in text, needle
    top = (ROOT / "README.md").read_text()
    deploy = top[top.index("## Deploy (Google Cloud)"):top.index("## Layout")]
    assert "product_code0.tf" in deploy and "https://code0.smalltech.in" in deploy
    assert "never creates" in deploy and "--only iam" not in deploy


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


# ---- deploy.sh --apply against recording stubs ------------------------------------------------------
# (the stubs record every call; --apply must only ever reach them)

APPLY_STUB_GCLOUD = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >> "$STUB_DIR/argv"
case "$1 $3" in
  "run describe")
    case " ${STUB_MISSING:-} " in
      *" $4 "*) echo "ERROR: (gcloud) Cannot find [$4]" >&2; exit 1 ;;
    esac ;;
esac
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
  *" run services describe code0 "*)
    case " $* " in
      *latestReadyRevisionName*) echo code0-00002 ;;
      *) printf '%s\n' "$STUB_URL" ;;
    esac
    exit 0 ;;
  *" run revisions list "*) printf 'code0-00001\ncode0-00002\n'; exit 0 ;;
  *" domain-mappings describe "*)
    [ "${STUB_DOMAIN_FAILS:-0}" = 1 ] && { echo "ERROR: (gcloud) Cannot find domain mapping" >&2; exit 1; }
    printf '%s\n' "${STUB_DOMAIN_READY-True}"; exit 0 ;;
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
  "secrets versions list")
    case " ${STUB_NO_VERSION:-} " in *" $4 "*) exit 0 ;; esac
    echo "projects/p/secrets/$4/versions/1"; exit 0 ;;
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
  */login)
    [ "${STUB_LOGIN_FAILS:-0}" = 1 ] && { echo "curl: (7) Failed to connect" >&2; exit 7; }
    printf '%s' "${STUB_LOGIN_ANSWER:-302 https://code0.smalltech.in/login}"; exit 0 ;;
  https://code0.smalltech.in/health)
    [ "${STUB_DOMAIN_HEALTH_FAILS:-0}" = 1 ] && { echo "curl: (35) SSL connect error" >&2; exit 35; }
    echo '{"status":"ok"}'; exit 0 ;;
esac
for a in "$@"; do
  case "$a" in
    -w) printf '%s' "${STUB_APPS_ANSWER:-307 https://code0-demos-870371939888.us-central1.run.app/apps/b_aaaaaaaaaa/}"; exit 0 ;;
    */health) [ "${STUB_HEALTH_FAILS:-0}" = 1 ] && case "$a" in *code0-demos*) exit 22 ;; esac ;;
  esac
done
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
                "STUB_PROJECT": "ai-agent-boilerplate0",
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


INFRA_POINTER = ("does not exist — it is created by smallTechOrg/infra "
                 "(gcp/ai-agent-boilerplate0/product_code0.tf); merge that PR first")


@pytest.mark.parametrize("only,missing,update", [
    ("migrate", "code0-migrate", "run jobs update"),
    ("job", "code0-worker", "run jobs update"),
    ("demos", "code0-demos", "run services update"),
    ("service", "code0", "run services update"),
])
def test_apply_refuses_to_create_a_missing_target(tmp_path, only, missing, update):
    """Replaces the old create-if-missing paths (fresh project: SAs, tick, services): a rollout is an
    ``update``; a missing target exits 1 with the infra pointer and no update/execute call recorded."""
    res, stub = _run_apply(tmp_path, "--only", only, STUB_MISSING=missing)
    assert res.returncode == 1, res.stdout + res.stderr
    assert f"{missing} {INFRA_POINTER}" in res.stderr
    argv = (stub / "argv").read_text()
    assert " update " not in f" {argv} " and "execute" not in argv and "builds submit" not in argv
    assert f"run {update.split()[1]} describe {missing} " in argv    # the read-only existence check


def test_apply_with_every_target_present_rolls_out_in_order_and_creates_nothing(tmp_path):
    """Replaces test_apply_on_an_existing_deployment_updates_in_order (and the fresh-project test)."""
    res, stub = _run_apply(tmp_path)
    assert res.returncode == 0, res.stdout + res.stderr
    argv = (stub / "argv").read_text().splitlines()

    def at(prefix: str) -> int:
        return next(i for i, a in enumerate(argv) if a.startswith(prefix))

    order = [at("builds submit "), at("run jobs update code0-migrate "), at("run jobs execute code0-migrate "),
             at("run jobs update code0-worker "), at("run services update code0-demos "),
             at("run services update code0 "), at("run revisions delete code0-00001 "),
             at("beta run domain-mappings describe ")]
    assert order == sorted(order) and len(set(order)) == len(order), order
    assert "--wait" in argv[at("run jobs execute code0-migrate ")]
    assert not any(a.startswith("run revisions delete code0-00002 ") for a in argv)    # never the serving one
    joined = "\n".join(argv)
    for needle in FORBIDDEN:
        assert needle.removeprefix("gcloud ") not in joined, needle
    assert "--task-timeout 23400s" in joined and "--clear-network --clear-secrets" in joined


def test_apply_under_xtrace_handles_no_secret_value(tmp_path):
    res, stub = _run_apply(tmp_path, "--only", "job,service,verify")
    assert res.returncode == 0, res.stdout + res.stderr
    argv = (stub / "argv").read_text()
    assert "secrets versions" in argv and "versions list code0-github-token" in argv   # read-only presence check
    assert "versions access" not in argv and "versions add" not in argv
    assert "CODE0_GITHUB_TOKEN=code0-github-token:latest" in argv


def test_apply_service_drops_the_github_mount_while_it_has_no_version(tmp_path):
    res, stub = _run_apply(tmp_path, "--only", "service", STUB_NO_VERSION="code0-github-token")
    assert res.returncode == 0, res.stdout + res.stderr
    assert "CODE0_GITHUB_TOKEN" not in (stub / "argv").read_text()
    assert "deploying without CODE0_GITHUB_TOKEN" in res.stdout


def test_apply_service_refuses_without_a_claude_token_version(tmp_path):
    res, stub = _run_apply(tmp_path, "--only", "service", STUB_NO_VERSION="code0-claude-oauth-token")
    assert res.returncode == 1 and "HUMAN STEP (a)" in res.stderr
    assert "run services update code0 " not in (stub / "argv").read_text()


def test_apply_job_needs_no_claude_token_version(tmp_path):
    res, stub = _run_apply(tmp_path, "--only", "job", STUB_NO_VERSION="code0-claude-oauth-token")
    assert res.returncode == 0, res.stdout + res.stderr
    assert "run jobs update code0-worker " in (stub / "argv").read_text()


# ---- verify: the canonical host (Round 2 R1) -----------------------------------------------------

@pytest.mark.parametrize("answer", ["200 ", "302 https://evil.example/login", "302 https://code0.smalltech.in/",
                                    "301 https://code0.smalltech.in/login", "000 "])
def test_apply_verify_fails_unless_login_is_a_302_to_the_custom_domain(tmp_path, answer):
    res, _ = _run_apply(tmp_path, "--only", "verify", STUB_LOGIN_ANSWER=answer)
    assert res.returncode == 1, res.stdout
    assert "FAILED:" in res.stdout and "not 302 https://code0.smalltech.in/login" in res.stdout


def test_apply_verify_fails_when_the_login_probe_gets_no_answer(tmp_path):
    res, _ = _run_apply(tmp_path, "--only", "verify", STUB_LOGIN_FAILS="1")
    assert res.returncode == 1 and "curl exit 7" in res.stdout


def test_apply_verify_ok_on_the_canonical_redirect(tmp_path):
    res, stub = _run_apply(tmp_path, "--only", "verify")
    assert res.returncode == 0, res.stdout + res.stderr
    assert "ok: https://code0-870371939888.us-central1.run.app/login → 302 https://code0.smalltech.in/login" \
        in res.stdout
    assert "ok: https://code0.smalltech.in/health answered" in res.stdout
    assert "ok: the code0.smalltech.in domain mapping is Ready" in res.stdout
    assert "WARN domain" not in res.stdout
    assert "domain-mappings describe --domain code0.smalltech.in" in (stub / "argv").read_text()


@pytest.mark.parametrize("stub_env,warning", [
    ({"STUB_DOMAIN_HEALTH_FAILS": "1"}, "WARN domain: https://code0.smalltech.in/health did not answer"),
    ({"STUB_DOMAIN_READY": "False"}, "WARN domain: the code0.smalltech.in domain mapping is not Ready"),
    ({"STUB_DOMAIN_READY": ""}, "WARN domain: the code0.smalltech.in domain mapping is not Ready"),
    ({"STUB_DOMAIN_FAILS": "1"}, "WARN domain: the code0.smalltech.in domain mapping is not Ready"),
])
def test_apply_verify_only_warns_when_the_custom_domain_is_not_up_yet(tmp_path, stub_env, warning):
    """The managed certificate is issued asynchronously: the domain's /health and the mapping's Ready
    condition warn, never fail."""
    res, _ = _run_apply(tmp_path, "--only", "verify", **stub_env)
    assert res.returncode == 0, res.stdout + res.stderr
    assert warning in res.stdout


def test_apply_verify_skips_the_redirect_check_after_a_public_url_rollback(tmp_path):
    res, _ = _run_apply(tmp_path, "--only", "verify", PUBLIC_URL="https://code0-870371939888.us-central1.run.app",
                        STUB_LOGIN_ANSWER="200 ")
    assert "no canonical-host redirect to check" in res.stdout
    assert "FAILED" not in res.stdout


# ---- verify and the service step (kept from Phase 4/5 on the new plan) ----------------------------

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
    assert "FAILED: code0-worker@ai-agent-boilerplate0.iam.gserviceaccount.com appears in" in res.stdout and "ok: no code0-worker" not in res.stdout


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
    assert "code0-demos " + INFRA_POINTER in res.stderr
    assert "run services update code0 " not in (stub / "argv").read_text()
    (tmp_path / "m").mkdir()
    res, stub = _run_apply(tmp_path / "m", "--only", "demos,service",
                           STUB_DEMOS_URL="https://code0-demos-abc-uc.a.run.app")
    assert res.returncode == 1 and "is not among code0-demos's URLs" in res.stderr
    argv = (stub / "argv").read_text()
    assert "run services update code0-demos " in argv and "run services update code0 " not in argv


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
