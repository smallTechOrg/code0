#!/usr/bin/env bash
# code0 → Google Cloud: Cloud Run services `code0` + `code0-demos` and Cloud Run Job `code0-worker` (one image),
# GCS bucket, Secret Manager, Cloud SQL on the shared `ai-agent-db` instance, Cloud Scheduler `code0-tick`.
#
#   deploy/deploy.sh                 # DRY RUN (default): print every gcloud command, run none
#   deploy/deploy.sh --apply         # really do it (idempotent: re-running only updates)
#   deploy/deploy.sh --apply --only image,migrate,job,service    # a subset of steps (a redeploy)
#
# Steps: apis registry bucket accounts secrets database iam image migrate job demos service scheduler verify
# Human-only steps (the script never does them; see deploy/README.md):
#   (a) the Claude token:  printf %s "$TOKEN" | gcloud secrets versions add code0-claude-oauth-token --data-file=-
#   (b) register code0 as an OIDC client in Zer0 (redirect <PUBLIC_URL>/auth/zer0/callback).
#   (c) Phase 4: the GitHub export token -> code0-github-token; tenant Claude logins from /settings.
# Phase 4 (B3 worker isolation) is the default plan; B3=0 restores the Phase 2 job settings (rollback
# to a Phase 3 image: IMAGE_TAG=<old> B3=0 deploy/deploy.sh --apply --only iam,job,service).
# Phase 5: `code0-demos` (role-less SA, no secrets, no VPC) serves the demos; `code0-tick` calls
# /internal/tick every minute. Live order: --only apis,accounts,image,migrate; then job,demos,service;
# then scheduler,verify (deploy/README.md → Phase 5).
# Every name below can be overridden from the environment, e.g. `PROJECT=x REGION=y deploy/deploy.sh`.
# Never trace: secret values pass through this script (only ever on pipes/stdin, never on argv), and
# `bash -x deploy.sh` would otherwise print them. Silenced so the `set +x` itself isn't traced.
{ set +x; } 2>/dev/null
set -euo pipefail

# ---- settings (override via env) -------------------------------------------------------------------
PROJECT="${PROJECT:-ai-agent-boilerplate0}"
PROJECT_NUMBER="${PROJECT_NUMBER:-870371939888}"     # gcloud projects describe $PROJECT --format='value(projectNumber)'
REGION="${REGION:-us-central1}"
SERVICE="${SERVICE:-code0}"
JOB="${JOB:-code0-worker}"
MIGRATE_JOB="${MIGRATE_JOB:-code0-migrate}"
AR_REPO="${AR_REPO:-code0}"
IMAGE_NAME="${IMAGE_NAME:-code0}"
BUCKET="${BUCKET:-code0-builds-ai-agent-boilerplate0}"
SERVICE_SA_NAME="${SERVICE_SA_NAME:-code0-run}"
JOB_SA_NAME="${JOB_SA_NAME:-code0-worker}"
SQL_INSTANCE="${SQL_INSTANCE:-ai-agent-db}"
DB_NAME="${DB_NAME:-code0}"
DB_USER="${DB_USER:-code0}"
DB_HOST="${DB_HOST:-10.110.112.7}"                   # ai-agent-db private IP (ipv4Enabled=false)
DB_SSLMODE="${DB_SSLMODE:-require}"                  # instance sslMode=ENCRYPTED_ONLY
NETWORK="${NETWORK:-default}"                        # ai-agent-db privateNetwork
SUBNET="${SUBNET:-default}"                          # us-central1 10.128.0.0/20 (Direct VPC egress)
ZER0_ISSUER="${ZER0_ISSUER:-https://zer0.smalltech.in}"
ZER0_CLIENT_ID="${ZER0_CLIENT_ID:-code0}"
ZER0_TENANT="${ZER0_TENANT:-smalltech}"
# Cloud Run's deterministic URL (https://<service>-<project-number>.<region>.run.app) is known before
# the first deploy, so no second pass is needed; set PUBLIC_URL for a custom domain.
SERVICE_URL="${SERVICE_URL:-https://${SERVICE}-${PROJECT_NUMBER}.${REGION}.run.app}"
PUBLIC_URL="${PUBLIC_URL:-$SERVICE_URL}"
INTERNAL_URL="${INTERNAL_URL:-$SERVICE_URL}"
SERVICE_CPU="${SERVICE_CPU:-1}"
SERVICE_MEMORY="${SERVICE_MEMORY:-2Gi}"
SERVICE_MAX_INSTANCES="${SERVICE_MAX_INSTANCES:-1}"  # one instance: demos + background loops stay coherent
SERVICE_CONCURRENCY="${SERVICE_CONCURRENCY:-250}"   # Phase 5 (M5): SSE streams are capped in-app (150)
SERVICE_TIMEOUT="${SERVICE_TIMEOUT:-3600}"           # SSE streams
JOB_CPU="${JOB_CPU:-2}"
JOB_MEMORY="${JOB_MEMORY:-4Gi}"
# Phase 5 (H3): from 5F on, a usage-limit pause checkpoints and exits, so one execution needs only the
# 6 h active cap + 30 min (CODE0_BUILD_MAX_HOURS × 3600 + 1800). Before 5F a pause still sleeps inside the
# execution, so the job and service steps are applied only from an image that contains 5F.
# Rollback to a pre-Phase-5 image: JOB_TIMEOUT_S=86400.
JOB_TIMEOUT_S="${JOB_TIMEOUT_S:-23400}"
JOB_TASK_TIMEOUT="${JOB_TASK_TIMEOUT:-${JOB_TIMEOUT_S}s}"
IMAGE_TAG="${IMAGE_TAG:-$(git rev-parse --short=12 HEAD 2>/dev/null || echo manual)}"
# Phase 4 B3 (spec/architecture.md -> "Phase 4 deploy plan"): the build job holds no secret, has no
# VPC and its SA no role; the worker reaches only its own build through the service's internal API.
B3="${B3:-1}"
TENANTS="${TENANTS:-smalltech}"                      # one code0-claude-token-<tenant> secret each
# Phase 5 (B1/B2, H4; spec/architecture.md -> "Phase 5 deploy plan"): demos on their own service and
# origin, under an SA with NO role anywhere; the scheduler SA may only invoke the code0 service.
DEMOS_SERVICE="${DEMOS_SERVICE:-code0-demos}"
DEMOS_SA_NAME="${DEMOS_SA_NAME:-code0-demos}"
SCHEDULER_SA_NAME="${SCHEDULER_SA_NAME:-code0-scheduler}"
SCHEDULER_JOB="${SCHEDULER_JOB:-code0-tick}"
DEMOS_URL="${DEMOS_URL:-https://${DEMOS_SERVICE}-${PROJECT_NUMBER}.${REGION}.run.app}"   # deterministic
DEMOS_CPU="${DEMOS_CPU:-2}"                          # uv sync + up to 3 MVPs
DEMOS_MEMORY="${DEMOS_MEMORY:-4Gi}"                  # Cloud Run's disk is in memory
DEMOS_MAX_INSTANCES="${DEMOS_MAX_INSTANCES:-1}"      # the demo registry is in memory
DEMOS_CONCURRENCY="${DEMOS_CONCURRENCY:-200}"
DEMO_MAX_RUNNING="${DEMO_MAX_RUNNING:-3}"
DEMO_IDLE_MIN="${DEMO_IDLE_MIN:-15}"
DEMO_FIRST_HITS_PER_MIN="${DEMO_FIRST_HITS_PER_MIN:-6}"
DEMO_MAX_QUEUED="${DEMO_MAX_QUEUED:-12}"
TICK_SCHEDULE="${TICK_SCHEDULE:-* * * * *}"          # every minute (UTC)

