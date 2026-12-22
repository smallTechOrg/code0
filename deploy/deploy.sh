#!/usr/bin/env bash
# code0 -> Google Cloud: builds the image and rolls it out (Round 2 R1). Everything else is owned by
# smallTechOrg/infra (gcp/ai-agent-boilerplate0/product_code0.tf): the services code0 and code0-demos, the
# jobs code0-worker and code0-migrate, the bucket, the Artifact Registry repo, the service accounts, every
# IAM binding, the secret containers, the Cloud Scheduler job code0-tick and the domain mapping for
# https://code0.smalltech.in. This script only ever UPDATES a revision (image, env, secrets, resources).
#
#   deploy/deploy.sh                 # DRY RUN (default): print every command, run none (0 gcloud calls)
#   deploy/deploy.sh --apply         # really do it (re-running only updates)
#   deploy/deploy.sh --apply --only image,migrate,job,demos,service    # a subset of steps (a redeploy)
#
# Steps: image migrate job demos service verify
# Human-only steps (the script never does them and handles no secret value; see deploy/README.md):
#   (a) the Claude token: add a version to the secret code0-claude-oauth-token (claude setup-token).
#   (b) the Zer0 OIDC client `code0` lists <PUBLIC_URL>/auth/zer0/callback (already registered).
#   (c) the GitHub export token -> code0-github-token; tenant Claude logins from /settings.
# Rollback to an older image: IMAGE_TAG=<old> deploy/deploy.sh --apply --only job,demos,service
# (a pre-Phase-5 image also needs JOB_TIMEOUT_S=86400). PUBLIC_URL=<run.app URL> with --only service makes
# the run.app URL canonical again.
# Every name below can be overridden from the environment, e.g. `PROJECT=x REGION=y deploy/deploy.sh`.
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
NETWORK="${NETWORK:-default}"                        # ai-agent-db privateNetwork
SUBNET="${SUBNET:-default}"                          # us-central1 10.128.0.0/20 (Direct VPC egress)
ZER0_ISSUER="${ZER0_ISSUER:-https://zer0.smalltech.in}"
ZER0_CLIENT_ID="${ZER0_CLIENT_ID:-code0}"
ZER0_TENANT="${ZER0_TENANT:-smalltech}"
# Cloud Run's deterministic URL (https://<service>-<project-number>.<region>.run.app) stays the service's
# own address: the worker, the ask bridge, Cloud Scheduler and the demos service keep using it
# (CODE0_INTERNAL_URL). The custom domain is the canonical host for pages (CODE0_PUBLIC_URL).
SERVICE_URL="${SERVICE_URL:-https://${SERVICE}-${PROJECT_NUMBER}.${REGION}.run.app}"
PUBLIC_URL="${PUBLIC_URL:-https://code0.smalltech.in}"
INTERNAL_URL="${INTERNAL_URL:-$SERVICE_URL}"
PUBLIC_HOST="${PUBLIC_URL#*://}"
PUBLIC_HOST="${PUBLIC_HOST%%/*}"
SERVICE_CPU="${SERVICE_CPU:-1}"
SERVICE_MEMORY="${SERVICE_MEMORY:-2Gi}"
SERVICE_MAX_INSTANCES="${SERVICE_MAX_INSTANCES:-1}"  # one instance: the SSE caps and the per-process tick lock assume one
SERVICE_CONCURRENCY="${SERVICE_CONCURRENCY:-250}"   # Phase 5 (M5): SSE streams are capped in-app (150)
SERVICE_TIMEOUT="${SERVICE_TIMEOUT:-3600}"           # SSE streams
JOB_CPU="${JOB_CPU:-2}"
JOB_MEMORY="${JOB_MEMORY:-8Gi}"   # Cloud Run files live in RAM: repo + venv + caches + CLI + tests (b_5h4auxu2uz OOM at 4Gi)
# Phase 5 (H3): from 5F on, a usage-limit pause checkpoints and exits, so one execution needs only the
# 6 h active cap + 30 min (CODE0_BUILD_MAX_HOURS x 3600 + 1800). Before 5F a pause still sleeps inside the
# execution, so the job and service steps are applied only from an image that contains 5F.
# Rollback to a pre-Phase-5 image: JOB_TIMEOUT_S=86400.
JOB_TIMEOUT_S="${JOB_TIMEOUT_S:-23400}"
JOB_TASK_TIMEOUT="${JOB_TASK_TIMEOUT:-${JOB_TIMEOUT_S}s}"
IMAGE_TAG="${IMAGE_TAG:-$(git rev-parse --short=12 HEAD 2>/dev/null || echo manual)}"
# The demos service (Phase 5): created by Terraform with a placeholder image under SA code0-demos (no role
# anywhere); its image, args, env, concurrency and resources are set here. No secrets, no VPC.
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

