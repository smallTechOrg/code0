"""Worker wrapper for the Phase 4 e2e runs (slice 4G): proves B3 locally.

``CODE0_WORKER_CMD="<python> tests/e2e/worker_env_probe.py"`` makes the server's ``LocalRunner`` start
this script with ``run <build_id>``. It appends ONE JSON line to ``$CODE0_E2E_WORKER_PROBE`` describing
the worker's environment — presence flags only, never a value (``CODE0_STORAGE`` is the one value
recorded: it is not a secret) — then ``exec``s the real worker (``python -m code0.worker run <id>``)
with the same env and argv.
"""

from __future__ import annotations

import json
import os
import sys

WATCHED = ("CODE0_DATABASE_URL", "CODE0_TEST_DATABASE_URL", "CLAUDE_CODE_OAUTH_TOKEN",
           "CODE0_SESSION_SECRET", "CODE0_GITHUB_TOKEN", "CODE0_MCP_TOKEN", "CODE0_CREDENTIALS_KEY",
           "CODE0_ZER0_CLIENT_SECRET", "CODE0_BUILD_CLAIM", "CODE0_INTERNAL_URL")


def snapshot(env: dict[str, str], argv: list[str]) -> dict:
    """``github_like``: the NAMES (never values) of every variable that looks like GitHub access — a repo
    change's worker holds no GitHub token (tests/e2e/test_real_repo_change.py asserts it is empty).
    ``code0_names``: the NAMES of every ``CODE0_*`` variable (R4-E: tests/e2e/test_real_ask_code.py checks them)."""
    return {"argv": argv, "storage": env.get("CODE0_STORAGE"),
            "present": sorted(k for k in WATCHED if env.get(k)),
            "code0_names": sorted(k for k in env if k.upper().startswith("CODE0_")),
            "github_like": sorted(k for k in env if "GITHUB" in k.upper() or k.upper() in ("GH_TOKEN", "GH_HOST"))}


def main(argv: list[str]) -> None:
    out = os.environ.get("CODE0_E2E_WORKER_PROBE")
    if out:
        with open(out, "a", encoding="utf-8") as f:
            f.write(json.dumps(snapshot(dict(os.environ), argv)) + "\n")
    os.execv(sys.executable, [sys.executable, "-m", "code0.worker", *argv])


if __name__ == "__main__":
    main(sys.argv[1:])
