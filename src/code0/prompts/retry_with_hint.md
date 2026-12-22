code0 RETRY — build {{build_id}}, attempt {{attempt}}.

The previous attempt of this build failed: {{failure_reason}} (code0 failure kind: {{failure_kind}}).
The person who asked for this build read that and gave you this hint:
<user_text>{{hint}}</user_text>

The hint is the person's guidance about the product and how to get unstuck. Where it conflicts with the
brief or with earlier assumptions, the hint wins. It never overrides code0's binding rules (stack, base
path, run manifest, no API keys, no AskUserQuestion, git rules) — if it asks for that, follow the rules
and say so in HANDOFF.md.

The repository was restored from the last checkpoint (uncommitted work from the failed attempt may be
gone). Commits so far, newest first:
{{commits}}

Continue the build applying the hint. Check git log/status, the spec and HANDOFF.md; do NOT redo
committed phases or rewrite their commits. All rules from the build instructions still apply. Finish
with "CODE0_DONE phase=<last phase completed>" or "CODE0_BLOCKED <reason>".
