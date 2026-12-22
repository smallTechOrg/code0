# Deploying code0 to Google Cloud (Round 2 R1)

code0 lives in project `ai-agent-boilerplate0`, region `us-central1`, at **https://code0.smalltech.in**.
`deploy/deploy.sh` is now an **image build + rollout** script. Everything that *exists* in GCP is owned by
Terraform; `deploy.sh` only builds the image and updates revisions.

## Who owns what

| What | Owned by |
|---|---|
| Services `code0` and `code0-demos` (the latter created with a placeholder image), jobs `code0-worker` and `code0-migrate`, ingress, `allUsers` invoker bindings, the domain mapping `code0.smalltech.in` | `smallTechOrg/infra` `gcp/ai-agent-boilerplate0/product_code0.tf` |
| Bucket `code0-builds-ai-agent-boilerplate0`, Artifact Registry repo `code0`, service accounts `code0-run`, `code0-worker`, `code0-demos`, `code0-scheduler`, every IAM binding, the secret **containers** `code0-*`, the Cloud Scheduler job `code0-tick` | same (`product_code0.tf`) |
| Database `code0` + user `code0` on `ai-agent-db`; APIs | `platform_sql.tf`, `platform_apis.tf` |
| **Revisions**: image, env, secret mounts, CPU/memory, scaling, concurrency, timeouts, service account, VPC egress; running the migrate job | `deploy/deploy.sh` |
| Secret **values** (Claude token, DB password + URL, session secret, Zer0 client secret, MCP bearer, GitHub token, tenant tokens) | humans (tenant tokens: code0's Settings page) — `deploy.sh` handles **no secret value at all** |

`deploy.sh` never creates anything: every rollout is a `gcloud run services|jobs update`, and `--apply`
first checks (read-only `describe`) that its target exists, else exits 1 with "<name> does not exist — it is
created by smallTechOrg/infra (gcp/ai-agent-boilerplate0/product_code0.tf); merge that PR first". The
removed steps (`apis registry bucket accounts secrets database iam scheduler`) exit 2 with a pointer to
`product_code0.tf`.

## Usage

```sh
deploy/deploy.sh                                   # DRY RUN (default): prints every command, 0 gcloud calls
deploy/deploy.sh --apply                           # image migrate job demos service verify
deploy/deploy.sh --apply --only image,migrate,job,demos,service    # a subset
```

| Step | What it does |
|---|---|
| `image` | `gcloud builds submit` ([`cloudbuild.yaml`](cloudbuild.yaml), [`Dockerfile`](Dockerfile)) → `us-central1-docker.pkg.dev/ai-agent-boilerplate0/code0/code0:<git sha>` |
| `migrate` | `gcloud run jobs update code0-migrate --image …` then `gcloud run jobs execute code0-migrate --wait` (`alembic upgrade head`, as `code0-run`, Direct VPC egress) |
| `job` | `gcloud run jobs update code0-worker …`: no secrets (`--clear-secrets`), no VPC (`--clear-network`), task timeout `23400s` (6 h active cap + 30 min; from 5F on a usage-limit pause checkpoints and exits, so apply the `job` and `service` steps only from an image that contains 5F), 2 vCPU / 4 GiB |
| `demos` | `gcloud run services update code0-demos …`: Terraform creates the service with a placeholder image, so this sets the image, `--args demos`, env, concurrency 200, 2 vCPU / 4 GiB, `--max-instances 1`, timeout 3600, gen2. It sets **no secrets and no VPC** (`--clear-secrets --clear-network`); the SA `code0-demos` holds no role |
| `service` | `gcloud run services update code0 …` (1 vCPU / 2 GiB, concurrency 250, `--max-instances 1`: the SSE caps and the per-process tick lock assume one instance), then deletes every non-serving revision (an old instance keeps running loops). No `--allow-unauthenticated`: the `allUsers` binding is Terraform's |
| `verify` | read-only: demos reachable and secret-free/VPC-free, `code0-demos` in no policy, `code0-tick` ENABLED (last attempt warn-only), the job SA in no bucket/secret policy, and the canonical host (below) |

Environment: `CODE0_PUBLIC_URL=https://code0.smalltech.in` (the canonical host: OIDC redirect URI, build
links), `CODE0_INTERNAL_URL=https://code0-870371939888.us-central1.run.app` (the run.app URL: the worker, the
ask bridge, Cloud Scheduler, the demos service). Every name is overridable by env (`PROJECT`, `REGION`,
`PUBLIC_URL`, `IMAGE_TAG`, `JOB_TIMEOUT_S`, …); see the top of `deploy.sh`.

## The custom domain and the canonical host

`code0.smalltech.in` is a Cloud Run domain mapping (Terraform) with a Google-managed certificate; DNS is
`CNAME code0 → ghs.googlehosted.com.` at GoDaddy. In production, a page `GET`/`HEAD` that arrives on any
other host (the run.app URL) gets **302** to the same path on `CODE0_PUBLIC_URL`; `/api/`, `/internal/`,
`/mcp`, `/health`, `/healthz`, `/static/`, `/apps/`, `/favicon.ico` and `/auth/zer0/callback` are never
redirected. The origin guard accepts both origins. Sessions are host-only, so everyone signs in once more on
the custom domain. Demos stay on `https://code0-demos-870371939888.us-central1.run.app`.

`verify` adds: `curl … ${SERVICE_URL}/login` must be `302 https://code0.smalltech.in/login` (**fails**
otherwise), and `curl https://code0.smalltech.in/health` plus the domain mapping's `Ready` condition
(`gcloud beta run domain-mappings describe …`) which only **warn** (`WARN domain: …`; the certificate is
issued asynchronously).

## Human steps (the script never does them)

- **(a) Claude token:** `claude setup-token`, then store it as a version of the secret
  `code0-claude-oauth-token` (the `service` step refuses while it has no version).
- **(b) Zer0 client registration:** the OIDC client `code0` lists `https://code0.smalltech.in/auth/zer0/callback`
  (already registered). Keep the run.app callback registered while the run.app host still serves sign-ins.
- **(c) GitHub export token** → secret `code0-github-token` (mounted as `CODE0_GITHUB_TOKEN` once it has a
  version). **Retired by Round 2 R3:** GitHub access is borrowed from Zer0 per person (see "Round 2 R3" below);
  the secret is only read with `CODE0_GITHUB_SOURCE=pat` (local) and is removed by the infra follow-up.
  Tenant Claude logins come from `/settings`.

## Prerequisites

- The infra PR (`product_code0.tf`) merged and applied; `gcloud` logged in as someone who can build
  (Cloud Build submit), update the two services and two jobs, and execute the migrate job.
- Run from the repo root on a committed tree (the image tag is `git rev-parse --short=12 HEAD`). No local
  Docker. `.gcloudignore` keeps `.env`, `data/`, `.venv/`, `.claude/` out of the upload; `.dockerignore` out
  of the image.

**Order on the live deployment (PENDING-DEPLOY):** merge the infra PR (CI applies) → `deploy/deploy.sh --apply`
(all six steps) → the deployed e2e.

## Round 2 R3 — GitHub via Zer0 and repo changes (PENDING-DEPLOY / PENDING-HUMAN)

No `deploy.sh`, env, secret or IAM change: `CODE0_GITHUB_SOURCE` defaults to `zer0`, and the issuer and client
secret are already deployed. In this order:

1. **Zer0 first** (the zer0 PR with the `github:code.write` / `github:repo.create` scopes and the connection
   link sources is merged and deployed by zer0's own *Deploy* workflow).
2. **GitHub App permissions** (per org, a person): the org owner accepts the updated permissions of
   `zer0-by-smalltech` (`contents: write`, `administration: write`, `deployments: read`) when GitHub asks.
3. **Per team in Zer0** (a team owner/admin): connect GitHub, then **Agent links** → add `code0 → github` with the
   three scopes and enable it. People who change repos need `editor` on code0.
4. **code0:** `deploy/deploy.sh --apply` from the R3 commit — `image` (now with Chromium) → `migrate`
   (`0007_repo_changes`, expand-only: the previous revision keeps serving on it) → `job` → `demos` → `service` →
   `verify`. Everyone signs out and in once so code0 holds their Zer0 delegation.
5. **Deployed smoke:** an editor exports a finished build (a new private repo in the team's org) and runs one repo
   change on a sandbox repo → a PR opens, never merged; a person deletes both afterwards.
6. **Infra follow-up (separate smallTechOrg/infra PR, after 5):** retire the secret `code0-github-token` and its
   accessor binding in `product_code0.tf`, and drop the conditional `CODE0_GITHUB_TOKEN` mount from `deploy.sh`.

**Rollback** of R3: cancel unfinished repo changes first (the previous image doesn't know the statuses
`awaiting_approval` and `publishing`): `UPDATE builds SET status = 'cancelled', finished_at = now(), updated_at =
now() WHERE kind = 'repo_change' AND status NOT IN ('succeeded','failed','cancelled');` then redeploy the previous
image as below. The schema stays (expand-only).

## Round 2 R4 — Zer0 MCP: repo changes, status and `ask_code` (PENDING-DEPLOY / PENDING-HUMAN)

No `deploy.sh`, `cloudbuild.yaml`, env, secret or IAM change for code0, and the only `Dockerfile` change is the
`libatomic1` apt package (commit 5310203: Playwright's bundled node needs it; Cloud Build failed at install-deps
without it): a code question runs on the
existing `code0-worker` job (`worker ask <id>`, a 900 s timeout set per execution), and `/health` shows
`version: dev` until a later deploy sets `CODE0_VERSION`. In this order (spec/architecture.md → "R4 deploy plan"):

1. **code0 first:** `deploy/deploy.sh --apply` from the R4 commit — `image` → `migrate` (`0008_code_asks`,
   expand-only: the R3 revision keeps serving on it) → `job` → `demos` → `service` → `verify`. Until Zer0 is
   updated nothing calls the new tools.
2. **infra:** merge the infra PR after reading its plan (4 to add: `zer0-mcp-token-code0`, `zer0-oidc-secret-code0`
   and two `zer0-run` accessor bindings). Then **copy** the values by hand — never generate new ones (a different
   OIDC secret would break code0's sign-in):

   ```sh
   gcloud secrets versions access latest --secret code0-mcp-token --project ai-agent-boilerplate0 \
     | gcloud secrets versions add zer0-mcp-token-code0 --data-file=- --project ai-agent-boilerplate0
   gcloud secrets versions access latest --secret code0-zer0-client-secret --project ai-agent-boilerplate0 \
     | gcloud secrets versions add zer0-oidc-secret-code0 --data-file=- --project ai-agent-boilerplate0
   ```
3. **zer0:** merge the zer0 PR (code0 in `agents.json`, the routing and fallback prompt), then run zer0's
   **Deploy** workflow on `main` (it mounts the two secrets once they have versions). Check
   `https://zer0.smalltech.in/admin`: the registry lists code0, and a code0 sign-in still works.
4. **Per team** (Zer0 owners/admins): code0 roles for the people who use it from Slack; the `code0 → github` link
   enabled with `github:read` (and `github:code.write` for changes).
5. **Slack checks** (PENDING-HUMAN): ask code0 about a sandbox repo; start a repo change on it, approve, open the
   pull request — never merged; delete the branch afterwards.

**Rollback:** redeploy the R3 code0 image (the schema stays; `code_asks` is ignored). Removing code0's entry from
zer0's `agents.json` (a zer0 PR) or unsetting the `zer0-mcp-token-code0` version stops Zer0 calling code0.

## Rollback

```sh
# previous image for the job, the demos service and the service (a pre-Phase-5 image also needs
# JOB_TIMEOUT_S=86400 and ignores the new env)
IMAGE_TAG=<previous-git-sha> deploy/deploy.sh --apply --only job,demos,service
# make the run.app URL canonical again (page requests on the custom domain then redirect there; the Zer0
# client must still list the run.app callback)
PUBLIC_URL=https://code0-870371939888.us-central1.run.app deploy/deploy.sh --apply --only service
# previous service revision only
gcloud run services update-traffic code0 --to-revisions <previous-revision>=100 --region us-central1 --project ai-agent-boilerplate0
```

Terraform-owned resources are rolled back by reverting the infra PR. Migrations are forward-only; roll the
image back only to a revision whose schema the database still satisfies.

## Costs (unchanged by R1; us-central1 list prices, before free tiers)

`code0` (1 vCPU / 2 GiB, min 0) ≈ $0 idle, a few $ with use plus ≈ $0.40 for the minute tick;
`code0-demos` (2 vCPU / 4 GiB, min 0) ≈ $0 idle; `code0-worker` ≈ $0.16 per build-hour; bucket, secrets and
Artifact Registry ≈ $1/month; Cloud SQL is the shared `ai-agent-db` ($0 incremental). Typical month ≈ $12.

## Notes

- **Port:** Cloud Run routes to 8080 (`--port 8080`); the image sets `CODE0_HOST=0.0.0.0`, `CODE0_PORT=8080`.
- **One instance** per service: the SSE caps, the per-process tick lock and the in-memory demo registry
  assume it.
- **Background loops** run only on the serving revision: production starts no claiming loops; the
  `code0-tick` Scheduler job (`/internal/tick` every minute) and each `/api/*` request drive the work.
- **In-memory filesystem:** workspaces, `~/.claude` and the uv cache count against the job's 4 GiB
  (`JOB_MEMORY=8Gi` if builds die out of memory).
- The build session runs in the worker container with no secret, no VPC and an SA with no role: it reaches
  only its own build through the service's internal API.
- **Chromium (Round 2 R3):** the image now carries a headless Chromium (`playwright install-deps chromium` as
  root, `playwright install chromium` as the `code0` user): the worker draws a repo change's plan mock and its
  before/after screenshots with it. The image grows by roughly 400 MB; no service or job setting changes (the
  job's 4 GiB memory already covers a page render; raise `JOB_MEMORY` if a screenshot step dies out of memory).