SERVICE_SA="${SERVICE_SA_NAME}@${PROJECT}.iam.gserviceaccount.com"
JOB_SA="${JOB_SA_NAME}@${PROJECT}.iam.gserviceaccount.com"
DEMOS_SA="${DEMOS_SA_NAME}@${PROJECT}.iam.gserviceaccount.com"
SCHEDULER_SA="${SCHEDULER_SA_NAME}@${PROJECT}.iam.gserviceaccount.com"
IMAGE="${REGION}-docker.pkg.dev/${PROJECT}/${AR_REPO}/${IMAGE_NAME}:${IMAGE_TAG}"

SECRET_CLAUDE="code0-claude-oauth-token"     # HUMAN adds the value (claude setup-token)
SECRET_ZER0="code0-zer0-client-secret"       # generated here; the same value is registered in Zer0
SECRET_SESSION="code0-session-secret"        # generated here
SECRET_DB_PASSWORD="code0-db-password"       # generated here; the Cloud SQL user's password
SECRET_DB_URL="code0-database-url"           # composed here from the password (CODE0_DATABASE_URL)
SECRET_GITHUB="code0-github-token"           # Phase 4: HUMAN adds the value (GitHub export); service only
SECRET_MCP="code0-mcp-token"                 # Phase 4: generated here; the bearer Zer0 sends to /mcp
TENANT_SECRET_PREFIX="code0-claude-token-"   # Phase 4: per-tenant Claude login, set from /settings

ALL_STEPS="apis registry bucket accounts secrets database iam image migrate job demos service scheduler verify"

# ---- args -----------------------------------------------------------------------------------------
APPLY=0
ONLY=""
usage() {
  sed -n '2,16p' "$0" | sed 's/^# \{0,1\}//'
  exit "${1:-0}"
}
while [ $# -gt 0 ]; do
  case "$1" in
    --apply) APPLY=1 ;;
    --dry-run) APPLY=0 ;;
    --only) ONLY="${2:?--only needs a comma-separated step list}"; shift ;;
    --only=*) ONLY="${1#--only=}" ;;
    -h|--help) usage 0 ;;
    *) echo "unknown argument: $1" >&2; usage 2 ;;
  esac
  shift
done
case "$B3" in 0|1) ;; *) echo "B3 must be 0 or 1" >&2; exit 2 ;; esac
for t in $TENANTS; do
  [[ "$t" =~ ^[a-z0-9][a-z0-9-]{0,40}$ ]] || { echo "bad tenant name in TENANTS: $t" >&2; exit 2; }
done
if [ -n "$ONLY" ]; then
  for s in ${ONLY//,/ }; do
    case " $ALL_STEPS " in *" $s "*) ;; *) echo "unknown step: $s (steps: $ALL_STEPS)" >&2; exit 2 ;; esac
  done
fi

# ---- helpers --------------------------------------------------------------------------------------
note() { printf '# %s\n' "$*"; }
want() { [ -z "$ONLY" ] || case ",$ONLY," in *",$1,"*) return 0 ;; *) return 1 ;; esac; }
step() { printf '\n## step: %s\n' "$1"; }

quote_cmd() {
  local out="" a
  for a in "$@"; do
    if [[ "$a" =~ ^[A-Za-z0-9_@%+=:,./-]+$ ]]; then out+="$a "; else out+="'${a//\'/\'\\\'\'}' "; fi
  done
  printf '%s' "${out% }"
}

# run CMD…: dry-run prints it; --apply runs it.
run() {
  if [ "$APPLY" -eq 1 ]; then
    printf '+ %s\n' "$(quote_cmd "$@")"
    "$@"
  else
    printf '%s\n' "$(quote_cmd "$@")"
  fi
}

# exists CMD…: a read-only describe/list. Dry-run never calls gcloud: it prints the check and answers
# "missing", so the plan shows every create. --apply runs it quietly.
exists() {
  if [ "$APPLY" -eq 1 ]; then
    "$@" >/dev/null 2>&1
  else
    printf '# if missing (checked with: %s):\n' "$(quote_cmd "$@")"
    return 1
  fi
}

# secret_has_version NAME: true if the secret has an enabled version (dry-run: false).
secret_has_version() {
  [ "$APPLY" -eq 1 ] || return 1
  [ -n "$(gcloud secrets versions list "$1" --project "$PROJECT" --filter='state:ENABLED' --limit 1 \
          --format='value(name)' 2>/dev/null)" ]
}

# add_secret_value NAME LABEL: pipe a value from stdin into a new secret version; never printed.
add_secret_value() {
  local name="$1" label="$2"
  if [ "$APPLY" -eq 1 ]; then
    printf '+ <%s> | gcloud secrets versions add %s --project %s --data-file=-\n' "$label" "$name" "$PROJECT"
    gcloud secrets versions add "$name" --project "$PROJECT" --data-file=- >/dev/null
  else
    cat >/dev/null
    printf '<%s> | gcloud secrets versions add %s --project %s --data-file=-\n' "$label" "$name" "$PROJECT"
  fi
}

random_hex() { od -An -N"$1" -tx1 /dev/urandom | tr -d ' \n'; }

# random_db_password N: N random bytes as hex, wrapped so it satisfies Cloud SQL's password policy
# (at least one lowercase, one uppercase, one digit and one non-alphanumeric character — ai-agent-db
# enforces it; a hex-only password is refused with INVALID_PASSWORD). Every character stays in
# [A-Za-z0-9._~-], so the value is safe verbatim in JSON and in the database URL. The fixed "Pw-" / ".9"
# affixes add no secrecy; the entropy is the N random bytes.
random_db_password() { printf 'Pw-%s.9' "$(random_hex "$1")"; }

# run_removal CMD…: an IAM binding removal. Idempotent: ONLY gcloud's "policy binding … not found"
# answer (the binding is already gone) is tolerated. Any other failure — permission denied, a network
# error, a missing secret/bucket, a wrong project — aborts the deploy with gcloud's error, so a removal
# that did not happen can never pass for one that did. Dry-run prints it and calls nothing.
run_removal() {
  if [ "$APPLY" -eq 1 ]; then
    printf '+ %s\n' "$(quote_cmd "$@")"
    local err rc=0
    err="$("$@" 2>&1 >/dev/null)" || rc=$?
    if [ "$rc" -eq 0 ]; then
      return 0
    fi
    # gcloud's own wording for an absent binding: "Policy binding with the specified principal, role,
    # and condition not found!". An API status (NOT_FOUND for a missing secret/bucket, i.e. a wrong
    # project; PERMISSION_DENIED; …) is never this case, even though the command name says "binding".
    if ! printf '%s\n' "$err" | grep -Eq 'NOT_FOUND|PERMISSION_DENIED|UNAUTHENTICATED|FAILED_PRECONDITION' \
       && printf '%s\n' "$err" | grep -Eqi 'policy binding .*not (found|present)'; then
      note "  (no such binding — already removed)"
      return 0
    fi
    echo "ERROR: IAM binding removal failed (exit ${rc}): $(quote_cmd "$@")" >&2
    printf '%s\n' "$err" | sed 's/^/  gcloud: /' >&2
    echo "  The binding may still be in place; fix the cause and re-run: deploy/deploy.sh --apply --only iam" >&2
    exit 1
  else
    printf '%s\n' "$(quote_cmd "$@")"
  fi
}

tenant_secrets() { local t; for t in $TENANTS; do printf '%s%s\n' "$TENANT_SECRET_PREFIX" "$t"; done; }

# A secret's latest value → stdout (APPLY only). Callers pipe it on; it is never put in a variable
# that reaches argv.
secret_value() { gcloud secrets versions access latest --secret "$1" --project "$PROJECT"; }

