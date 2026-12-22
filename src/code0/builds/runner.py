"""Build runners (spec/architecture.md → Interfaces): ``BuildRunner`` + ``LocalRunner``.

``LocalRunner`` starts the worker as a local subprocess, exactly as the architecture fixes it::

    Popen(shlex.split(CODE0_WORKER_CMD) + ["run", build_id], start_new_session=True,
          stdout/stderr → {CODE0_DATA_DIR}/logs/worker-<id>.log, env = os.environ | env)

The default ``CODE0_WORKER_CMD`` is ``"<sys.executable> -m code0.worker"``; tests point it at
``tests/fixtures/stub_worker.py``. The worker is its own process-group leader, so ``stop`` takes
the whole tree down (the worker, its Claude CLI and anything that started): SIGTERM to the group,
SIGKILL after 5 s.

Phase 4 (slice 4B, B3): the worker's env is the server's env **minus** every secret and the database
URLs (``WORKER_ENV_STRIPPED``: ``CODE0_DATABASE_URL``, ``CODE0_TEST_DATABASE_URL``,
``CODE0_SESSION_SECRET``, ``CODE0_ZER0_CLIENT_SECRET``, ``CODE0_GITHUB_TOKEN``, ``CODE0_MCP_TOKEN``,
``CODE0_CREDENTIALS_KEY``, ``CLAUDE_CODE_OAUTH_TOKEN``) plus what the dispatcher passes
(``CODE0_BUILD_CLAIM``, ``CODE0_STORAGE=service``, ``CODE0_INTERNAL_URL``) — so local runs prove the
same isolation as the Cloud Run job: the worker reaches its build only through the internal API.

``runner_ref`` is ``"local:<pid>"``. Workers outlive a server restart (own session); a restarted
server can still probe and stop them by pid (``is_alive`` / ``stop`` work for foreign pids too).
``CloudRunJobRunner`` (``runner_cloudrun.py``, ``CODE0_RUNNER=cloudrun``) implements the same protocol.
"""

from __future__ import annotations

import os
import shlex
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Literal, Protocol

from code0.config import Settings, get_settings
from code0.logging import get_logger

log = get_logger("code0.runner")

STOP_GRACE_S = 5.0
_POLL_S = 0.05
# Never handed to a worker process (spec/architecture.md → "Worker isolation (B3)").
WORKER_ENV_STRIPPED = ("CODE0_DATABASE_URL", "CODE0_TEST_DATABASE_URL", "CODE0_SESSION_SECRET",
                       "CODE0_ZER0_CLIENT_SECRET", "CODE0_GITHUB_TOKEN", "CODE0_MCP_TOKEN",
                       "CODE0_CREDENTIALS_KEY", "CLAUDE_CODE_OAUTH_TOKEN",
                       "CODE0_BUILD_TOKEN", "CODE0_BUILD_TOKEN_SOURCE")


def worker_env(base: dict[str, str], env: dict[str, str]) -> dict[str, str]:
    """``base`` minus ``WORKER_ENV_STRIPPED`` (also never re-added through ``env``), plus ``env``."""
    out = {k: v for k, v in base.items() if k not in WORKER_ENV_STRIPPED}
    out.update({k: v for k, v in env.items() if k not in WORKER_ENV_STRIPPED})
    return out


class RunnerError(RuntimeError):
    """The runner could not start the worker."""


class BuildRunner(Protocol):
    # returns runner_ref; ``command="ask"`` (Round 2 R4) runs ``worker ask <id>`` for a code question
    def start(self, build_id: str, env: dict[str, str], *, command: Literal["run", "ask"] = "run") -> str: ...
    def is_alive(self, runner_ref: str) -> bool: ...
    def stop(self, runner_ref: str) -> None: ...                        # SIGTERM group, SIGKILL after 5 s


def worker_argv(build_id: str, settings: Settings | None = None, *,
                command: Literal["run", "ask"] = "run") -> list[str]:
    """``shlex.split(CODE0_WORKER_CMD) + [command, build_id]`` (``command`` is ``ask`` for a code question)."""
    settings = settings or get_settings()
    return shlex.split(settings.worker_cmd) + [command, build_id]


