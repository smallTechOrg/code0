# Deploying code0 to Google Cloud (Phase 2)

What gets deployed, in project `ai-agent-boilerplate0`, region `us-central1`:

| Resource | Name | Notes |
|---|---|---|
| Cloud Run **service** | `code0` | web app, API, SSE, intake, demos. `min-instances 0`, `max-instances 1`, concurrency 80, timeout 3600 s, 1 vCPU / 2 GiB, public (`--allow-unauthenticated`: code0 does its own Zer0 sign-in; `/internal/*` needs per-build bearer tokens) |
| Cloud Run **job** | `code0-worker` | one execution per build (`worker run <build_id>` comes from `CloudRunJobRunner`), 1 task, `max-retries 0`, task timeout 24 h, 2 vCPU / 4 GiB |
| Cloud Run job | `code0-migrate` | one-off `alembic upgrade head` (run by `deploy.sh`) |
| Image | `us-central1-docker.pkg.dev/ai-agent-boilerplate0/code0/code0:<git sha>` | [`deploy/Dockerfile`](Dockerfile), built by Cloud Build ([`cloudbuild.yaml`](cloudbuild.yaml)) |
| GCS bucket | `code0-builds-ai-agent-boilerplate0` | uniform access, public access prevented: stream logs, repo bundles, session snapshots |
| Service accounts | `code0-run` (service), `code0-worker` (job) | least privilege, below |
| Secrets | `code0-claude-oauth-token`, `code0-zer0-client-secret`, `code0-session-secret`, `code0-db-password`, `code0-database-url` | values never printed |
| Cloud SQL | database `code0` + user `code0` on the **existing** instance `ai-agent-db` | private IP only, reached by Direct VPC egress |