# The DB password must be safe verbatim in JSON and in a URL's userinfo (generated: hex): exactly
# ONE line (a trailing newline is fine) of 16+ [A-Za-z0-9._~-]. `grep -x` alone would accept a
# multi-line value as soon as any line matched. The value only flows through the pipe.
db_password_ok() {
  { set +x; } 2>/dev/null
  secret_value "$SECRET_DB_PASSWORD" | awk '
    NR == 1 { ok = ($0 ~ /^[A-Za-z0-9._~-]+$/ && length($0) >= 16) }
    END { exit !(NR == 1 && ok) }'
}

# sql_user_exists: APPLY only — true if the Cloud SQL user already exists on the instance.
sql_user_exists() {
  [ -n "$(gcloud sql users list --instance "$SQL_INSTANCE" --project "$PROJECT" \
          --filter="name=${DB_USER}" --format='value(name)' 2>/dev/null)" ]
}

SQLADMIN_USERS_URL="https://sqladmin.googleapis.com/v1/projects/${PROJECT}/instances/${SQL_INSTANCE}/users"

# create_sql_user: Cloud SQL Admin API users.insert with the password from Secret Manager.
# `gcloud sql users create --password=…` would put it on argv (visible in ps / audit tooling), so:
# the JSON body is streamed secret → sed → curl stdin (--data-binary @-), and the bearer token is a
# header read from a process-substitution file (-H @/dev/fd/N). Neither value is ever on any argv
# or in a shell variable.
create_sql_user() {
  { set +x; } 2>/dev/null
  local resp op
  resp="$(secret_value "$SECRET_DB_PASSWORD" \
    | sed -e "s/^/{\"name\":\"${DB_USER}\",\"password\":\"/" -e 's/$/"}/' \
    | curl -fsS --max-time 60 -X POST -H 'Content-Type: application/json' \
        -H @<(gcloud auth print-access-token | sed 's/^/Authorization: Bearer /') \
        --data-binary @- "$SQLADMIN_USERS_URL")"
  op="$(printf '%s\n' "$resp" | sed -n 's/^ *"name": *"\([^"]*\)".*/\1/p' | head -n 1)"
  if [ -n "$op" ]; then
    gcloud sql operations wait "$op" --project "$PROJECT" --timeout 300 >/dev/null
  fi
}

# db_url_value: the CODE0_DATABASE_URL value → stdout, composed in a pipe (sed's argv holds only the
# non-secret parts; the password flows through stdin).
db_url_value() {
  { set +x; } 2>/dev/null
  secret_value "$SECRET_DB_PASSWORD" \
    | sed -e "s|^|postgresql+psycopg://${DB_USER}:|" \
          -e "s|\$|@${DB_HOST}:5432/${DB_NAME}?sslmode=${DB_SSLMODE}|" \
    | tr -d '\n'
}

join_by() { local IFS="$1"; shift; printf '%s' "$*"; }

# ---- runtime configuration (no secrets in plain env; CODE0_DEV_LOGIN never set) -------------------
COMMON_ENV=(
  "CODE0_ENV=production"
  "CODE0_RUNNER=cloudrun"
  "CODE0_STORAGE=gcs"
  "CODE0_GCS_BUCKET=${BUCKET}"
  "CODE0_GCP_PROJECT=${PROJECT}"
  "CODE0_GCP_REGION=${REGION}"
  "CODE0_JOB_NAME=${JOB}"
  "CODE0_JOB_TIMEOUT_S=${JOB_TIMEOUT_S}"
  "CODE0_PUBLIC_URL=${PUBLIC_URL}"
  "CODE0_INTERNAL_URL=${INTERNAL_URL}"
  "CODE0_ZER0_ISSUER=${ZER0_ISSUER}"
  "CODE0_ZER0_CLIENT_ID=${ZER0_CLIENT_ID}"
  "CODE0_ZER0_TENANT=${ZER0_TENANT}"
  "CODE0_LOG_LEVEL=INFO"
)
SERVICE_ENV=("${COMMON_ENV[@]}")
# Phase 5: every demo link points at the demos origin (the service refuses to start in production
# without it); only these two SAs' Google ID tokens may call /internal/demos/* and /internal/tick.
SERVICE_ENV+=("CODE0_DEMOS_URL=${DEMOS_URL}" "CODE0_DEMOS_SA_EMAIL=${DEMOS_SA}"
              "CODE0_SCHEDULER_SA_EMAIL=${SCHEDULER_SA}")
# The demos service: nothing secret, nothing private — only what it needs to find code0 and run demos.
DEMOS_ENV=("CODE0_ENV=production" "CODE0_INTERNAL_URL=${INTERNAL_URL}" "CODE0_DEMOS_URL=${DEMOS_URL}"
           "CODE0_DEMO_MAX_RUNNING=${DEMO_MAX_RUNNING}" "CODE0_DEMO_IDLE_MIN=${DEMO_IDLE_MIN}"
           "CODE0_DEMO_FIRST_HITS_PER_MIN=${DEMO_FIRST_HITS_PER_MIN}"
           "CODE0_DEMO_MAX_QUEUED=${DEMO_MAX_QUEUED}" "CODE0_LOG_LEVEL=INFO")
SERVICE_SECRETS="CLAUDE_CODE_OAUTH_TOKEN=${SECRET_CLAUDE}:latest,CODE0_ZER0_CLIENT_SECRET=${SECRET_ZER0}:latest,CODE0_SESSION_SECRET=${SECRET_SESSION}:latest,CODE0_DATABASE_URL=${SECRET_DB_URL}:latest"
MIGRATE_SECRETS="CODE0_DATABASE_URL=${SECRET_DB_URL}:latest"
VPC_FLAGS=(--network "$NETWORK" --subnet "$SUBNET" --vpc-egress private-ranges-only)
if [ "$B3" -eq 1 ]; then
  # Phase 4: the service signs the worker's storage URLs as itself (IAM signBlob), keeps the tenant
  # Claude logins in Secret Manager, and alone holds the MCP bearer and the GitHub token.
  SERVICE_ENV+=("CODE0_CREDENTIALS_STORE=secretmanager" "CODE0_SERVICE_ACCOUNT_EMAIL=${SERVICE_SA}")
  SERVICE_SECRETS="${SERVICE_SECRETS},CODE0_MCP_TOKEN=${SECRET_MCP}:latest"
  # The build job: no secret at all (the Claude env comes from the claim response), no DB, no
  # bucket name, no Zer0 settings — CODE0_HARNESS_DIR is baked into the image. The runner adds the
  # one-time CODE0_BUILD_CLAIM (+ CODE0_STORAGE=service) per execution.
  JOB_ENV=("CODE0_ENV=production" "CODE0_STORAGE=service" "CODE0_INTERNAL_URL=${INTERNAL_URL}"
           "CODE0_LOG_LEVEL=INFO")
  JOB_SECRET_FLAGS=(--clear-secrets)
  JOB_NETWORK_FLAGS=(--clear-network)                 # public egress only: nothing private to reach
  MIGRATE_SA="$SERVICE_SA"                            # the DB URL is readable by code0-run only
else
  # Phase 2 job (rollback to a Phase 3 image): DB URL + Claude token mounted, Direct VPC egress.
  # The build session runs inside the worker container, so every secret here is reachable by it
  # (spec/architecture.md -> Security -> What a Cloud Run build session can reach).
  JOB_ENV=("${COMMON_ENV[@]}")
  JOB_SECRET_FLAGS=(--set-secrets "CLAUDE_CODE_OAUTH_TOKEN=${SECRET_CLAUDE}:latest,CODE0_DATABASE_URL=${SECRET_DB_URL}:latest")
  JOB_NETWORK_FLAGS=("${VPC_FLAGS[@]}")
  MIGRATE_SA="$JOB_SA"
fi
ENV_FLAG="$(join_by , "${SERVICE_ENV[@]}")"
JOB_ENV_FLAG="$(join_by , "${JOB_ENV[@]}")"
DEMOS_ENV_FLAG="$(join_by , "${DEMOS_ENV[@]}")"
# The worker and the migrate job never sign cookies -> no CODE0_SESSION_SECRET (code0.config process role).

if [ "$APPLY" -eq 1 ]; then
  note "APPLY mode: project=${PROJECT} region=${REGION} image=${IMAGE}"
  command -v gcloud >/dev/null || { echo "gcloud not found" >&2; exit 1; }
  [ "$(gcloud config get-value project 2>/dev/null)" = "$PROJECT" ] \
    || note "note: gcloud's default project differs; every command passes --project ${PROJECT}"
else
  note "DRY RUN (default) — nothing is executed; pass --apply to run these commands."
  note "project=${PROJECT} region=${REGION} image=${IMAGE}"
fi

# ---- 1. APIs --------------------------------------------------------------------------------------
if want apis; then
  step apis
  run gcloud services enable run.googleapis.com artifactregistry.googleapis.com cloudbuild.googleapis.com \
    secretmanager.googleapis.com sqladmin.googleapis.com storage.googleapis.com iam.googleapis.com \
    compute.googleapis.com cloudscheduler.googleapis.com --project "$PROJECT"
fi

# ---- 2. Artifact Registry -------------------------------------------------------------------------
if want registry; then
  step registry
  if ! exists gcloud artifacts repositories describe "$AR_REPO" --location "$REGION" --project "$PROJECT"; then
    run gcloud artifacts repositories create "$AR_REPO" --repository-format docker --location "$REGION" \
      --description "code0 service + worker image" --project "$PROJECT"
  fi
fi

# ---- 3. GCS bucket (raw stream logs, repo bundles, session snapshots, demo snapshots) ---------------
if want bucket; then
  step bucket
  if ! exists gcloud storage buckets describe "gs://${BUCKET}" --project "$PROJECT"; then
    run gcloud storage buckets create "gs://${BUCKET}" --project "$PROJECT" --location "$REGION" \
      --uniform-bucket-level-access --public-access-prevention --default-storage-class STANDARD
  fi
fi

# ---- 4. service accounts --------------------------------------------------------------------------
if want accounts; then
  step accounts
  if ! exists gcloud iam service-accounts describe "$SERVICE_SA" --project "$PROJECT"; then
    run gcloud iam service-accounts create "$SERVICE_SA_NAME" --display-name "code0 service (Cloud Run)" \
      --project "$PROJECT"
  fi
  if ! exists gcloud iam service-accounts describe "$JOB_SA" --project "$PROJECT"; then
    run gcloud iam service-accounts create "$JOB_SA_NAME" --display-name "code0 build worker (Cloud Run Job)" \
      --project "$PROJECT"
  fi
  # Phase 5: the demos service's identity. It gets NO role anywhere (verify checks): it only mints its
  # own ID tokens from the metadata server, which needs none.
  if ! exists gcloud iam service-accounts describe "$DEMOS_SA" --project "$PROJECT"; then
    run gcloud iam service-accounts create "$DEMOS_SA_NAME" --display-name "code0 demos (Cloud Run; no roles)" \
      --project "$PROJECT"
  fi
  # Phase 5: Cloud Scheduler's identity for the tick (roles/run.invoker on the code0 service only).
  if ! exists gcloud iam service-accounts describe "$SCHEDULER_SA" --project "$PROJECT"; then
    run gcloud iam service-accounts create "$SCHEDULER_SA_NAME" --display-name "code0 tick (Cloud Scheduler invoker)" \
      --project "$PROJECT"
  fi
fi

# ---- 5. secrets (values never printed) ------------------------------------------------------------
if want secrets; then
  step secrets
  all_secrets=("$SECRET_CLAUDE" "$SECRET_ZER0" "$SECRET_SESSION" "$SECRET_DB_PASSWORD" "$SECRET_DB_URL")
  if [ "$B3" -eq 1 ]; then
    all_secrets+=("$SECRET_MCP" "$SECRET_GITHUB")
    while IFS= read -r s; do all_secrets+=("$s"); done < <(tenant_secrets)
  fi
  for s in "${all_secrets[@]}"; do
    if ! exists gcloud secrets describe "$s" --project "$PROJECT"; then
      run gcloud secrets create "$s" --replication-policy automatic --project "$PROJECT"
    fi
  done
  if [ "$B3" -eq 1 ] && ! secret_has_version "$SECRET_MCP"; then
    random_hex 32 | add_secret_value "$SECRET_MCP" "generated: 32 random bytes, hex — the bearer for Zer0's MCP registration"
  fi
  if ! secret_has_version "$SECRET_SESSION"; then
    random_hex 48 | add_secret_value "$SECRET_SESSION" "generated: 48 random bytes, hex"
  fi
  if ! secret_has_version "$SECRET_ZER0"; then
    random_hex 32 | add_secret_value "$SECRET_ZER0" "generated: 32 random bytes, hex — register the same value in Zer0"
  fi
  if ! secret_has_version "$SECRET_DB_PASSWORD"; then
    if [ "$APPLY" -eq 1 ] && sql_user_exists; then
      # A fresh password would not match the existing user's → every connection would fail.
      echo "ERROR: Cloud SQL user '${DB_USER}' already exists on ${SQL_INSTANCE}, but ${SECRET_DB_PASSWORD}" >&2
      echo "  has no enabled version. Refusing to generate a password that would not match it." >&2
      echo "  Either add the user's current password: printf %s \"\$PW\" | gcloud secrets versions add" >&2
      echo "  ${SECRET_DB_PASSWORD} --project ${PROJECT} --data-file=-   or delete the user, then re-run." >&2
      exit 1
    fi
    random_db_password 24 | add_secret_value "$SECRET_DB_PASSWORD" "generated: 24 random bytes, hex, wrapped to meet the Cloud SQL password policy"
  fi
  if ! secret_has_version "$SECRET_CLAUDE"; then
    note "HUMAN STEP (a): ${SECRET_CLAUDE} has no value yet. The owner runs 'claude setup-token' locally, then:"
    note "  printf %s \"\$TOKEN\" | gcloud secrets versions add ${SECRET_CLAUDE} --project ${PROJECT} --data-file=-"
  fi
  if [ "$B3" -eq 1 ]; then
    if ! secret_has_version "$SECRET_GITHUB"; then
      note "HUMAN STEP (c): ${SECRET_GITHUB} is empty — GitHub export stays off until a smallTechOrg owner adds"
      note "  a fine-grained token: printf %s \"\$TOKEN\" | gcloud secrets versions add ${SECRET_GITHUB} --project ${PROJECT} --data-file=-"
    fi
    note "Tenant Claude logins (${TENANTS}): set from code0's /settings by a tenant admin (no value here)."
  fi
fi

# ---- 6. Cloud SQL: database + user on the existing shared instance (private IP) -------------------
if want database; then
  step database
  if ! exists gcloud sql databases describe "$DB_NAME" --instance "$SQL_INSTANCE" --project "$PROJECT"; then
    run gcloud sql databases create "$DB_NAME" --instance "$SQL_INSTANCE" --project "$PROJECT"
  fi
  user_exists=1
  if [ "$APPLY" -eq 1 ]; then
    sql_user_exists || user_exists=0
  else
    printf '# if missing (checked with: gcloud sql users list --instance %s --project %s --filter=name=%s):\n' \
      "$SQL_INSTANCE" "$PROJECT" "$DB_USER"
    user_exists=0
  fi
  if [ "$APPLY" -eq 1 ]; then
    if ! secret_has_version "$SECRET_DB_PASSWORD"; then
      echo "ERROR: ${SECRET_DB_PASSWORD} has no enabled version; run the 'secrets' step first." >&2
      exit 1
    fi
    if ! db_password_ok; then
      echo "ERROR: ${SECRET_DB_PASSWORD} must be 16+ characters of [A-Za-z0-9._~-] (it is used verbatim" >&2
      echo "  in JSON and in the database URL). Add a new version and re-run." >&2
      exit 1
    fi
  fi
  if [ "$user_exists" -eq 0 ]; then
    if [ "$APPLY" -eq 1 ]; then
      printf '+ <%s as JSON> | curl -X POST -H @<(gcloud auth print-access-token) --data-binary @- %s\n' \
        "$SECRET_DB_PASSWORD" "$SQLADMIN_USERS_URL"
      create_sql_user
    else
      printf '<%s as JSON> | curl -X POST -H @<(gcloud auth print-access-token) --data-binary @- %s\n' \
        "$SECRET_DB_PASSWORD" "$SQLADMIN_USERS_URL"
      note "  (Cloud SQL Admin users.insert: creates user ${DB_USER}; the password never touches argv)"
    fi
  fi
  if ! secret_has_version "$SECRET_DB_URL"; then
    if [ "$APPLY" -eq 1 ]; then
      db_url_value | add_secret_value "$SECRET_DB_URL" "postgresql+psycopg://${DB_USER}:<${SECRET_DB_PASSWORD}>@${DB_HOST}:5432/${DB_NAME}?sslmode=${DB_SSLMODE}"
    else
      printf '' | add_secret_value "$SECRET_DB_URL" "postgresql+psycopg://${DB_USER}:<${SECRET_DB_PASSWORD}>@${DB_HOST}:5432/${DB_NAME}?sslmode=${DB_SSLMODE}"
    fi
  fi
fi

# ---- 7. IAM (least privilege) ---------------------------------------------------------------------
if want iam; then
  step iam
  # No roles/cloudsql.client: both connect over private IP with a password (direct TCP, no Cloud SQL
  # connector / Auth Proxy / IAM DB auth), which needs no Cloud SQL IAM permission at all.
  run gcloud storage buckets add-iam-policy-binding "gs://${BUCKET}" --member "serviceAccount:${SERVICE_SA}" \
    --role roles/storage.objectAdmin
  service_secrets=("$SECRET_CLAUDE" "$SECRET_ZER0" "$SECRET_SESSION" "$SECRET_DB_URL")
  [ "$B3" -eq 1 ] && service_secrets+=("$SECRET_GITHUB" "$SECRET_MCP")
  for s in "${service_secrets[@]}"; do
    run gcloud secrets add-iam-policy-binding "$s" --member "serviceAccount:${SERVICE_SA}" \
      --role roles/secretmanager.secretAccessor --project "$PROJECT"
  done
  if [ "$B3" -eq 1 ]; then
    # Tenant Claude logins: the service reads them, adds a version on save and disables old ones.
    while IFS= read -r s; do
      for role in roles/secretmanager.secretAccessor roles/secretmanager.secretVersionAdder \
                  roles/secretmanager.secretVersionManager; do
        run gcloud secrets add-iam-policy-binding "$s" --member "serviceAccount:${SERVICE_SA}" \
          --role "$role" --project "$PROJECT"
      done
    done < <(tenant_secrets)
    # V4 signed URLs for the worker's storage grants: code0-run signs as itself through the IAM
    # Credentials signBlob API (no key file) — TokenCreator on ITSELF only.
    run gcloud iam service-accounts add-iam-policy-binding "$SERVICE_SA" --member "serviceAccount:${SERVICE_SA}" \
      --role roles/iam.serviceAccountTokenCreator --project "$PROJECT"
    # B3: the job SA keeps no role at all (the build session can use it via the metadata server).
    # Removals are idempotent: a binding that is already gone is fine.
    run_removal gcloud storage buckets remove-iam-policy-binding "gs://${BUCKET}" \
      --member "serviceAccount:${JOB_SA}" --role roles/storage.objectAdmin
    for s in "$SECRET_CLAUDE" "$SECRET_DB_URL"; do
      run_removal gcloud secrets remove-iam-policy-binding "$s" --member "serviceAccount:${JOB_SA}" \
        --role roles/secretmanager.secretAccessor --project "$PROJECT"
    done
  else
    # Phase 2 (B3=0): the job SA reads the bucket and the two secrets the worker mounts.
    run gcloud storage buckets add-iam-policy-binding "gs://${BUCKET}" --member "serviceAccount:${JOB_SA}" \
      --role roles/storage.objectAdmin
    for s in "$SECRET_CLAUDE" "$SECRET_DB_URL"; do
      run gcloud secrets add-iam-policy-binding "$s" --member "serviceAccount:${JOB_SA}" \
        --role roles/secretmanager.secretAccessor --project "$PROJECT"
    done
  fi
  # The service starts job executions as the job's SA → it must be able to act as that SA.
  run gcloud iam service-accounts add-iam-policy-binding "$JOB_SA" --member "serviceAccount:${SERVICE_SA}" \
    --role roles/iam.serviceAccountUser --project "$PROJECT"
  # run/get/cancel executions of the worker job only (granted on the job resource in step "job").
fi

# ---- 8. image (Cloud Build; no local Docker) ------------------------------------------------------
if want image; then
  step image
  if [ "$APPLY" -eq 1 ] && [ -n "$(git status --porcelain --untracked-files=no 2>/dev/null)" ]; then
    note "warning: the working tree has uncommitted changes; they are built into ${IMAGE}"
  fi
  run gcloud builds submit --project "$PROJECT" --region "$REGION" --config deploy/cloudbuild.yaml \
    --substitutions "_IMAGE=${IMAGE}" .
fi

# HUMAN STEP (a) gate: Cloud Run refuses a --set-secrets reference to a secret without a version.
require_claude_token() {
  if [ "$APPLY" -eq 1 ] && ! secret_has_version "$SECRET_CLAUDE"; then
    echo "ERROR: ${SECRET_CLAUDE} has no value. HUMAN STEP (a): run 'claude setup-token', then" >&2
    echo "  printf %s \"\$TOKEN\" | gcloud secrets versions add ${SECRET_CLAUDE} --project ${PROJECT} --data-file=-" >&2
    echo "and re-run: deploy/deploy.sh --apply --only job,service,verify" >&2
    exit 1
  fi
}

# ---- 9. migrations: a one-off Cloud Run Job running `alembic upgrade head` -------------------------
if want migrate; then
  step migrate
  # Runs as code0-run under B3 (only the service SA may read the DB URL); needs the VPC for Cloud SQL.
  run gcloud run jobs deploy "$MIGRATE_JOB" --image "$IMAGE" --project "$PROJECT" --region "$REGION" \
    --service-account "$MIGRATE_SA" --command alembic --args upgrade,head \
    --tasks 1 --max-retries 0 --task-timeout 600s --cpu 1 --memory 1Gi \
    "${VPC_FLAGS[@]}" --set-env-vars "CODE0_ENV=production" --set-secrets "$MIGRATE_SECRETS"
  run gcloud run jobs execute "$MIGRATE_JOB" --project "$PROJECT" --region "$REGION" --wait
fi

# ---- 10. the build worker job ---------------------------------------------------------------------
if want job; then
  step job
  [ "$B3" -eq 1 ] || require_claude_token
  # No args on the job itself: every execution gets `worker run <build_id>` from CloudRunJobRunner.
  # B3: no secrets (--clear-secrets), no VPC (--clear-network), env without bucket/DB/Zer0 settings.
  run gcloud run jobs deploy "$JOB" --image "$IMAGE" --project "$PROJECT" --region "$REGION" \
    --service-account "$JOB_SA" --tasks 1 --max-retries 0 --task-timeout "$JOB_TASK_TIMEOUT" \
    --cpu "$JOB_CPU" --memory "$JOB_MEMORY" --execution-environment gen2 \
    "${JOB_NETWORK_FLAGS[@]}" --set-env-vars "$JOB_ENV_FLAG" "${JOB_SECRET_FLAGS[@]}"
  # The service may run (with arg overrides) and cancel executions of this job only…
  run gcloud run jobs add-iam-policy-binding "$JOB" --project "$PROJECT" --region "$REGION" \
    --member "serviceAccount:${SERVICE_SA}" --role roles/run.jobsExecutorWithOverrides
  # …and read them (run.executions.get — jobsExecutorWithOverrides lacks it; without it
  # CloudRunJobRunner.is_alive is PermissionDenied and dead executions are only caught by heartbeat).
  run gcloud run jobs add-iam-policy-binding "$JOB" --project "$PROJECT" --region "$REGION" \
    --member "serviceAccount:${SERVICE_SA}" --role roles/run.viewer
fi

# demos_service_ready: APPLY only — code0-demos exists and DEMOS_URL is one of its URLs. The code0
# service links every demo there (and refuses to start without CODE0_DEMOS_URL), so a missing or
# mismatched demos service must stop the deploy before the service is switched over.
demos_service_ready() {
  local urls
  urls="$(gcloud run services describe "$DEMOS_SERVICE" --project "$PROJECT" --region "$REGION" \
          --format='value(status.url,metadata.annotations."run.googleapis.com/urls")' 2>/dev/null)" || {
    echo "ERROR: the ${DEMOS_SERVICE} service does not exist (or cannot be read): deploy it first:" >&2
    echo "  deploy/deploy.sh --apply --only demos" >&2
    return 1
  }
  case "$urls" in
    *"$DEMOS_URL"*) note "${DEMOS_SERVICE} URL ok: ${DEMOS_URL}" ;;
    *) echo "ERROR: ${DEMOS_URL} is not among ${DEMOS_SERVICE}'s URLs (${urls}); set DEMOS_URL and re-run" >&2
       return 1 ;;
  esac
}