def worker_log_path(build_id: str, settings: Settings | None = None, *,
                    command: Literal["run", "ask"] = "run") -> Path:
    settings = settings or get_settings()
    name = f"ask-{build_id}.log" if command == "ask" else f"worker-{build_id}.log"
    return settings.data_path / "logs" / name


def parse_ref(runner_ref: str) -> int:
    kind, _, pid = (runner_ref or "").partition(":")
    if kind != "local" or not pid.isdigit():
        raise ValueError(f"not a local runner ref: {runner_ref!r}")
    return int(pid)


class LocalRunner:
    """Phase-1 runner: the worker is a local subprocess in its own process group."""

    def __init__(self, settings: Settings | None = None):
        self._settings = settings
        self._children: dict[int, subprocess.Popen] = {}
        self._lock = threading.Lock()

    @property
    def settings(self) -> Settings:
        return self._settings or get_settings()

    def start(self, build_id: str, env: dict[str, str], *, command: Literal["run", "ask"] = "run") -> str:
        argv = worker_argv(build_id, self.settings, command=command)
        log_path = worker_log_path(build_id, self.settings, command=command)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        child_env = worker_env(dict(os.environ), env)
        try:
            with open(log_path, "ab") as out:
                proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=out,
                                        stderr=subprocess.STDOUT, env=child_env,
                                        start_new_session=True)
        except OSError as e:
            raise RunnerError(f"could not start the worker: {e.__class__.__name__}") from e
        with self._lock:
            self._reap_finished()
            self._children[proc.pid] = proc
        return f"local:{proc.pid}"

    def is_alive(self, runner_ref: str) -> bool:
        try:
            pid = parse_ref(runner_ref)
        except ValueError:
            return False
        with self._lock:
            proc = self._children.get(pid)
        if proc is not None:
            return proc.poll() is None
        return _pid_alive(pid) and _is_group_leader(pid)

    def stop(self, runner_ref: str) -> None:
        try:
            pid = parse_ref(runner_ref)
        except ValueError:
            return
        with self._lock:
            proc = self._children.pop(pid, None)
        _kill_group(pid, proc)

    def _reap_finished(self) -> None:
        for pid, proc in list(self._children.items()):
            if proc.poll() is not None:
                del self._children[pid]


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _is_group_leader(pid: int) -> bool:
    """Our workers run with start_new_session → pgid == pid. A pid that isn't its own group
    leader is a reused pid belonging to someone else."""
    try:
        return os.getpgid(pid) == pid
    except ProcessLookupError:
        return False
    except PermissionError:
        return False


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except (ProcessLookupError, PermissionError):  # gone, or only zombies left (macOS: EPERM)
        return False
    return True


def _signal_group(pgid: int, sig: int) -> None:
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):
        pass


def _wait_gone(pgid: int, proc: subprocess.Popen | None, timeout_s: float) -> bool:
    deadline = time.monotonic() + timeout_s
    while True:
        if proc is not None:
            proc.poll()  # reap the leader so it doesn't linger as a zombie member
        if not _group_alive(pgid):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(_POLL_S)


def _kill_group(pid: int, proc: subprocess.Popen | None, grace_s: float = STOP_GRACE_S) -> None:
    """SIGTERM the worker's group, SIGKILL after ``grace_s``. Never signals a foreign group."""
    if proc is not None:
        proc.poll()
    try:
        pgid = os.getpgid(pid)
    except ProcessLookupError:
        pgid = pid  # leader gone; survivors still carry its pid as their group id
    if pgid != pid:
        # Our workers always lead their own group; anything else is a reused pid → not ours.
        log.warning("worker_pid_not_group_leader", extra={"pid": pid, "pgid": pgid})
        return
    else:
        _signal_group(pid, signal.SIGTERM)
        if not _wait_gone(pid, proc, grace_s):
            _signal_group(pid, signal.SIGKILL)
            _wait_gone(pid, proc, grace_s)
    if proc is not None:
        try:
            proc.wait(timeout=grace_s)
        except subprocess.TimeoutExpired:
            log.error("worker_unkillable", extra={"pid": pid})


def get_runner(settings: Settings | None = None) -> BuildRunner:
    settings = settings or get_settings()
    if settings.runner == "cloudrun":
        from .runner_cloudrun import CloudRunJobRunner

        return CloudRunJobRunner()
    return LocalRunner()
