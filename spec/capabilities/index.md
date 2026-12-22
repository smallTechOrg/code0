# Capabilities Index

| Capability | File | Phase |
|---|---|---|
| Sign-in & roles (Zer0 identity) | sign-in.md | 1 (dev login + OIDC code path), 2 (production), Round 2 R1 (landing page, custom domain), R2 (any tenant), R3 (Zer0 delegation at sign-in) |
| Intake Q&A | intake.md | 1 |
| Autonomous build (queue, highlights, needs-you, limits, failures) | autonomous-build.md | 1 (local), 2 (cloud + resume), 3 (per-build answer timeout), 4 (B3: worker → internal API only), Round 2 R2 (one build per Claude login; limit state per login), R3 (a second build kind `repo_change` on the same queue and worker — repo-change.md) |
| Demo serving | demo-serving.md | 1 (local bucket), 2 (GCS), 3 (partial demo of the last gated commit) |
| Notifications (Slack via Zer0) | notifications.md | 3 |
| Give a hint & retry | hint-retry.md | 3 |
| Iterate on a build (revisions) | iterate.md | 4 |
| Export (GitHub + download) | export.md | 4, Round 2 R2 (GitHub export owner tenant only), R3 (every team, into its own org, token borrowed from Zer0) |
| code0 as a Zer0 agent (MCP) | zer0-agent.md | 4, Round 2 R2 (identity tenant scopes every tool), R4 (repo changes, status, code questions; Zer0's agent registry) |
| Tenant settings (per-tenant Claude login) | tenant-settings.md | 4, Round 2 R2 (any tenant; owner-login fallback; Claude login policy; secret creation) |
| Change an existing repo → pull request | repo-change.md | Round 2 R3, R4 (start / approve / publish via Zer0 MCP) |
| Questions about a repo's code (`ask_code`) | ask-code.md | Round 2 R4 |

Removed with the old product (On The Road): agent-adapter, chat-streaming, git-flow, notifications
(the old push-notification capability; the Phase 3 `notifications.md` is new), preview, render-modes,
session-management, terminal-view, token-auth, transcript-durability, usage-metering.