# iso_epoch TIME: an RFC 3339 UTC time (gcloud's lastAttemptTime) → epoch seconds, with GNU or BSD date.
# Fails on anything else (the caller then warns).
iso_epoch() {
  local t="$1"
  t="${t%Z}"; t="${t%+00:00}"; t="${t%%.*}"
  [[ "$t" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}$ ]] || return 1
  date -u -d "${t/T/ } UTC" +%s 2>/dev/null || date -u -j -f '%Y-%m-%dT%H:%M:%S' "$t" +%s 2>/dev/null
}

# tick_health RC OUT: 5E, warn only — the tick job's last attempt (`value(status.code,lastAttemptTime)`).
# A non-zero status.code, or a lastAttemptTime missing or older than 5 min, prints `WARN tick: …`; the
# exit code is never changed (right after the first `scheduler` apply no attempt exists yet).
tick_health() {
  local rc="$1" out="$2" code="" last="" w last_s now_s
  if [ "$rc" -ne 0 ]; then
    note "WARN tick: could not read ${SCHEDULER_JOB}'s last attempt (exit ${rc})"
    return 0
  fi
  for w in $out; do
    if [[ "$w" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}T ]]; then last="$w"
    elif [[ "$w" =~ ^-?[0-9]+$ ]]; then code="$w"
    fi
  done
  if [ -n "$code" ] && [ "$code" != 0 ]; then
    note "WARN tick: ${SCHEDULER_JOB}'s last attempt failed (status.code ${code}) — see its Cloud Scheduler logs"
  fi
  if [ -z "$last" ]; then
    note "WARN tick: ${SCHEDULER_JOB} has no attempt yet (lastAttemptTime missing)"
    return 0
  fi
  if ! last_s="$(iso_epoch "$last")"; then
    note "WARN tick: ${SCHEDULER_JOB}'s lastAttemptTime '${last}' is unreadable"
    return 0
  fi
  now_s="$(date -u +%s)"
  if [ $((now_s - last_s)) -gt 300 ]; then
    note "WARN tick: ${SCHEDULER_JOB}'s last attempt (${last}) is older than 5 min"
  elif [ -z "$code" ] || [ "$code" = 0 ]; then
    note "ok: ${SCHEDULER_JOB} last attempted ${last}"
  fi
  return 0
}