> **Phase 4 (B3 worker isolation) is the default plan** — see [Phase 4 — worker isolation](#phase-4--worker-isolation-b3)
> below. The table above describes the Phase 2 layout; the job and its service account changed.

`deploy/deploy.sh` is **dry-run by default**: it prints every `gcloud` command and runs none (it does not
even call `gcloud` to look things up). Only `deploy/deploy.sh --apply` changes anything; re-running it is
safe (each create is guarded by a describe; deploys and IAM bindings are idempotent).

## Facts discovered (read-only `gcloud … describe/list`, 2026-12-04)

- Project number `870371939888` → the service URL is known before the first deploy:
  **`https://code0-870371939888.us-central1.run.app`** (Cloud Run's deterministic URL; the other services
  in the project expose the same form, e.g. `https://hero-870371939888.us-central1.run.app`).
  No second pass is needed for `CODE0_PUBLIC_URL` / `CODE0_INTERNAL_URL`.
- Cloud SQL `ai-agent-db`: `POSTGRES_17`, `db-f1-micro`, zonal, connection name
  `ai-agent-boilerplate0:us-central1:ai-agent-db`, **private IP `10.110.112.7` only** (`ipv4Enabled: false`)
  on network `default`, `sslMode: ENCRYPTED_ONLY` → the DB URL uses `sslmode=require`.
  It already hosts 19 databases (no `code0` yet).
- Networking: the Serverless VPC Access API is **not enabled** (no connectors); the existing services and
  jobs (`hero`, `tools0`, `cloud0-migrate`) use **Direct VPC egress** (`network default`, `subnet default`,
  `vpc-access-egress private-ranges-only`). code0 does the same. Subnet `default` in us-central1 =
  `10.128.0.0/20`.
- Enabled APIs already include run, artifactregistry, cloudbuild, secretmanager, sqladmin, storage, iam,
  compute (`deploy.sh` still runs `services enable`, a no-op for enabled ones).
- Artifact Registry (us-central1) has per-app Docker repos (`cloud0`, `blog0`, …); no `code0` repo yet.
- No `code0-*` service accounts, secrets, bucket, service or job exist yet.
- Zer0 runs as Cloud Run service `zer0`; its issuer (public URL) is `https://zer0.smalltech.in`.
- Harness install needs **no Claude login**: `claude plugin marketplace add <repo>#<sha>` +
  `claude plugin install zero-shot-harness@zero-shot-harness` succeed with an empty `HOME` (verified
  locally in a scratch `HOME`), so the plugin is baked into the image at harness commit
  `d48e79d9…` (v0.3.0). `CODE0_HARNESS_DIR=/home/code0/zero-shot-harness` (a symlink to the install path)
  is passed to every build session as `--plugin-dir`.

## Prerequisites

- `gcloud` logged in as a project owner/admin (`gcloud auth login`), able to create service accounts,
  IAM bindings, secrets, Cloud Run resources and a Cloud SQL database/user.
- Run from the repo root on a committed tree (the image tag is `git rev-parse --short=12 HEAD`).
- No local Docker needed (Cloud Build builds the image). `.gcloudignore` keeps `.env`, `data/`, `.venv/`
  and `.claude/` out of the upload; `.dockerignore` keeps them out of the image.
- The Cloud Build service account must be able to push to Artifact Registry (true for the default
  Cloud Build / Compute Engine default SA in this project — other repos are built the same way).

## Runbook

1. **Review the plan** (changes nothing):

   ```sh
   deploy/deploy.sh                    # or: deploy/deploy.sh --only service
   ```

2. **Infrastructure** — APIs, repo, bucket, service accounts, secrets (generated values for
   session secret, Zer0 client secret, DB password), database + user + `code0-database-url`, IAM:

   ```sh
   deploy/deploy.sh --apply --only apis,registry,bucket,accounts,secrets,database,iam
   ```

3. **HUMAN-ONLY STEP (a) — the Claude login.** The tenant owner (the Claude Pro account code0 builds with)
   runs this on their own machine; the token never goes through chat, git or this script:

   ```sh
   claude setup-token                                  # prints a long-lived OAuth token
   read -rs TOKEN                                      # paste it (not echoed, not in shell history)
   printf %s "$TOKEN" | gcloud secrets versions add code0-claude-oauth-token \
       --project ai-agent-boilerplate0 --data-file=-
   unset TOKEN
   ```

   The service and job read it as `CLAUDE_CODE_OAUTH_TOKEN`. `deploy.sh --apply` refuses to deploy the job
   or the service until this secret has a value.

4. **Image, migrations, worker job, service, verify:**

   ```sh
   deploy/deploy.sh --apply --only image,migrate,job,service,verify
   ```

   - `image`: `gcloud builds submit --config deploy/cloudbuild.yaml` (~5–10 min).
   - `migrate`: deploys the `code0-migrate` job (`alembic upgrade head`, same image, same VPC + DB secret)
     and runs it with `--wait`. Re-run `--only image,migrate,job,service` on every release with a new
     migration (Alembic is a no-op when already at head).
   - `job` / `service`: `gcloud run jobs deploy` / `gcloud run deploy` with env + secrets; the service's
     SA gets `roles/run.jobsExecutorWithOverrides` (run with overrides, cancel) **and** `roles/run.viewer`
     (`run.executions.get`, needed by the liveness check) **on the job only**. The job gets only
     `CLAUDE_CODE_OAUTH_TOKEN` and `CODE0_DATABASE_URL` (no session secret: the worker never signs cookies).
   - `verify`: checks the service's URL list contains the expected URL and calls `/health` (Cloud Run reserves `/healthz`)
     (`{"ok": true, "db": "ok", "claude_bin": true}`).

5. **HUMAN-ONLY STEP (b) — register code0 in Zer0** (`zer0/spec/identity.md` → "Sign-in for agents",
   "Client registry"). code0 never modifies Zer0; a Zer0 operator does this. Zer0 needs:

   - **client id** `code0`;
   - **exact redirect URI** `https://code0-870371939888.us-central1.run.app/auth/zer0/callback`
     (or `<PUBLIC_URL>/auth/zer0/callback` if you set a custom domain);
   - **client secret** = the value in `code0-zer0-client-secret` (64 hex chars; Zer0 requires ≥ 32).
     Either
     - *environment-managed* (preferred, like scraper0): in Zer0's `deploy/deploy.sh` add
       `code0=https://code0-870371939888.us-central1.run.app/auth/zer0/callback` to `ZER0_OIDC_CLIENTS` and
       `code0` to `OIDC_ONLY_AGENTS` (so `ZER0_OIDC_SECRET_CODE0` is mounted from Secret Manager secret
       `zer0-oidc-secret-code0`), create that secret with the same value and let `zer0-run` read it:

       ```sh
       gcloud secrets create zer0-oidc-secret-code0 --replication-policy automatic --project ai-agent-boilerplate0
       gcloud secrets versions access latest --secret code0-zer0-client-secret --project ai-agent-boilerplate0 \
         | gcloud secrets versions add zer0-oidc-secret-code0 --project ai-agent-boilerplate0 --data-file=-
       gcloud secrets add-iam-policy-binding zer0-oidc-secret-code0 --project ai-agent-boilerplate0 \
         --member serviceAccount:zer0-run@ai-agent-boilerplate0.iam.gserviceaccount.com \
         --role roles/secretmanager.secretAccessor
       ```

       then redeploy Zer0; or
     - *admin-managed*: on Zer0's `/admin/clients` add client `code0` with that redirect URI, press
       "Rotate secret", and store the shown secret in code0:
       `printf %s "$SECRET" | gcloud secrets versions add code0-zer0-client-secret --data-file=-`, then
       `deploy/deploy.sh --apply --only service` (a new revision reads `:latest`).
   - **roles:** once `code0` is a client it appears in the role grid on `/admin/t/smalltech`. Give each
     teammate `editor` for code0 (start builds; `viewer` = watch only; `admin` = admin). Tenant is
     `smalltech` (`CODE0_ZER0_TENANT`). Also create the **dedicated gate account** (an `editor`) used by
     the deployed e2e test below.

6. **Sign in** at the service URL with Google via Zer0, start a build, close the laptop.

## Phase 4 — worker isolation (B3)

From Phase 4 (slice 4B) the build worker holds **no database credentials and no secrets**. It talks only
to the service's internal API with a per-build bridge token, which it gets by redeeming a one-time
claim code (15-minute expiry, stored hashed) that the dispatcher passes in the execution's overrides
(`CODE0_BUILD_CLAIM`). It reads and writes only its own build's `builds/<id>/` objects, through
short-lived (15 min) V4 signed URLs the service issues. The Claude login reaches it only in the claim
response. See `spec/architecture.md` → "Worker isolation (B3)" and "Phase 4 deploy plan".

What `deploy.sh` now plans (dry-run shows exactly this; `B3=0` restores the Phase 2 job for a rollback):

| Resource | Phase 2 | Phase 4 (default) |
|---|---|---|
| Job `code0-worker` secrets | Claude token, DB URL | **none** (`--clear-secrets`) |
| Job `code0-worker` network | Direct VPC egress (private ranges) | **none** (`--clear-network`): public egress only |
| Job `code0-worker` env | the service's env (bucket, Zer0, …) | `CODE0_ENV=production`, `CODE0_STORAGE=service`, `CODE0_INTERNAL_URL`, `CODE0_LOG_LEVEL` (+ `CODE0_HARNESS_DIR` baked in) |
| SA `code0-worker` | `storage.objectAdmin` on the bucket; `secretAccessor` on the two secrets | **no roles** — step `iam` removes the three bindings (idempotent: an already-removed binding is fine). It stays the job's identity |
| SA `code0-run` | bucket, its secrets, run roles on the job, `serviceAccountUser` on `code0-worker` | unchanged **plus** `roles/iam.serviceAccountTokenCreator` **on itself** (IAM `signBlob` for the signed URLs; no key file); `secretAccessor` on `code0-github-token`, `code0-mcp-token`; `secretAccessor` + `secretVersionAdder` + `secretVersionManager` on each `code0-claude-token-<tenant>` |
| Service `code0` | session secret, Zer0 secret, DB URL, Claude token | + `CODE0_MCP_TOKEN` ← `code0-mcp-token`, `CODE0_GITHUB_TOKEN` ← `code0-github-token` (mounted once it has a value); env `CODE0_CREDENTIALS_STORE=secretmanager`, `CODE0_SERVICE_ACCOUNT_EMAIL=code0-run@…` |
| New secrets (step `secrets`) | — | `code0-mcp-token` (generated, 64 hex), `code0-github-token` (empty — HUMAN STEP (c)), `code0-claude-token-<tenant>` per tenant in `TENANTS` (default `smalltech`; empty — set from `/settings`) |
| Migrate job `code0-migrate` | runs as `code0-worker` | runs as **`code0-run`** (the only SA that may read `code0-database-url`); keeps the VPC for Cloud SQL |

**Apply it (PENDING-DEPLOY)** — new image, migration `0004_living_projects`, then the new IAM/job/service:

```sh
deploy/deploy.sh                                    # review the plan first (runs no gcloud)
deploy/deploy.sh --apply --only secrets,image,migrate
deploy/deploy.sh --apply --only iam,job,service,verify
```

The `iam` step's removals of the old `code0-worker` bindings tolerate only gcloud's "policy binding …
not found" answer (already removed); any other failure (permission denied, network, a missing secret or
bucket — e.g. a wrong project) stops the script with gcloud's error.

