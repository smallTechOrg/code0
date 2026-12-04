"""Build workspace (spec/agent.md §4.1): ``{CODE0_DATA_DIR}/workspaces/<build_id>/``.

``prepare`` is idempotent (a resumed worker reuses the directory):

- ``git init -b main`` (no remote) with a local commit identity, so the session can always commit;
- ``.code0/brief.md`` — title, brief, Phase-1 path, assumptions, scope;
- ``.code0/mcp.json`` — the ask bridge (spec/agent.md §5), mode 0600: it holds the per-build token
  and the build's effective needs-you timeout (Phase 3: ``answer_timeout_min`` or the setting);
- ``.gitignore`` containing ``.code0/`` and ``.env`` (existing lines kept).
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

from code0.claude import cli
from code0.config import Settings, get_settings

GIT_TIMEOUT_S = 60
GIT_NAME = "code0 build"
GIT_EMAIL = "build@code0.local"
IGNORED = (".code0/", ".env")
# Optional bridge tuning passed through from the worker's env (the CLI's env is scrubbed of CODE0_*).
BRIDGE_TUNING = ("CODE0_ASKBRIDGE_POLL_S", "CODE0_ASKBRIDGE_UNREACHABLE_GRACE_S")


def workspace_dir(build_id: str, settings: Settings | None = None) -> Path:
    settings = settings or get_settings()
    return settings.data_path / "workspaces" / build_id


def git_env() -> dict[str, str]:
    """git without the user's global/system config (hooks, signing, …)."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env.update({"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_TERMINAL_PROMPT": "0"})
    return env


def git(ws: Path, *args: str, check: bool = True, timeout: float = GIT_TIMEOUT_S
        ) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=ws, capture_output=True, text=True, check=check,
                          timeout=timeout, env=git_env())


def format_assumptions(assumptions: list[str] | None) -> str:
    items = [a for a in assumptions or [] if str(a).strip()]
    return "; ".join(items) if items else "(none)"


def brief_markdown(build: Any) -> str:
    assumptions = "\n".join(f"- {a}" for a in build.assumptions or []) or "- (none)"
    return (f"# {build.title or 'Untitled MVP'}\n\n"
            f"Build: {build.id} · scope: {build.scope}\n\n"
            f"## Brief\n\n{(build.brief or build.idea or '').strip()}\n\n"
            f"## Phase-1 core path\n\n{(build.phase1_path or '').strip() or '(see brief)'}\n\n"
            f"## Assumptions already made\n\n{assumptions}\n")


def _ensure_gitignore(ws: Path) -> None:
    path = ws / ".gitignore"
    lines = path.read_text().splitlines() if path.is_file() else []
    missing = [entry for entry in IGNORED if entry not in {ln.strip() for ln in lines}]
    if missing:
        path.write_text("\n".join([*lines, *missing]).strip("\n") + "\n")


def prepare(build: Any, token: str, settings: Settings | None = None) -> Path:
    """Create/refresh the workspace for ``build``; returns its path."""
    settings = settings or get_settings()
    ws = workspace_dir(build.id, settings)
    ws.mkdir(parents=True, exist_ok=True)
    if not (ws / ".git").exists():
        git(ws, "init", "-q", "-b", "main")
    git(ws, "config", "user.name", GIT_NAME)
    git(ws, "config", "user.email", GIT_EMAIL)
    git(ws, "config", "commit.gpgsign", "false")
    meta = ws / ".code0"
    meta.mkdir(exist_ok=True)
    (meta / "brief.md").write_text(brief_markdown(build), encoding="utf-8")
    mcp_path = mcp_config_path(ws)
    tuning = {k: os.environ[k] for k in BRIDGE_TUNING if os.environ.get(k)}
    data = json.dumps(cli.mcp_config(build.id, token, settings, extra_env=tuning,
                                     answer_timeout_min=getattr(build, "answer_timeout_min", None)),
                      indent=2)
    fd = os.open(mcp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(data)
    os.chmod(mcp_path, 0o600)
    _ensure_gitignore(ws)
    return ws


def mcp_config_path(ws: Path) -> Path:
    return Path(ws) / ".code0" / "mcp.json"