# demos_member_check POLICY: 5E, fail closed — `serviceAccount:code0-demos@…` must be a member of no
# binding in `gcloud POLICY` (a resource-level IAM policy). Unreadable → a failure, never an "ok".
demos_member_check() {
  local pol="$1" policy_json policy_rc=0
  # shellcheck disable=SC2086  # $pol is a fixed, space-separated gcloud subcommand
  policy_json="$(gcloud $pol --project "$PROJECT" --format=json)" || policy_rc=$?
  if [ "$policy_rc" -ne 0 ]; then
    echo "ERROR: could not read the IAM policy (exit ${policy_rc}): gcloud ${pol} --project ${PROJECT}" >&2
    note "FAILED: unverified — gcloud ${pol} did not answer"; verify_failed=1
  elif printf '%s\n' "$policy_json" | grep -q "serviceAccount:${DEMOS_SA}"; then
    echo "ERROR: ${DEMOS_SA} must be a member of no binding, but is in: gcloud ${pol}" >&2
    note "FAILED: ${DEMOS_SA_NAME} is a member in: gcloud ${pol} — remove that binding"; verify_failed=1
  else
    note "ok: no ${DEMOS_SA_NAME} member in: gcloud ${pol}"
  fi
}

# verify_phase5: the Phase 5 read-only checks (spec/architecture.md → "Phase 5 deploy plan"). Same rule
# as B3: a check that cannot be read is a failure, never an "ok". Sets verify_failed=1 on any failure:
# code0-demos holds a project role, has a secret or a VPC, does not answer /health; the code0 service's
# /apps/<id>/ is not a 307 to the demos origin; the tick job is not ENABLED. 5E adds: the demos origin's
# /apps/<id>/ is not the 404 "no demo" page (503 = code0 refused the demos token); code0-demos is a member
# of the code0-run / code0-worker SA, bucket or any code0-* secret policy (or one cannot be read); and,
# warn only, the tick's last attempt failed or is missing/older than 5 min.
verify_phase5() {
  local probe="${SERVICE_URL}/apps/b_aaaaaaaaaa/" out rc
  local demos_probe="${DEMOS_URL}/apps/b_aaaaaaaaaa/" body_file name
  local pols=("iam service-accounts get-iam-policy ${SERVICE_SA}" "iam service-accounts get-iam-policy ${JOB_SA}"
              "storage buckets get-iam-policy gs://${BUCKET}")
  if [ "$APPLY" -eq 0 ]; then
    printf "gcloud run services describe %s --project %s --region %s --format='value(status.url)'\n" \
      "$DEMOS_SERVICE" "$PROJECT" "$REGION"
    printf 'curl -fsS %s/health\n' "$DEMOS_URL"
    printf '%s\n' "curl -sS -o /dev/null -w '%{http_code} %{redirect_url}\\n' ${probe}   # 307 → the demos origin"
    printf "gcloud projects get-iam-policy %s --flatten='bindings[].members' --filter='bindings.members:serviceAccount:%s' --format='value(bindings.role)'   # must print nothing\n" \
      "$PROJECT" "$DEMOS_SA"
    printf 'gcloud run services describe %s --project %s --region %s --format=json   # must show no secret env, no vpc-access annotation\n' \
      "$DEMOS_SERVICE" "$PROJECT" "$REGION"
    printf "gcloud scheduler jobs describe %s --project %s --location %s --format='value(state)'   # ENABLED\n" \
      "$SCHEDULER_JOB" "$PROJECT" "$REGION"
    note "5E additions (read-only):"
    printf '%s\n' "curl -sS -o /tmp/code0_demos_probe.html -w '%{http_code}\\n' ${demos_probe}   # 404 \"no demo\" page; 503 \"Demos are unavailable\" = code0 refused the demos token"
    printf "gcloud scheduler jobs describe %s --project %s --location %s --format='value(status.code,lastAttemptTime)'   # warn only\n" \
      "$SCHEDULER_JOB" "$PROJECT" "$REGION"
    for name in "${pols[@]}"; do
      printf 'gcloud %s --project %s --format=json   # no %s member\n' "$name" "$PROJECT" "$DEMOS_SA_NAME"
    done
    printf "gcloud secrets list --project %s --filter='name~/secrets/code0-' --format='value(name)'   # then, for every name:\n" \
      "$PROJECT"
    printf 'gcloud secrets get-iam-policy <name> --project %s --format=json   # no %s member\n' \
      "$PROJECT" "$DEMOS_SA_NAME"
    return 0
  fi
  demos_service_ready || verify_failed=1
  if curl -fsS --max-time 60 "${DEMOS_URL}/health"; then
    echo; note "ok: ${DEMOS_SERVICE} /health answered"
  else
    note "FAILED: ${DEMOS_URL}/health did not answer"; verify_failed=1
  fi
  rc=0
  out="$(curl -sS --max-time 60 -o /dev/null -w '%{http_code} %{redirect_url}' "$probe")" || rc=$?
  case "$rc:$out" in
    "0:307 ${DEMOS_URL}/apps/b_aaaaaaaaaa/") note "ok: ${probe} → 307 ${DEMOS_URL}/apps/b_aaaaaaaaaa/" ;;
    *) note "FAILED: ${probe} answered '${out}' (curl exit ${rc}), not 307 → ${DEMOS_URL}"; verify_failed=1 ;;
  esac
  # code0-demos must hold NO project role (B2: generated code runs under it).
  rc=0
  out="$(gcloud projects get-iam-policy "$PROJECT" --flatten='bindings[].members' \
          --filter="bindings.members:serviceAccount:${DEMOS_SA}" --format='value(bindings.role)')" || rc=$?
  if [ "$rc" -ne 0 ]; then
    echo "ERROR: could not read the project IAM policy (exit ${rc}): gcloud projects get-iam-policy ${PROJECT}" >&2
    note "FAILED: unverified — the roles of ${DEMOS_SA}"; verify_failed=1
  elif [ -n "$out" ]; then
    echo "ERROR: ${DEMOS_SA} must hold no role, but has: $(printf '%s' "$out" | tr '\n' ' ')" >&2
    note "FAILED: ${DEMOS_SA_NAME} has project roles — remove them (gcloud projects remove-iam-policy-binding)"
    verify_failed=1
  else
    note "ok: ${DEMOS_SA_NAME} holds no project role"
  fi
  rc=0
  out="$(gcloud run services describe "$DEMOS_SERVICE" --project "$PROJECT" --region "$REGION" --format=json)" || rc=$?
  if [ "$rc" -ne 0 ]; then
    note "FAILED: unverified — gcloud run services describe ${DEMOS_SERVICE} did not answer"; verify_failed=1
  elif printf '%s\n' "$out" | grep -Eq 'secretKeyRef|"secretName"|run\.googleapis\.com/(vpc-access|network-interfaces)'; then
    note "FAILED: ${DEMOS_SERVICE} has a secret or a VPC setting — re-run --only demos"; verify_failed=1
  else
    note "ok: ${DEMOS_SERVICE} has no secret and no VPC"
  fi
  rc=0
  out="$(gcloud scheduler jobs describe "$SCHEDULER_JOB" --project "$PROJECT" --location "$REGION" \
          --format='value(state)')" || rc=$?
  if [ "$rc" -eq 0 ] && [ "$out" = "ENABLED" ]; then
    note "ok: ${SCHEDULER_JOB} is ENABLED"
  else
    note "FAILED: ${SCHEDULER_JOB} state '${out}' (exit ${rc}), expected ENABLED"; verify_failed=1
  fi
  # 5E: demos → code0 end to end. A valid id that never exists makes code0-demos mint its ID token and
  # ask code0: the 404 "no demo" page proves code0 accepted it; 503 "Demos are unavailable" is a 401.
  body_file="$(mktemp)"
  rc=0
  out="$(curl -sS --max-time 60 -o "$body_file" -w '%{http_code}' "$demos_probe")" || rc=$?
  if [ "$rc" -eq 0 ] && [ "$out" = "404" ] && grep -q "No demo for this build" "$body_file"; then
    note "ok: ${demos_probe} → 404 \"no demo\" (code0 accepted the demos token)"
  elif [ "$rc" -eq 0 ] && [ "$out" = "503" ]; then
    note "FAILED: ${demos_probe} answered 503 \"Demos are unavailable\" — code0 refused the demos token (stripped signature? CODE0_DEMOS_SA_EMAIL or the audience?)"
    verify_failed=1
  else
    note "FAILED: ${demos_probe} answered '${out}' (curl exit ${rc}), not the 404 \"no demo\" page"
    verify_failed=1
  fi
  rm -f "$body_file"
  # 5E: the tick's last attempt (warn only; never `gcloud scheduler jobs run` — that is a write).
  rc=0
  out="$(gcloud scheduler jobs describe "$SCHEDULER_JOB" --project "$PROJECT" --location "$REGION" \
          --format='value(status.code,lastAttemptTime)')" || rc=$?
  tick_health "$rc" "$out"
  # 5E: no resource-level binding names code0-demos (fail closed).
  rc=0
  out="$(gcloud secrets list --project "$PROJECT" --filter='name~/secrets/code0-' --format='value(name)')" || rc=$?
  if [ "$rc" -ne 0 ]; then
    echo "ERROR: could not list the secrets (exit ${rc}): gcloud secrets list --project ${PROJECT}" >&2
    note "FAILED: unverified — the code0-* secrets' policies (the secret list did not answer)"; verify_failed=1
  elif [ -z "$out" ]; then
    note "FAILED: unverified — gcloud secrets list named no code0-* secret"; verify_failed=1
  else
    for name in $out; do
      pols+=("secrets get-iam-policy ${name##*/}")
    done
  fi
  for name in "${pols[@]}"; do
    demos_member_check "$name"
  done
}

