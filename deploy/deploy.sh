#!/usr/bin/env bash
# code0 → Google Cloud: Cloud Run service `code0` + Cloud Run Job `code0-worker` (one image), GCS bucket,
# Secret Manager, Cloud SQL database on the shared `ai-agent-db` instance (private IP, Direct VPC egress).
#
#   deploy/deploy.sh                 # DRY RUN (default): print every gcloud command, run none
#   deploy/deploy.sh --apply         # really do it (idempotent: re-running only updates)
#   deploy/deploy.sh --apply --only image,migrate,job,service    # a subset of steps (a redeploy)
#
# Steps (in order): apis registry bucket accounts secrets database iam image migrate job service verify
# Human-only steps (the script never does them; see deploy/README.md):
#   (a) the Claude token:  printf %s "$TOKEN" | gcloud secrets versions add code0-claude-oauth-token --data-file=-
#   (b) register code0 as an OIDC client in Zer0 (redirect <PUBLIC_URL>/auth/zer0/callback).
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
SERVICE_CONCURRENCY="${SERVICE_CONCURRENCY:-80}"
SERVICE_TIMEOUT="${SERVICE_TIMEOUT:-3600}"           # SSE streams
JOB_CPU="${JOB_CPU:-2}"
JOB_MEMORY="${JOB_MEMORY:-4Gi}"
JOB_TASK_TIMEOUT="${JOB_TASK_TIMEOUT:-86400s}"       # 24 h: 6 h active cap + usage-limit pauses
IMAGE_TAG="${IMAGE_TAG:-$(git rev-parse --short=12 HEAD 2>/dev/null || echo manual)}"

SERVICE_SA="${SERVICE_SA_NAME}@${PROJECT}.iam.gserviceaccount.com"
JOB_SA="${JOB_SA_NAME}@${PROJECT}.iam.gserviceaccount.com"
IMAGE="${REGION}-docker.pkg.dev/${PROJECT}/${AR_REPO}/${IMAGE_NAME}:${IMAGE_TAG}"

SECRET_CLAUDE="code0-claude-oauth-token"     # HUMAN adds the value (claude setup-token)
SECRET_ZER0="code0-zer0-client-secret"       # generated here; the same value is registered in Zer0
SECRET_SESSION="code0-session-secret"        # generated here
SECRET_DB_PASSWORD="code0-db-password"       # generated here; the Cloud SQL user's password
SECRET_DB_URL="code0-database-url"           # composed here from the password (CODE0_DATABASE_URL)

ALL_STEPS="apis registry bucket accounts secrets database iam image migrate job service verify"

# ---- args -----------------------------------------------------------------------------------------
APPLY=0
ONLY=""
usage() {
  sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'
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
  "CODE0_JOB_TIMEOUT_S=86400"
  "CODE0_PUBLIC_URL=${PUBLIC_URL}"
  "CODE0_INTERNAL_URL=${INTERNAL_URL}"
  "CODE0_ZER0_ISSUER=${ZER0_ISSUER}"
  "CODE0_ZER0_CLIENT_ID=${ZER0_CLIENT_ID}"
  "CODE0_ZER0_TENANT=${ZER0_TENANT}"
  "CODE0_LOG_LEVEL=INFO"
)
ENV_FLAG="$(join_by , "${COMMON_ENV[@]}")"
SERVICE_SECRETS="CLAUDE_CODE_OAUTH_TOKEN=${SECRET_CLAUDE}:latest,CODE0_ZER0_CLIENT_SECRET=${SECRET_ZER0}:latest,CODE0_SESSION_SECRET=${SECRET_SESSION}:latest,CODE0_DATABASE_URL=${SECRET_DB_URL}:latest"
# The worker and the migrate job never sign cookies → no CODE0_SESSION_SECRET (code0.config process role).
# The build session runs inside the worker container, so every secret here is reachable by it
# (spec/architecture.md → Security → What a Cloud Run build session can reach).
JOB_SECRETS="CLAUDE_CODE_OAUTH_TOKEN=${SECRET_CLAUDE}:latest,CODE0_DATABASE_URL=${SECRET_DB_URL}:latest"
MIGRATE_SECRETS="CODE0_DATABASE_URL=${SECRET_DB_URL}:latest"
VPC_FLAGS=(--network "$NETWORK" --subnet "$SUBNET" --vpc-egress private-ranges-only)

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
    compute.googleapis.com --project "$PROJECT"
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
fi

