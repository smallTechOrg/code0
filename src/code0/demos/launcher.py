"""Demo install/start/verify (spec/architecture.md → Interfaces, demos/launcher.py).

S0 STUB: the signatures are fixed so slice 1B can call ``verify_snapshot`` (its tests monkeypatch
it); slice 1E replaces every body. ``Manifest`` comes from ``code0.demos.manifest`` (1E).
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from code0.storage.base import Storage

if TYPE_CHECKING:  # pragma: no cover
    Manifest = Any  # replaced by code0.demos.manifest.Manifest in slice 1E
else:
    Manifest = Any


@dataclass
class VerifyResult:
    ok: bool
    reason: str | None
    log_tail: str


@dataclass
class DemoProcess:
    build_id: str
    port: int
    popen: subprocess.Popen
    dir: Path


_MSG = "demos.launcher is implemented by slice 1E"


def verify_snapshot(build_id: str, storage: Storage) -> VerifyResult:
    """From repo.bundle: clone to temp, install, start on a free port, GET health_path and "/", stop."""
    raise NotImplementedError(_MSG)


def prepare(build_id: str, storage: Storage, dest: Path) -> Manifest:
    """Clone the bundle into ``dest`` and run ``uv sync --frozen``."""
    raise NotImplementedError(_MSG)


def start(build_id: str, dir: Path, manifest: Manifest, port: int) -> DemoProcess:
    raise NotImplementedError(_MSG)


def wait_healthy(proc: DemoProcess, manifest: Manifest, timeout_s: float = 60) -> bool:
    raise NotImplementedError(_MSG)


def log_tail(proc: DemoProcess, lines: int = 20) -> str:
    raise NotImplementedError(_MSG)
