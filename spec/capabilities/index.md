# Capabilities Index

| Capability | File | Phase |
|---|---|---|
| Sign-in & roles (Zer0 identity) | sign-in.md | 1 (dev login + OIDC code path), 2 (production) |
| Intake Q&A | intake.md | 1 |
| Autonomous build (queue, highlights, needs-you, limits, failures) | autonomous-build.md | 1 (local), 2 (cloud + resume), 3 (per-build answer timeout), 4 (B3: worker → internal API only) |
| Demo serving | demo-serving.md | 1 (local bucket), 2 (GCS), 3 (partial demo of the last gated commit) |
| Notifications (Slack via Zer0) | notifications.md | 3 |
| Give a hint & retry | hint-retry.md | 3 |
| Iterate on a build (revisions) | iterate.md | 4 |
| Export (GitHub + download) | export.md | 4 |
| code0 as a Zer0 agent (MCP) | zer0-agent.md | 4 |
| Tenant settings (per-tenant Claude login) | tenant-settings.md | 4 |

Removed with the old product (On The Road): agent-adapter, chat-streaming, git-flow, notifications
(the old push-notification capability; the Phase 3 `notifications.md` is new), preview, render-modes,
session-management, terminal-view, token-auth, transcript-durability, usage-metering.