# ---- 11. the demos service (Phase 5, B1/B2): public demos on their own origin ---------------------
if want demos; then
  step demos
  # Same image, `python -m code0 demos`. SA code0-demos has no role; no secrets (--clear-secrets) and
  # no VPC (--clear-network) — generated code runs here, so nothing private may be reachable.
  # --allow-unauthenticated: demos are public links. It asks code0 (/internal/demos/<id>) with its own
  # Google ID token (audience = code0's URL) and downloads the code through a 300 s signed URL.
  run gcloud run deploy "$DEMOS_SERVICE" --image "$IMAGE" --project "$PROJECT" --region "$REGION" \
    --service-account "$DEMOS_SA" --args demos --port 8080 --cpu "$DEMOS_CPU" --memory "$DEMOS_MEMORY" \
    --min-instances 0 --max-instances "$DEMOS_MAX_INSTANCES" --concurrency "$DEMOS_CONCURRENCY" \
    --timeout 3600 --execution-environment gen2 --cpu-boost --allow-unauthenticated \
    --clear-network --clear-secrets --set-env-vars "$DEMOS_ENV_FLAG"
  if [ "$APPLY" -eq 1 ]; then
    demos_service_ready || exit 1
  else
    printf '# then (checked with: gcloud run services describe %s --project %s --region %s): its URL must be %s\n' \
      "$DEMOS_SERVICE" "$PROJECT" "$REGION" "$DEMOS_URL"
  fi
