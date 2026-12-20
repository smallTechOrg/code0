"""Run manifest ``code0.json`` (spec/agent.md §4.4 "RUN MANIFEST").

Format (repo root, UTF-8 JSON object, unknown keys rejected)::

    {"version": 1, "kind": "asgi" | "wsgi", "app": "<module>:<attribute>", "health_path": "/"}

``health_path`` is relative to the demo's base path (``/apps/<id>``), starts with ``/`` and must
answer HTTP 200 without login. The repo must also carry ``pyproject.toml`` and a committed ``uv.lock``
(the launcher runs ``uv sync --frozen``); since Phase 5 (M6) its ``uv.lock`` must also carry the server
(uvicorn for asgi, gunicorn for wsgi) — ``check`` enforces that for new builds.

``check(repo_dir)`` is what the build worker calls after a successful session: ``None`` when the
repo is launchable, else a plain-English problem string that is fed to the repair prompt.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

MANIFEST_FILE = "code0.json"
REQUIRED_FILES = ("pyproject.toml", "uv.lock")
MAX_MANIFEST_BYTES = 16 * 1024

_APP_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*:[A-Za-z_][A-Za-z0-9_]*$")
_HEALTH_RE = re.compile(r"^/[A-Za-z0-9._~!$&'()*+,;=:@%/-]*(\?[A-Za-z0-9._~!$&'()*+,;=:@%/?-]*)?$")


class ManifestError(ValueError):
    """code0.json missing or invalid; ``str(exc)`` is the plain-English problem."""


class Manifest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Literal[1]
    kind: Literal["asgi", "wsgi"]
    app: str = Field(description="<module>:<attribute>, e.g. app.main:app")
    health_path: str = "/"

    @field_validator("app")
    @classmethod
    def _app(cls, v: str) -> str:
        if not _APP_RE.fullmatch(v):
            raise ValueError('must look like "package.module:attribute" (e.g. "app.main:app")')
        return v

    @field_validator("health_path")
    @classmethod
    def _health(cls, v: str) -> str:
        if not _HEALTH_RE.fullmatch(v) or v.startswith("//") or "/../" in v + "/" or "/./" in v + "/":
            raise ValueError('must be a path relative to the base path starting with "/" (e.g. "/")')
        return v


def _problem_from(exc: ValidationError) -> str:
    parts = []
    for err in exc.errors():
        loc = ".".join(str(p) for p in err.get("loc", ())) or "(root)"
        msg = err.get("msg", "invalid")
        if err.get("type") == "extra_forbidden":
            msg = "unknown key (allowed: version, kind, app, health_path)"
        parts.append(f"{loc}: {msg}")
    return "code0.json is invalid — " + "; ".join(parts)


def parse(raw: bytes | str) -> Manifest:
    """Parse + validate manifest text. Raises ManifestError with a plain-English problem."""
    if isinstance(raw, bytes):
        if len(raw) > MAX_MANIFEST_BYTES:
            raise ManifestError("code0.json is too large (max 16 KB)")
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ManifestError("code0.json is not UTF-8 text") from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ManifestError(f"code0.json is not valid JSON ({exc.msg} at line {exc.lineno})") from exc
    if not isinstance(data, dict):
        raise ManifestError("code0.json must be a JSON object")
    try:
        return Manifest.model_validate(data)
    except ValidationError as exc:
        raise ManifestError(_problem_from(exc)) from exc


def load(repo_dir: Path) -> Manifest:
    """Load ``code0.json`` from a checked-out repo (refuses symlinks). Raises ManifestError."""
    repo_dir = Path(repo_dir)
    path = repo_dir / MANIFEST_FILE
    if path.is_symlink():
        raise ManifestError("code0.json must be a regular file, not a symlink")
    if not path.is_file():
        raise ManifestError("code0.json is missing from the repo root")
    for name in REQUIRED_FILES:
        req = repo_dir / name
        if req.is_symlink() or not req.is_file():
            raise ManifestError(f"{name} is missing from the repo root (commit it; code0 runs "
                                "`uv sync --frozen`)")
    return parse(path.read_bytes())


def check(repo_dir: Path) -> str | None:
    """``None`` if the repo has a valid manifest + lockfile whose lock carries the server, else the
    problem (plain English).

    Phase 5 (M6): the server (uvicorn for asgi, gunicorn for wsgi) must be a regular dependency in
    ``uv.lock`` — code0 starts it with ``uv run --frozen --no-sync``. A missing server is a manifest
    problem (repair prompt, then ``no_manifest``). ``load`` does not demand it: serving an MVP built
    before Phase 5 falls back to the launcher's pinned legacy server instead.
    """
    from code0.demos import launcher   # launcher imports this module

    try:
        m = load(repo_dir)
    except ManifestError as exc:
        return str(exc)
    if not launcher.server_in_lock(Path(repo_dir), m.kind):
        server = launcher.SERVER_FOR_KIND[m.kind]
        return (f"{server} is not in uv.lock — add {server} as a regular dependency in pyproject.toml "
                f"and commit the updated uv.lock (code0 starts {m.kind} apps with "
                f"`uv run --frozen --no-sync {server} …` and installs nothing else)")
    return None
