"""The CLI's global config marker: ``{"hasCompletedOnboarding":true}`` (spec/architecture.md → Deploy).

With only ``CLAUDE_CODE_OAUTH_TOKEN`` set and a fresh HOME (the Cloud Run container, a restored
worker), ``claude -p`` answers ``is_error: true`` / "Not logged in · Please run /login" — the CLI
treats a missing global config as "onboarding not done" even though the token is valid. Once the
global config holds ``{"hasCompletedOnboarding":true}`` the same call succeeds.

``ensure_onboarded(env)`` creates that file when it is missing and NEVER touches an existing one
(even if it lacks the key — that is a developer's real config). The path is resolved the way the CLI
(2.1.x) resolves it, from the env the CLI child will get:

- ``$CLAUDE_CONFIG_DIR/.claude.json`` when ``CLAUDE_CONFIG_DIR`` is set, else ``$HOME/.claude.json``;
- the CLI's legacy ``.config.json`` inside its config home (``$CLAUDE_CONFIG_DIR`` or
  ``$HOME/.claude``) takes precedence when present → treated as an existing config, nothing written.

Called before every CLI invocation (``cli.run_json`` / ``cli.run_stream``), and explicitly by the
worker after a checkpoint restore, by intake and by the tenant "Test login" check. Best effort: a
failure to write is logged (never raised); the CLI call then fails and is classified as usual.
No database imports — the worker uses it.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

from code0.logging import get_logger

log = get_logger("code0.claude")

CONFIG_NAME = ".claude.json"
LEGACY_NAME = ".config.json"
ONBOARDED = b'{"hasCompletedOnboarding":true}\n'


def _config_dir_env(env: Mapping[str, str]) -> Path | None:
    value = (env.get("CLAUDE_CONFIG_DIR") or "").strip()
    return Path(value).expanduser() if value else None


def _home(env: Mapping[str, str]) -> Path:
    value = (env.get("HOME") or "").strip()
    return Path(value) if value else Path.home()


def global_config_path(env: Mapping[str, str] | None = None) -> Path:
    """Where the CLI reads its global config: ``$CLAUDE_CONFIG_DIR`` or ``$HOME``, ``/.claude.json``."""
    env = os.environ if env is None else env
    return (_config_dir_env(env) or _home(env)) / CONFIG_NAME


def legacy_config_path(env: Mapping[str, str] | None = None) -> Path:
    env = os.environ if env is None else env
    return (_config_dir_env(env) or _home(env) / ".claude") / LEGACY_NAME


def ensure_onboarded(env: Mapping[str, str] | None = None) -> bool:
    """Create the global config with ``hasCompletedOnboarding`` if (and only if) none exists.

    Returns True when this call created the file. ``O_CREAT | O_EXCL`` makes "never overwrite" hold
    even against a concurrent writer; the file is ``0600``."""
    env = os.environ if env is None else env
    path = global_config_path(env)
    try:
        if os.path.lexists(path) or os.path.lexists(legacy_config_path(env)):
            return False
        if _config_dir_env(env) is not None:
            path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        elif not path.parent.is_dir():
            log.warning("claude_onboarding_no_home", extra={"path": str(path.parent)})
            return False
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return False
    except OSError:
        log.warning("claude_onboarding_write_failed", extra={"path": str(path)}, exc_info=True)
        return False
    try:
        try:
            view = memoryview(ONBOARDED)
            while view:
                view = view[os.write(fd, view):]
        finally:
            os.close(fd)
    except OSError:
        # The file is ours (O_EXCL): remove the empty/partial one, or it counts as "existing" forever.
        log.warning("claude_onboarding_write_failed", extra={"path": str(path)}, exc_info=True)
        try:
            os.unlink(path)
        except OSError:
            log.warning("claude_onboarding_cleanup_failed", extra={"path": str(path)}, exc_info=True)
        return False
    log.info("claude_onboarding_created", extra={"path": str(path)})
    return True