SERVICE_SA="${SERVICE_SA_NAME}@${PROJECT}.iam.gserviceaccount.com"
JOB_SA="${JOB_SA_NAME}@${PROJECT}.iam.gserviceaccount.com"
DEMOS_SA="${DEMOS_SA_NAME}@${PROJECT}.iam.gserviceaccount.com"
SCHEDULER_SA="${SCHEDULER_SA_NAME}@${PROJECT}.iam.gserviceaccount.com"
IMAGE="${REGION}-docker.pkg.dev/${PROJECT}/${AR_REPO}/${IMAGE_NAME}:${IMAGE_TAG}"

# Secret NAMES only (the containers are Terraform's, the values are humans'): mounted by reference.
SECRET_CLAUDE="code0-claude-oauth-token"
SECRET_ZER0="code0-zer0-client-secret"
SECRET_SESSION="code0-session-secret"
SECRET_DB_URL="code0-database-url"           # CODE0_DATABASE_URL
SECRET_GITHUB="code0-github-token"           # service only; mounted once it has a version
SECRET_MCP="code0-mcp-token"                 # the bearer Zer0 sends to /mcp

ALL_STEPS="image migrate job demos service verify"
REMOVED_STEPS="apis registry bucket accounts secrets database iam scheduler"
INFRA_TF="gcp/ai-agent-boilerplate0/product_code0.tf"

# ---- args -----------------------------------------------------------------------------------------
APPLY=0
ONLY=""
usage() {
  sed -n '2,19p' "$0" | sed 's/^# \{0,1\}//'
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
    case " $REMOVED_STEPS " in
      *" $s "*) echo "step $s is owned by smallTechOrg/infra (product_code0.tf); deploy.sh only rolls out images" >&2
                exit 2 ;;
    esac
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

# run CMD...: dry-run prints it; --apply runs it.
run() {
  if [ "$APPLY" -eq 1 ]; then
    printf '+ %s\n' "$(quote_cmd "$@")"
    "$@"
  else
    printf '%s\n' "$(quote_cmd "$@")"
  fi
}

# require_target KIND NAME: every rollout is an `update`, never a create. --apply first checks (read-only
# describe) that the target exists, else exits 1 pointing at Terraform. Dry run prints the check only.
require_target() {
  local kind="$1" name="$2"
  if [ "$APPLY" -eq 1 ]; then
    if ! gcloud run "$kind" describe "$name" --project "$PROJECT" --region "$REGION" >/dev/null 2>&1; then
      echo "ERROR: ${name} does not exist — it is created by smallTechOrg/infra (${INFRA_TF}); merge that PR first" >&2
      exit 1
    fi
  else
    printf '# requires %s (checked with: gcloud run %s describe %s --project %s --region %s)\n' \
      "$name" "$kind" "$name" "$PROJECT" "$REGION"
  fi
}

# secret_has_version NAME: true if the secret has an enabled version (dry-run: false). Read-only: Cloud Run
# refuses a reference to a secret without one. No secret value is ever read.
secret_has_version() {
  [ "$APPLY" -eq 1 ] || return 1
  [ -n "$(gcloud secrets versions list "$1" --project "$PROJECT" --filter='state:ENABLED' --limit 1 \
          --format='value(name)' 2>/dev/null)" ]
}

join_by() { local IFS="$1"; shift; printf '%s' "$*"; }