fi

# ---- 12. the web service --------------------------------------------------------------------------
if want service; then
  step service
  require_claude_token
  if [ "$APPLY" -eq 1 ]; then
    demos_service_ready || exit 1
  else
    printf '# requires %s at %s (checked with: gcloud run services describe %s --project %s --region %s)\n' \
      "$DEMOS_SERVICE" "$DEMOS_URL" "$DEMOS_SERVICE" "$PROJECT" "$REGION"
  fi
  svc_secrets="$SERVICE_SECRETS"
  if [ "$B3" -eq 1 ]; then
    if [ "$APPLY" -eq 0 ] || secret_has_version "$SECRET_GITHUB"; then
      svc_secrets="${svc_secrets},CODE0_GITHUB_TOKEN=${SECRET_GITHUB}:latest"
    else
      note "${SECRET_GITHUB} has no value yet: deploying without CODE0_GITHUB_TOKEN (export stays off)."
    fi
  fi
  # --allow-unauthenticated: code0 does its own auth (Zer0 OIDC); /internal/* uses per-build bearer
  # tokens; the worker's finished-nudge and the public /apps/<id>/ demos must reach it without IAM.
  run gcloud run deploy "$SERVICE" --image "$IMAGE" --project "$PROJECT" --region "$REGION" \
    --service-account "$SERVICE_SA" --port 8080 --cpu "$SERVICE_CPU" --memory "$SERVICE_MEMORY" \
    --min-instances 0 --max-instances "$SERVICE_MAX_INSTANCES" --concurrency "$SERVICE_CONCURRENCY" \
    --timeout "$SERVICE_TIMEOUT" --execution-environment gen2 --cpu-boost --allow-unauthenticated \
    "${VPC_FLAGS[@]}" --set-env-vars "$ENV_FLAG" --set-secrets "$svc_secrets"
  # Retire every older revision. A revision with no traffic can keep a live instance whose background
  # loops (intake rounds, dispatch, outbox) still claim work with ITS env and secrets — seen live
  # 2026-12-06: the previous revision's exhausted Claude token failed every other intake round.
  # Only revisions that serve no traffic are deleted, so this never touches the serving one.
  if [ "$APPLY" -eq 1 ]; then
    serving="$(gcloud run services describe "$SERVICE" --project "$PROJECT" --region "$REGION" \
               --format='value(status.latestReadyRevisionName)')"
    gcloud run revisions list --service "$SERVICE" --project "$PROJECT" --region "$REGION" \
        --format='value(metadata.name)' | while read -r rev; do
      [ -n "$rev" ] && [ "$rev" != "$serving" ] || continue
      run gcloud run revisions delete "$rev" --project "$PROJECT" --region "$REGION" --quiet
    done
  else
    printf '# then delete every revision of %s except the serving one (old instances keep running loops)\n' \
      "$SERVICE"
  fi