**Verify** (the `verify` step prints/runs these; each must list **no** `code0-worker` member). A policy
that cannot be read, or that still lists the member, fails the step (non-zero exit) — never an "ok":

```sh
gcloud storage buckets get-iam-policy gs://code0-builds-ai-agent-boilerplate0
gcloud secrets get-iam-policy code0-database-url --project ai-agent-boilerplate0
gcloud secrets get-iam-policy code0-claude-oauth-token --project ai-agent-boilerplate0
```

then re-run the Phase 2 deployed e2e (`tests/e2e/test_real_build.py` with `CODE0_E2E_BASE_URL` +
`CODE0_E2E_SESSION_COOKIE`, below).

**Rollback to a Phase 3 image** (its worker still needs the DB and the bucket):

```sh
IMAGE_TAG=<phase-3-git-sha> B3=0 deploy/deploy.sh --apply --only iam,job,service
```

`B3=0` re-grants the job SA its Phase 2 bindings, mounts the two secrets on the job again and puts it back
on the VPC. Caution: a Phase 3 image cannot create builds on the `0004` schema (`builds.root_build_id`
is `NOT NULL` without a server default) — a full rollback also needs a deliberate
`alembic downgrade 0003_away_mode` through the migrate job (it drops the Phase 4 columns and tables).