# ---- runtime configuration (no secrets in plain env; CODE0_DEV_LOGIN never set) -------------------
# The service: CODE0_PUBLIC_URL is the canonical host (the custom domain); CODE0_INTERNAL_URL stays the
# run.app URL. Every demo link points at the demos origin (the service refuses to start in production
# without it); only the demos and scheduler SAs' Google ID tokens may call /internal/demos/* and
# /internal/tick. The service signs the worker's storage URLs as itself (IAM signBlob) and keeps the tenant
# Claude logins in Secret Manager.
SERVICE_ENV=(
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
  "CODE0_NOTIFIER=zer0"   # DMs in Slack via Zer0 POST /api/agents/notify (plans to approve, results)
  "CODE0_LOG_LEVEL=INFO"
  "CODE0_DEMOS_URL=${DEMOS_URL}" "CODE0_DEMOS_SA_EMAIL=${DEMOS_SA}"
  "CODE0_SCHEDULER_SA_EMAIL=${SCHEDULER_SA}"
  "CODE0_CREDENTIALS_STORE=secretmanager" "CODE0_SERVICE_ACCOUNT_EMAIL=${SERVICE_SA}"
)
# The demos service: nothing secret, nothing private — only what it needs to find code0 and run demos.
DEMOS_ENV=("CODE0_ENV=production" "CODE0_INTERNAL_URL=${INTERNAL_URL}" "CODE0_DEMOS_URL=${DEMOS_URL}"
           "CODE0_DEMO_MAX_RUNNING=${DEMO_MAX_RUNNING}" "CODE0_DEMO_IDLE_MIN=${DEMO_IDLE_MIN}"
           "CODE0_DEMO_FIRST_HITS_PER_MIN=${DEMO_FIRST_HITS_PER_MIN}"
           "CODE0_DEMO_MAX_QUEUED=${DEMO_MAX_QUEUED}" "CODE0_LOG_LEVEL=INFO")
SERVICE_SECRETS="CLAUDE_CODE_OAUTH_TOKEN=${SECRET_CLAUDE}:latest,CODE0_ZER0_CLIENT_SECRET=${SECRET_ZER0}:latest,CODE0_SESSION_SECRET=${SECRET_SESSION}:latest,CODE0_DATABASE_URL=${SECRET_DB_URL}:latest,CODE0_MCP_TOKEN=${SECRET_MCP}:latest"
MIGRATE_SECRETS="CODE0_DATABASE_URL=${SECRET_DB_URL}:latest"
VPC_FLAGS=(--network "$NETWORK" --subnet "$SUBNET" --vpc-egress private-ranges-only)
# The build job (B3): no secret at all (the Claude env comes from the claim response), no VPC, no bucket
# name, no Zer0 settings. The runner adds the one-time CODE0_BUILD_CLAIM (+ CODE0_STORAGE=service).
JOB_ENV=("CODE0_ENV=production" "CODE0_STORAGE=service" "CODE0_INTERNAL_URL=${INTERNAL_URL}"
         "CODE0_LOG_LEVEL=INFO")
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

# ---- owned by smallTechOrg/infra product_code0.tf — never created here -----------------------------
# APIs, Artifact Registry repo, GCS bucket, service accounts, every IAM binding, secret containers,
# the services and jobs themselves (existence, ingress, allUsers invokers), Cloud Scheduler job
# code0-tick and the domain mapping for code0.smalltech.in: owned by smallTechOrg/infra product_code0.tf.
# Secret values and the Cloud SQL database/user are human / platform_sql.tf. This script rolls out revisions.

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
    echo "ERROR: ${SECRET_CLAUDE} has no value. HUMAN STEP (a): run 'claude setup-token' and store the token as" >&2
    echo "  a version of ${SECRET_CLAUDE} (deploy/README.md → Human steps), then re-run: deploy/deploy.sh --apply --only service,verify" >&2
    exit 1
  fi
}

# ---- migrations: update the one-off Cloud Run Job running `alembic upgrade head`, then execute it ---
if want migrate; then
  step migrate
  require_target jobs "$MIGRATE_JOB"
  # Runs as code0-run (only the service SA may read the DB URL); needs the VPC for Cloud SQL.
  run gcloud run jobs update "$MIGRATE_JOB" --image "$IMAGE" --project "$PROJECT" --region "$REGION" \
    --service-account "$SERVICE_SA" --command alembic --args upgrade,head \
    --tasks 1 --max-retries 0 --task-timeout 600s --cpu 1 --memory 1Gi \
    "${VPC_FLAGS[@]}" --set-env-vars "CODE0_ENV=production" --set-secrets "$MIGRATE_SECRETS"
  run gcloud run jobs execute "$MIGRATE_JOB" --project "$PROJECT" --region "$REGION" --wait
fi

