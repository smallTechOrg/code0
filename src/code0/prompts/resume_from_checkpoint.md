code0 RESUME — build_id {{build_id}}

You were interrupted: the machine running this build stopped. code0 restored the repository from the
last checkpoint, at the last commit — any uncommitted work from before the interruption is gone.
Commits so far (newest first):
{{commits}}

Continue the build from where the harness flow left off. Check `git log` and `git status`, the spec and
HANDOFF.md to see which phases are already committed. Do NOT redo committed phases or rewrite their
commits; pick up with the first unfinished step (redo only uncommitted work). All rules from the build
instructions still apply: same brief, same binding stack, same base path, same run manifest, same git
and question rules, and finish with "CODE0_DONE phase=<last phase completed>" or "CODE0_BLOCKED <reason>".