# ---- 5. secrets (values never printed) ------------------------------------------------------------
if want secrets; then
  step secrets
  for s in "$SECRET_CLAUDE" "$SECRET_ZER0" "$SECRET_SESSION" "$SECRET_DB_PASSWORD" "$SECRET_DB_URL"; do
    if ! exists gcloud secrets describe "$s" --project "$PROJECT"; then
      run gcloud secrets create "$s" --replication-policy automatic --project "$PROJECT"
    fi
  done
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
    random_hex 24 | add_secret_value "$SECRET_DB_PASSWORD" "generated: 24 random bytes, hex"
  fi
  if ! secret_has_version "$SECRET_CLAUDE"; then
    note "HUMAN STEP (a): ${SECRET_CLAUDE} has no value yet. The owner runs 'claude setup-token' locally, then:"
    note "  printf %s \"\$TOKEN\" | gcloud secrets versions add ${SECRET_CLAUDE} --project ${PROJECT} --data-file=-"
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
  for sa in "$SERVICE_SA" "$JOB_SA"; do
    run gcloud storage buckets add-iam-policy-binding "gs://${BUCKET}" --member "serviceAccount:${sa}" \
      --role roles/storage.objectAdmin
  done
  for s in "$SECRET_CLAUDE" "$SECRET_ZER0" "$SECRET_SESSION" "$SECRET_DB_URL"; do
    run gcloud secrets add-iam-policy-binding "$s" --member "serviceAccount:${SERVICE_SA}" \
      --role roles/secretmanager.secretAccessor --project "$PROJECT"
  done
  # The job SA (the build session can use it via the metadata server): only what the worker needs.
  for s in "$SECRET_CLAUDE" "$SECRET_DB_URL"; do
    run gcloud secrets add-iam-policy-binding "$s" --member "serviceAccount:${JOB_SA}" \
      --role roles/secretmanager.secretAccessor --project "$PROJECT"
  done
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
  run gcloud run jobs deploy "$MIGRATE_JOB" --image "$IMAGE" --project "$PROJECT" --region "$REGION" \
    --service-account "$JOB_SA" --command alembic --args upgrade,head \
    --tasks 1 --max-retries 0 --task-timeout 600s --cpu 1 --memory 1Gi \
    "${VPC_FLAGS[@]}" --set-env-vars "CODE0_ENV=production" --set-secrets "$MIGRATE_SECRETS"
  run gcloud run jobs execute "$MIGRATE_JOB" --project "$PROJECT" --region "$REGION" --wait
fi

# ---- 10. the build worker job ---------------------------------------------------------------------
if want job; then
  step job
  require_claude_token
  # No args on the job itself: every execution gets `worker run <build_id>` from CloudRunJobRunner.
  run gcloud run jobs deploy "$JOB" --image "$IMAGE" --project "$PROJECT" --region "$REGION" \
    --service-account "$JOB_SA" --tasks 1 --max-retries 0 --task-timeout "$JOB_TASK_TIMEOUT" \
    --cpu "$JOB_CPU" --memory "$JOB_MEMORY" --execution-environment gen2 \
    "${VPC_FLAGS[@]}" --set-env-vars "$ENV_FLAG" --set-secrets "$JOB_SECRETS"
  # The service may run (with arg overrides) and cancel executions of this job only…
  run gcloud run jobs add-iam-policy-binding "$JOB" --project "$PROJECT" --region "$REGION" \
    --member "serviceAccount:${SERVICE_SA}" --role roles/run.jobsExecutorWithOverrides
  # …and read them (run.executions.get — jobsExecutorWithOverrides lacks it; without it
  # CloudRunJobRunner.is_alive is PermissionDenied and dead executions are only caught by heartbeat).
  run gcloud run jobs add-iam-policy-binding "$JOB" --project "$PROJECT" --region "$REGION" \
    --member "serviceAccount:${SERVICE_SA}" --role roles/run.viewer
fi

# ---- 11. the web service --------------------------------------------------------------------------
if want service; then
  step service
  require_claude_token
  # --allow-unauthenticated: code0 does its own auth (Zer0 OIDC); /internal/* uses per-build bearer
  # tokens; the worker's finished-nudge and the public /apps/<id>/ demos must reach it without IAM.
  run gcloud run deploy "$SERVICE" --image "$IMAGE" --project "$PROJECT" --region "$REGION" \
    --service-account "$SERVICE_SA" --port 8080 --cpu "$SERVICE_CPU" --memory "$SERVICE_MEMORY" \
    --min-instances 0 --max-instances "$SERVICE_MAX_INSTANCES" --concurrency "$SERVICE_CONCURRENCY" \
    --timeout "$SERVICE_TIMEOUT" --execution-environment gen2 --cpu-boost --allow-unauthenticated \
    "${VPC_FLAGS[@]}" --set-env-vars "$ENV_FLAG" --set-secrets "$SERVICE_SECRETS"
fi

# ---- 12. verify (read-only) -----------------------------------------------------------------------
if want verify; then
  step verify
  if [ "$APPLY" -eq 1 ]; then
    urls="$(gcloud run services describe "$SERVICE" --project "$PROJECT" --region "$REGION" \
            --format='value(status.url,metadata.annotations."run.googleapis.com/urls")' 2>/dev/null || true)"
    case "$urls" in
      *"$SERVICE_URL"*) note "service URL ok: ${SERVICE_URL}" ;;
      *) note "WARNING: ${SERVICE_URL} not among the service's URLs (${urls}); set SERVICE_URL and re-run --only job,service" ;;
    esac
    if curl -fsS --max-time 60 "${SERVICE_URL}/healthz"; then echo; else note "healthz did not answer yet"; fi
  else
    printf 'gcloud run services describe %s --project %s --region %s --format=value(status.url)\n' \
      "$SERVICE" "$PROJECT" "$REGION"
    printf 'curl -fsS %s/healthz\n' "$SERVICE_URL"
  fi
  note "HUMAN STEP (b): register in Zer0: ZER0_OIDC_CLIENTS += code0=${PUBLIC_URL}/auth/zer0/callback"
  note "  with the client secret from ${SECRET_ZER0} (deploy/README.md → Zer0 client registration)."
fi