**What a build session can still reach after B3 (PENDING-HUMAN: the owner accepts this):** its own
build's bridge token (it is in `.code0/mcp.json` anyway) and therefore its own build's internal API and
`builds/<id>/` objects; its tenant's Claude token (inherent: the CLI needs it); the job SA's metadata
token (no roles at all); the public internet. Through its own build's API it can also report its
tenant's Claude status as `limited` (or pause its build), which holds back that tenant's queue — bounded:
the service clamps any reported reset / pause-until time to at most now + 8 days (a `limited` report
without a time to now + 5 h; a past time to now), so it can never halt the tenant's dispatch
indefinitely. Its writes stop as soon as the build stops holding its slot (a build re-queued for resume
also loses its token), and each stored object is capped at 2 GiB. It cannot reach the database, other
builds' objects, the session secret, the Zer0 secret, the GitHub token, the MCP token or other
tenants' Claude logins.

## PENDING-DEPLOY gates (Phase 2 gate, run after steps 1–6)

1. **Deployed real build.** Sign in as the dedicated editor account in a browser, copy the
   `code0_session` cookie value (DevTools → Application → Cookies), then:

   ```sh
   CODE0_REAL_E2E=1 CODE0_E2E_BASE_URL=https://code0-870371939888.us-central1.run.app \
   CODE0_E2E_SESSION_COOKIE='<code0_session value>' \
     uv run pytest tests/e2e/test_real_build.py -q -s
   ```

   It drives the deployed service over HTTP (no local server or CLI), waits for `succeeded`, checks the
   events (gate pass, commit, demo ready), and round-trips the demo at `/apps/<id>/`.