# ---- the build worker job -----------------------------------------------------------------------
if want job; then
  step job
  require_target jobs "$JOB"
  # No args on the job itself: every execution gets `worker run <build_id>` from CloudRunJobRunner.
  # No secrets (--clear-secrets), no VPC (--clear-network), env without bucket/DB/Zer0 settings.
  # The service's executor/viewer bindings on this job are Terraform's.
  run gcloud run jobs update "$JOB" --image "$IMAGE" --project "$PROJECT" --region "$REGION" \
    --service-account "$JOB_SA" --tasks 1 --max-retries 0 --task-timeout "$JOB_TASK_TIMEOUT" \
    --cpu "$JOB_CPU" --memory "$JOB_MEMORY" --execution-environment gen2 \
    --clear-network --set-env-vars "$JOB_ENV_FLAG" --clear-secrets
fi

# demos_service_ready: APPLY only — code0-demos exists and DEMOS_URL is one of its URLs. The code0
# service links every demo there (and refuses to start without CODE0_DEMOS_URL), so a missing or
# mismatched demos service must stop the deploy before the service is switched over.
demos_service_ready() {
  local urls
  urls="$(gcloud run services describe "$DEMOS_SERVICE" --project "$PROJECT" --region "$REGION" \
          --format='value(status.url,metadata.annotations."run.googleapis.com/urls")' 2>/dev/null)" || {
    echo "ERROR: ${DEMOS_SERVICE} does not exist — it is created by smallTechOrg/infra (${INFRA_TF}); merge that PR first" >&2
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
    note "FAILED: ${DEMOS_SA_NAME} has project roles — remove them in ${INFRA_TF}"
    verify_failed=1
  else
    note "ok: ${DEMOS_SA_NAME} holds no project role"
  fi
  rc=0
  out="$(gcloud run services describe "$DEMOS_SERVICE" --project "$PROJECT" --region "$REGION" --format=json)" || rc=$?
  if [ "$rc" -ne 0 ]; then
    note "FAILED: unverified — gcloud run services describe ${DEMOS_SERVICE} did not answer"; verify_failed=1
  elif printf '%s\n' "$out" | grep -Eq 'secretKeyRef|"secretName"|run\.googleapis\.com/(vpc-access|network-interfaces)'; then
    note "FAILED: ${DEMOS_SERVICE} has a secret or a VPC setting — re-run --only demos (a Terraform-created service has neither)"; verify_failed=1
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

# ---- the demos service (Phase 5, B1/B2): public demos on their own origin -------------------------
if want demos; then
  step demos
  require_target services "$DEMOS_SERVICE"
  # Terraform creates code0-demos with a placeholder image, so this rollout sets everything the app
  # needs: image, `python -m code0 demos` (--args demos), env, concurrency and resources. SA code0-demos
  # has no role; it sets no secrets (--clear-secrets) and no VPC (--clear-network) — generated code runs
  # here, so nothing private may be reachable. The allUsers invoker binding is Terraform's. It asks code0
  # (/internal/demos/<id>) with its own Google ID token (audience = code0's run.app URL) and downloads
  # the code through a 300 s signed URL.
  run gcloud run services update "$DEMOS_SERVICE" --image "$IMAGE" --project "$PROJECT" --region "$REGION" \
    --service-account "$DEMOS_SA" --args demos --port 8080 --cpu "$DEMOS_CPU" --memory "$DEMOS_MEMORY" \
    --min-instances 0 --max-instances "$DEMOS_MAX_INSTANCES" --concurrency "$DEMOS_CONCURRENCY" \
    --timeout 3600 --execution-environment gen2 --cpu-boost \
    --clear-network --clear-secrets --set-env-vars "$DEMOS_ENV_FLAG"
  if [ "$APPLY" -eq 1 ]; then
    demos_service_ready || exit 1
  else
    printf '# then (checked with: gcloud run services describe %s --project %s --region %s): its URL must be %s\n' \
      "$DEMOS_SERVICE" "$PROJECT" "$REGION" "$DEMOS_URL"
  fi
fi

# ---- the web service ------------------------------------------------------------------------------
if want service; then
  step service
  require_target services "$SERVICE"
  require_claude_token
  if [ "$APPLY" -eq 1 ]; then
    demos_service_ready || exit 1
  else
    printf '# requires %s at %s (checked with: gcloud run services describe %s --project %s --region %s)\n' \
      "$DEMOS_SERVICE" "$DEMOS_URL" "$DEMOS_SERVICE" "$PROJECT" "$REGION"
  fi
  svc_secrets="$SERVICE_SECRETS"
  if [ "$APPLY" -eq 0 ] || secret_has_version "$SECRET_GITHUB"; then
    svc_secrets="${svc_secrets},CODE0_GITHUB_TOKEN=${SECRET_GITHUB}:latest"
  else
    note "${SECRET_GITHUB} has no value yet: deploying without CODE0_GITHUB_TOKEN (export stays off)."
  fi
  # No --allow-unauthenticated: the allUsers invoker binding is Terraform's. code0 does its own auth
  # (Zer0 OIDC); /internal/* uses per-build bearer tokens and Google ID tokens.
  run gcloud run services update "$SERVICE" --image "$IMAGE" --project "$PROJECT" --region "$REGION" \
    --service-account "$SERVICE_SA" --port 8080 --cpu "$SERVICE_CPU" --memory "$SERVICE_MEMORY" \
    --min-instances 0 --max-instances "$SERVICE_MAX_INSTANCES" --concurrency "$SERVICE_CONCURRENCY" \
    --timeout "$SERVICE_TIMEOUT" --execution-environment gen2 --cpu-boost \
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

# ---- verify (read-only) ---------------------------------------------------------------------------
# verify_domain: Round 2 R1 — the canonical host. FAIL CLOSED: a page request on the run.app URL must be
# `302 <PUBLIC_URL>/login`. WARN ONLY: the custom domain's /health and its domain mapping's Ready condition
# (the Google-managed certificate is issued asynchronously, after the DNS record resolves).
verify_domain() {
  local probe="${SERVICE_URL}/login" want_loc="${PUBLIC_URL}/login" out rc=0
  local map_filter=(--flatten='status.conditions[]' --filter='status.conditions.type=Ready'
                    --format='value(status.conditions.status)')
  if [ "$APPLY" -eq 0 ]; then
    printf '%s\n' "curl -sS -o /dev/null -w '%{http_code} %{redirect_url}\\n' ${probe}   # 302 ${want_loc} (fail closed)"
    printf 'curl -fsS %s/health   # warn only (the certificate may still be issuing)\n' "$PUBLIC_URL"
    printf "gcloud beta run domain-mappings describe --domain %s --project %s --region %s --flatten='status.conditions[]' --filter='status.conditions.type=Ready' --format='value(status.conditions.status)'   # warn only unless True\n" \
      "$PUBLIC_HOST" "$PROJECT" "$REGION"
    return 0
  fi
  if [ "$PUBLIC_URL" = "$SERVICE_URL" ]; then
    note "PUBLIC_URL is the run.app URL (rollback): no canonical-host redirect to check"
  else
    out="$(curl -sS --max-time 60 -o /dev/null -w '%{http_code} %{redirect_url}' "$probe")" || rc=$?
    if [ "$rc" -eq 0 ] && [ "$out" = "302 ${want_loc}" ]; then
      note "ok: ${probe} → 302 ${want_loc}"
    else
      note "FAILED: ${probe} answered '${out}' (curl exit ${rc}), not 302 ${want_loc}"; verify_failed=1
    fi
  fi
  if curl -fsS --max-time 60 "${PUBLIC_URL}/health"; then
    echo; note "ok: ${PUBLIC_URL}/health answered"
  else
    note "WARN domain: ${PUBLIC_URL}/health did not answer (certificate still issuing?)"
  fi
  rc=0
  out="$(gcloud beta run domain-mappings describe --domain "$PUBLIC_HOST" --project "$PROJECT" --region "$REGION" \
          "${map_filter[@]}" 2>/dev/null)" || rc=$?
  if [ "$rc" -eq 0 ] && [ "$out" = "True" ]; then
    note "ok: the ${PUBLIC_HOST} domain mapping is Ready"
  else
    note "WARN domain: the ${PUBLIC_HOST} domain mapping is not Ready ('${out}', exit ${rc})"
  fi
}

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
  verify_domain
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
        note "FAILED: ${JOB_SA} appears in: gcloud ${pol} — fix its bindings in ${INFRA_TF}"
        verify_failed=1
      else
        note "ok: no ${JOB_SA_NAME} member in: gcloud ${pol}"
      fi
    else
      printf 'gcloud %s --project %s   # must list no %s member\n' "$pol" "$PROJECT" "$JOB_SA"
    fi
  done
  if [ "$verify_failed" -eq 1 ]; then
    echo "ERROR: verify: a check did not pass (see above)." >&2
    exit 1
  fi
  note "HUMAN STEP (b): the Zer0 client code0 must list ${PUBLIC_URL}/auth/zer0/callback (deploy/README.md → Zer0 client registration)."
fi