fi

# ---- 13. the tick (Phase 5, H4): Cloud Scheduler → POST /internal/tick every minute ---------------
if want scheduler; then
  step scheduler
  # The only binding code0-scheduler ever gets: invoker on the code0 service (the service is public
  # today, so code0's own token check is what lets the call in; this keeps it working if it goes private).
  run gcloud run services add-iam-policy-binding "$SERVICE" --project "$PROJECT" --region "$REGION" \
    --member "serviceAccount:${SCHEDULER_SA}" --role roles/run.invoker
  # OIDC token of code0-scheduler, audience = the service URL (= CODE0_INTERNAL_URL); 300 s deadline;
  # no retries — the next minute is the retry.
  tick_flags=(--project "$PROJECT" --location "$REGION" --schedule "$TICK_SCHEDULE" --time-zone Etc/UTC
              --uri "${INTERNAL_URL}/internal/tick" --http-method POST
              --oidc-service-account-email "$SCHEDULER_SA" --oidc-token-audience "$INTERNAL_URL"
              --attempt-deadline 300s --max-retry-attempts 0)
  if exists gcloud scheduler jobs describe "$SCHEDULER_JOB" --project "$PROJECT" --location "$REGION"; then
    run gcloud scheduler jobs update http "$SCHEDULER_JOB" "${tick_flags[@]}"
  else
    run gcloud scheduler jobs create http "$SCHEDULER_JOB" "${tick_flags[@]}"
    [ "$APPLY" -eq 1 ] || note "  (an existing job → the same flags with \`gcloud scheduler jobs update http ${SCHEDULER_JOB}\`)"
  fi
fi

# ---- 14. verify (read-only) -----------------------------------------------------------------------
if want verify; then
  step verify
  verify_failed=0
  if [ "$APPLY" -eq 1 ]; then
    urls="$(gcloud run services describe "$SERVICE" --project "$PROJECT" --region "$REGION" \
            --format='value(status.url,metadata.annotations."run.googleapis.com/urls")' 2>/dev/null || true)"
    case "$urls" in
      *"$SERVICE_URL"*) note "service URL ok: ${SERVICE_URL}" ;;
      *) note "WARNING: ${SERVICE_URL} not among the service's URLs (${urls}); set SERVICE_URL and re-run --only job,service" ;;
    esac
    if curl -fsS --max-time 60 "${SERVICE_URL}/health"; then echo; else note "/health did not answer yet"; fi
  else
    printf "gcloud run services describe %s --project %s --region %s --format='value(status.url)'\n" \
      "$SERVICE" "$PROJECT" "$REGION"
    printf 'curl -fsS %s/health\n' "$SERVICE_URL"
  fi
  verify_phase5
  if [ "$B3" -eq 1 ]; then
    # B3: the job SA must appear in none of these policies. A policy that cannot be read is a failed
    # check (never an "ok"): the step reports it and the script exits non-zero.
    for pol in "storage buckets get-iam-policy gs://${BUCKET}" "secrets get-iam-policy ${SECRET_DB_URL}" \
               "secrets get-iam-policy ${SECRET_CLAUDE}"; do
      if [ "$APPLY" -eq 1 ]; then
        policy_rc=0
        # shellcheck disable=SC2086  # $pol is a fixed, space-separated gcloud subcommand
        policy_json="$(gcloud $pol --project "$PROJECT" --format=json)" || policy_rc=$?
        if [ "$policy_rc" -ne 0 ]; then
          echo "ERROR: could not read the IAM policy (exit ${policy_rc}): gcloud ${pol} --project ${PROJECT}" >&2
          note "FAILED: unverified — gcloud ${pol} did not answer"
          verify_failed=1
        elif printf '%s\n' "$policy_json" | grep -q "serviceAccount:${JOB_SA}"; then
          note "WARNING: ${JOB_SA} still appears in: gcloud ${pol} — re-run --only iam"
          verify_failed=1
        else
          note "ok: no ${JOB_SA_NAME} member in: gcloud ${pol}"
        fi
      else
        printf 'gcloud %s --project %s   # must list no %s member\n' "$pol" "$PROJECT" "$JOB_SA"
      fi
    done
  fi
  if [ "$verify_failed" -eq 1 ]; then
    echo "ERROR: verify: a check did not pass (see above)." >&2
    exit 1
  fi
  note "HUMAN STEP (b): register in Zer0: ZER0_OIDC_CLIENTS += code0=${PUBLIC_URL}/auth/zer0/callback"
  note "  with the client secret from ${SECRET_ZER0} (deploy/README.md → Zer0 client registration)."
fi