2. **Forced interrupt → resume.** Start a build (UI or the test above) and wait for at least one
   `commit` highlight (a checkpoint exists). Then:

   ```sh
   gcloud run jobs executions list --job code0-worker --region us-central1 --project ai-agent-boilerplate0 --limit 3
   gcloud run jobs executions cancel <execution-name> --region us-central1 --project ai-agent-boilerplate0 --quiet
   ```

   Keep the build page open (any API hit runs the dispatcher on a scaled-to-zero service). Expect: the
   service sees the execution dead (`is_alive` false), re-queues the build (`resume_attempts` 1), and
   starts a **new** execution (`executions list` shows it); the timeline shows the resume, the build
   reaches `succeeded`, and the commits made before the cancel are still in its history. Run it at most
   twice per build (`resume_attempts` < 2, then `failed interrupted`).

## Approximate monthly cost (us-central1 list prices, before free tiers; verify on the pricing pages)

| Item | Price basis | Idle month | Typical month (≈ 20 builds × 2 h = 40 build-hours; ~40 h of open UI) |
|---|---|---|---|
| Cloud Run service `code0` (1 vCPU / 2 GiB, request-based billing, min 0) | $0.000024 /vCPU-s + $0.0000025 /GiB-s + $0.40 /M requests | **$0** (scales to zero) | ≈ $4 (40 h × ($0.086 + $0.018)); usually inside the free tier (180k vCPU-s, 360k GiB-s). An open SSE tab keeps the instance billed. |
| Cloud Run job `code0-worker` (2 vCPU / 4 GiB) | $0.000018 /vCPU-s + $0.000002 /GiB-s ≈ **$0.16 per build-hour** | $0 | ≈ $6.30 |
| `code0-migrate` job (1 vCPU / 1 GiB, < 1 min per release) | same as jobs | $0 | < $0.01 |
| GCS Standard bucket | $0.020 /GB-month; Class A ops $0.005 /1k | ≈ $0.02–0.10 (1–5 GB) | + ≈ $0.15 ops (5-s log chunks) |
| Secret Manager (5 secrets × 1 active version) | $0.06 /active version /month; $0.03 /10k accesses | ≈ $0.30 (free tier: 6 versions) | ≈ $0.30 |
| Artifact Registry (~1.5 GB image; keep ~3 tags) | $0.10 /GB-month over 0.5 GB free | ≈ $0.40 | ≈ $0.40 (delete old tags to keep it flat) |
| Cloud Build (~8 min per release, e2-standard-2) | $0.006 /build-minute; 2,500 min/month free | $0 | $0 (inside free minutes) |
| Cloud SQL | existing shared `ai-agent-db` | **$0 incremental** | $0 (a few MB of rows) |
| Networking / logging | Direct VPC egress has no fixed fee; internet egress ~$0.12 /GB; Logging 50 GiB free | $0 | < $0.50 |
| **Total** | | **≈ $1 / month** | **≈ $12 / month** (≈ $7 after free tiers) |

Builds also use the owner's **Claude Pro** quota (not billed here).

## Rollback

```sh
# previous service revision
gcloud run revisions list --service code0 --region us-central1 --project ai-agent-boilerplate0
gcloud run services update-traffic code0 --to-revisions <previous-revision>=100 --region us-central1 --project ai-agent-boilerplate0
# previous image for job + service (a Phase 3 image also needs B3=0 — see "Phase 4 — worker isolation")
IMAGE_TAG=<previous-git-sha> deploy/deploy.sh --apply --only job,service
```

Migrations are forward-only; roll back the image only to a revision whose schema the database still
satisfies (or run `alembic downgrade` deliberately through the migrate job with `--args downgrade,<rev>`).

## Teardown (destroys data — run only on purpose)

```sh
P=ai-agent-boilerplate0; R=us-central1
gcloud run services delete code0 --region $R --project $P --quiet
gcloud run jobs delete code0-worker --region $R --project $P --quiet
gcloud run jobs delete code0-migrate --region $R --project $P --quiet
gcloud storage rm -r gs://code0-builds-ai-agent-boilerplate0
for s in code0-claude-oauth-token code0-zer0-client-secret code0-session-secret code0-db-password code0-database-url \
         code0-mcp-token code0-github-token code0-claude-token-smalltech; do
  gcloud secrets delete $s --project $P --quiet; done
gcloud sql users delete code0 --instance ai-agent-db --project $P --quiet
gcloud sql databases delete code0 --instance ai-agent-db --project $P --quiet
for sa in code0-run code0-worker; do
  gcloud iam service-accounts delete $sa@$P.iam.gserviceaccount.com --project $P --quiet; done
gcloud artifacts repositories delete code0 --location $R --project $P --quiet
```

Then remove the `code0` client from Zer0 (`ZER0_OIDC_CLIENTS` / `/admin/clients`).

## Notes and assumptions

- **Port:** Cloud Run routes to container port 8080 (`--port 8080`); the image sets `CODE0_HOST=0.0.0.0`
  and `CODE0_PORT=8080`, so code0's config needs no `PORT` handling.
- **One service instance** (`max-instances 1`): running demos and the background loops live in the
  instance's memory; a second instance would start its own demo copies. Raise `SERVICE_MAX_INSTANCES` only
  after demos move out of the service.
- **Request-based CPU billing:** background loops run while a request is in flight (an open timeline
  SSE stream counts); the worker's finished-nudge and each API hit run the dispatcher (architecture.md).
- **In-memory filesystem:** workspaces (`/data`), `~/.claude` and the uv cache count against the job's
  4 GiB. Raise `JOB_MEMORY=8Gi` if builds die with out-of-memory.
- **Database credentials:** the full URL lives in `code0-database-url` (mapped to `CODE0_DATABASE_URL`).
  The SQL user is created through the Cloud SQL Admin API `users.insert` (body on stdin, bearer token in a
  header file) so the password is never on an argv or in a trace; `deploy.sh` forces xtrace off. Users
  created this way are `cloudsqlsuperuser` members, so it can create the schema in its own database. If
  the user exists but `code0-db-password` has no enabled version, `deploy.sh` refuses instead of
  generating a password that would not match.
- **No `roles/cloudsql.client`:** the service and job reach the private IP over direct TCP with a password;
  that needs no Cloud SQL IAM role (only the connector / Auth Proxy / IAM DB auth would).
- **Security — what a build session could reach on Cloud Run in Phase 2 (`B3=0`).** Superseded by
  Phase 4 B3 (above): the job now has no secrets, no VPC and its SA no role. The Phase 2 text: The
  Claude session runs `bypassPermissions` as the worker's uid in the job container. Removing `CODE0_*`
  from the CLI's env does **not** protect anything there: the session can read the worker process's
  environment and call the metadata server as the job SA. It can therefore reach: the Claude token
  (inherent — the CLI needs it); `code0-database-url` → **full access to the code0 database**; **every
  object in the bucket** (all builds' logs, repo bundles, session snapshots); the job SA's token (scoped to
  those two secrets + the bucket; no session secret, no Zer0 secret, no Cloud SQL or Run roles). This is an
  **ACCEPTED RISK for the single-tenant smallTech deployment, PENDING explicit owner acceptance**. The
  planned fix, a prerequisite for per-tenant Claude logins (Phase 4): the worker holds no DB credentials
  and talks only to the service's internal API with its per-build token, and bucket access is scoped per
  build (signed URLs / per-build-prefix credentials). See `spec/architecture.md` → Security notes.
- **No headless browser in the image:** MVP builds that want a Playwright smoke inside the job would need
  Chromium + its system libraries (~400 MB); not included in this slice.
