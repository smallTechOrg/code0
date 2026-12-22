"""The single place that spawns the ``claude`` CLI (spec/agent.md §3, §4.2, §4.3, §10).

- argv builders per call kind (``intake_argv``, ``build_argv``) — pure;
- ``child_env`` — env hygiene: API-key variables stripped so the Pro subscription is always used,
  every ``CODE0_*`` variable (code0's config and secrets) scrubbed, plus the credential provider's
  env, ``MCP_TOOL_TIMEOUT``, autoupdater/telemetry off;
- ``run_json`` — one short ``--output-format json`` call (intake);
- ``run_stream`` — a long ``stream-json`` session with a per-line callback, cancel hook and its own
  process group (build);
- one ``event=claude_call`` log line per invocation (never the prompt or result text);
- before every invocation, ``onboarding.ensure_onboarded`` creates the CLI's global config
  (``{"hasCompletedOnboarding":true}``) when it is missing — never overwriting an existing one.

Subprocesses are argv lists, never ``shell=True``. Every CLI child leads its own process group,
and the whole group is terminated when the call ends — normally, on cancel, on timeout or because
a callback raised — so nothing the session started (e.g. a dev server) outlives it.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from code0.claude.credentials import OwnerLoginProvider, TenantEnvProvider
from code0.claude.onboarding import ensure_onboarded
from code0.config import Settings, effective_answer_timeout_min, get_settings
from code0.logging import get_logger

log = get_logger("code0.claude")

STRIPPED_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_API_KEY")
# code0's own config — incl. CODE0_SESSION_SECRET, CODE0_ZER0_CLIENT_SECRET and the database URLs —
# never reaches the bypassPermissions session; the ask bridge gets its CODE0_* values via mcp.json.
SCRUBBED_ENV_PREFIX = "CODE0_"
# code0's own Python/uv environment selectors. The build session works in the MVP's workspace with
# its own ``.venv``; inheriting these makes ``uv run`` warn ("VIRTUAL_ENV … does not match the
# project environment") or — UV_PROJECT_ENVIRONMENT, set in the image — sync the MVP into code0's
# venv. Dropped together with code0's venv ``bin`` dir on PATH, so ``python``/``pytest`` resolve to
# the MVP's tools via ``uv run``, never code0's.
PYTHON_ENV_VARS = ("VIRTUAL_ENV", "PYTHONHOME", "PYTHONPATH", "UV_PROJECT_ENVIRONMENT", "UV_ACTIVE",
                   "CONDA_PREFIX")
DEFAULT_PATH = "/usr/local/bin:/usr/bin:/bin"
INTAKE_TIMEOUT_S = 180.0
KILL_GRACE_S = 5.0
CANCEL_POLL_S = 2.0
GROUP_POLL_S = 0.05
HARNESS_PLUGIN = "zero-shot-harness"
HARNESS_SLASH = "/zero-shot-harness:zero-shot-build"
# ``event=claude_call`` kinds (spec/agent.md §10). Phase 3 adds ``retry`` (hint & retry, §4.7);
# Phase 4 ``iterate`` (a revision's first call, §4.8) and ``credential_check`` (tenant "Test login").
CALL_KINDS = frozenset({"intake", "intake_repair", "build", "resume", "repair", "spike", "retry", "ask",
                        "iterate", "credential_check"})
INTAKE_DISALLOWED = ("Bash Edit Write Read Glob Grep NotebookEdit WebFetch WebSearch Task "
                     "TodoWrite AskUserQuestion")


# ---- binary / env ------------------------------------------------------------------------------


def claude_cmd(settings: Settings | None = None) -> list[str]:
    """``CODE0_CLAUDE_BIN`` shlex-split (e.g. ``"/usr/bin/python3 tests/fixtures/fake_claude.py"``)."""
    settings = settings or get_settings()
    cmd = shlex.split(settings.claude_bin)
    if not cmd:
        raise ValueError("CODE0_CLAUDE_BIN is empty")
    return cmd


def claude_available(settings: Settings | None = None) -> bool:
    """True when the configured CLI executable (and a ``.py`` script argument, if any) exists."""
    try:
        cmd = claude_cmd(settings)
    except ValueError:
        return False
    exe = cmd[0]
    found = Path(exe).is_file() if os.sep in exe else shutil.which(exe) is not None
    scripts = [a for a in cmd[1:2] if a.endswith(".py")]
    return found and all(Path(a).is_file() for a in scripts)


def mcp_tool_timeout_ms(settings: Settings | None = None) -> int:
    """``(max(480, CODE0_ANSWER_TIMEOUT_MIN) + 10) * 60000`` — outlasts the longest per-build
    timeout (Phase 3); the bridge itself still ends every wait at the card's own ``deadline_at``."""
    settings = settings or get_settings()
    return int((settings.max_answer_timeout_min + 10) * 60_000)


def _own_python_bins(env: Mapping[str, str]) -> set[str]:
    """``bin`` dirs of code0's own interpreter environment: the env's ``VIRTUAL_ENV`` /
    ``UV_PROJECT_ENVIRONMENT`` (absolute only) and this process's venv (``sys.prefix``)."""
    roots = [env.get("VIRTUAL_ENV") or "", env.get("UV_PROJECT_ENVIRONMENT") or ""]
    if sys.prefix != sys.base_prefix:
        roots.append(sys.prefix)
    bins: set[str] = set()
    for root in roots:
        if root and os.path.isabs(root):
            path = os.path.join(root, "bin")
            bins.update({os.path.normpath(path), os.path.realpath(path)})
    return bins


def _without_own_python(env: dict[str, str]) -> dict[str, str]:
    """Drop :data:`PYTHON_ENV_VARS` and code0's venv ``bin`` from PATH (order otherwise kept)."""
    bins = _own_python_bins(env)
    env = {k: v for k, v in env.items() if k not in PYTHON_ENV_VARS}
    if "PATH" in env:
        kept = [d for d in env["PATH"].split(os.pathsep)
                if not d or (os.path.normpath(d) not in bins and os.path.realpath(d) not in bins)]
        env["PATH"] = os.pathsep.join(kept) if any(kept) else DEFAULT_PATH
    return env


def _scrubbed(env: dict[str, str]) -> dict[str, str]:
    return _without_own_python({k: v for k, v in env.items()
                                if k not in STRIPPED_ENV and not k.startswith(SCRUBBED_ENV_PREFIX)})


def child_env(tenant: str, settings: Settings | None = None,
              base: Mapping[str, str] | None = None,
              extra: Mapping[str, str] | None = None,
              provider: TenantEnvProvider | None = None, *,
              credential_env: Mapping[str, str] | None = None) -> dict[str, str]:
    """code0's env minus API-key vars, every ``CODE0_*`` var and code0's own Python env (``VIRTUAL_ENV``
    & co. and its venv ``bin`` on PATH), + credential env (e.g.
    ``CLAUDE_CODE_OAUTH_TOKEN``, the CLI's own auth) + MCP timeout + quiet flags.

    ``credential_env`` (Phase 4, slice 4B): the build worker passes the ``claude_env`` it got from its
    claim (spec/agent.md §4.9) — the only way Claude credentials reach a worker — instead of reading a
    provider. ``{}`` (locally: the logged-in CLI) adds nothing. Without it the provider is used
    (intake and other service-side calls)."""
    settings = settings or get_settings()
    env = _scrubbed(dict(os.environ if base is None else base))
    if credential_env is not None:
        env.update({k: str(v) for k, v in credential_env.items()})
    else:
        provider = provider or OwnerLoginProvider(settings)
        env.update(provider.env_for(tenant))
    env["MCP_TOOL_TIMEOUT"] = str(mcp_tool_timeout_ms(settings))
    env["DISABLE_AUTOUPDATER"] = "1"
    env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] = "1"
    if extra:
        env.update(extra)
    return _scrubbed(env)  # never, even via extra


# ---- harness -----------------------------------------------------------------------------------


def discover_harness_dir() -> Path | None:
    """The installed zero-shot-harness plugin dir from ``~/.claude/plugins/installed_plugins.json``."""
    path = Path.home() / ".claude" / "plugins" / "installed_plugins.json"
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    entries = (data.get("plugins") or {}).get(f"{HARNESS_PLUGIN}@{HARNESS_PLUGIN}") or []
    candidates = [Path(e["installPath"]) for e in entries
                  if isinstance(e, dict) and e.get("installPath")]
    candidates = [c for c in candidates if (c / "skills").is_dir()]
    return candidates[-1] if candidates else None


def resolve_harness_dir(settings: Settings | None = None) -> Path | None:
    settings = settings or get_settings()
    if settings.harness_dir:
        return settings.harness_dir.expanduser()
    return discover_harness_dir()


def harness_first_line(settings: Settings | None = None) -> str:
    """First prompt line selecting the harness (spec/agent.md §4.3)."""
    settings = settings or get_settings()
    if settings.harness_mode == "skillfile":
        hdir = resolve_harness_dir(settings)
        if hdir is None:
            raise RuntimeError("CODE0_HARNESS_MODE=skillfile needs CODE0_HARNESS_DIR")
        return (f"Read {hdir}/skills/zero-shot-build/SKILL.md and act as its ROOT SESSION "
                "for the build below.")
    return HARNESS_SLASH


# ---- argv builders -----------------------------------------------------------------------------


def intake_argv(settings: Settings | None = None, *, tools_flag: bool = True) -> list[str]:
    """Intake call: JSON output, no tools, no MCP servers, ≤ 2 turns. Prompt goes on stdin."""
    settings = settings or get_settings()
    argv = claude_cmd(settings) + ["-p", "--output-format", "json",
                                   "--model", settings.intake_model]
    if settings.intake_effort:
        argv += ["--effort", settings.intake_effort]
    if tools_flag:
        argv += ["--tools", ""]
    else:
        argv += ["--disallowedTools", INTAKE_DISALLOWED]
    argv += ["--max-turns", "2", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}']
    return argv


ASK_TOOLS = "Read,Grep,Glob"
ASK_DISALLOWED = ("Bash", "Write", "Edit", "MultiEdit", "NotebookEdit", "WebFetch", "WebSearch", "Task",
                  "AskUserQuestion")
ASK_MAX_TURNS = 40


def ask_argv(settings: Settings | None = None) -> list[str]:
    """Code-question session (spec/agent.md §4.12): JSON output, ONLY ``Read``, ``Grep`` and ``Glob`` (``--tools``
    takes a comma-separated list on the pinned CLI; ``--disallowedTools`` is the belt to its braces), no MCP server,
    ``--setting-sources user`` (a repo's own ``.claude/settings.json`` — hooks, ``env``, permissions — never loads),
    no ``--permission-mode`` (the default mode refuses anything else in ``-p``), no plugin, no resume. The prompt
    goes on stdin."""
    settings = settings or get_settings()
    argv = claude_cmd(settings) + ["-p", "--output-format", "json", "--model", settings.ask_model]
    if settings.ask_effort:
        argv += ["--effort", settings.ask_effort]
    argv += ["--tools", ASK_TOOLS, "--disallowedTools", *ASK_DISALLOWED,
             "--max-turns", str(ASK_MAX_TURNS), "--setting-sources", "user", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}']
    return argv


def build_argv(mcp_config: str | Path, settings: Settings | None = None, *,
               resume_id: str | None = None, model: str | None = None,
               effort: str | None = None) -> list[str]:
    """Build/resume/repair session (spec/agent.md §4.3). Prompt goes on stdin.

    In ``slash`` harness mode the resolved harness dir is loaded with ``--plugin-dir`` so the
    ``/zero-shot-harness:zero-shot-build`` command exists in any workspace (the plugin may be
    installed project-scoped only — spike result, spec/agent.md §9).
    """
    settings = settings or get_settings()
    argv = claude_cmd(settings) + [
        "-p", "--output-format", "stream-json", "--verbose",
        "--permission-mode", "bypassPermissions",
        "--disallowedTools", "AskUserQuestion",
        "--mcp-config", str(mcp_config), "--strict-mcp-config",
    ]
    model = settings.build_model if model is None else model
    if model:
        argv += ["--model", model]
    effort = settings.build_effort if effort is None else effort
    if effort:
        argv += ["--effort", effort]
    if settings.harness_mode == "slash":
        hdir = resolve_harness_dir(settings)
        if hdir is not None:
            argv += ["--plugin-dir", str(hdir)]
    if resume_id:
        argv += ["--resume", resume_id]
    return argv


def mcp_config(build_id: str, token: str, settings: Settings | None = None,
               *, python: str | None = None, extra_env: Mapping[str, str] | None = None,
               answer_timeout_min: float | None = None) -> dict[str, Any]:
    """The ``.code0/mcp.json`` document (spec/agent.md §5). ``answer_timeout_min`` is the build's
    effective needs-you timeout (Phase 3); None → ``CODE0_ANSWER_TIMEOUT_MIN``."""
    settings = settings or get_settings()
    timeout = effective_answer_timeout_min(answer_timeout_min, settings)
    env = {"CODE0_API_URL": settings.effective_internal_url, "CODE0_BUILD_ID": build_id,
           "CODE0_BUILD_TOKEN": token, "CODE0_ANSWER_TIMEOUT_MIN": str(timeout)}
    if extra_env:
        env.update(extra_env)
    return {"mcpServers": {"code0": {"command": python or sys.executable,
                                     "args": ["-P", "-m", "code0.askbridge"], "env": env}}}


# ---- process helpers ---------------------------------------------------------------------------


def kill_process_group(proc: subprocess.Popen, grace_s: float = KILL_GRACE_S) -> None:
    """Terminate the child's whole process group: SIGTERM, SIGKILL after ``grace_s``; reap the child.

    CLI children are started with ``start_new_session=True``, so the child's pid is its group id.
    The group is signalled even when the child (the CLI) has already exited: whatever it left
    running — e.g. a dev server the harness started — is still in that group. A group that no
    longer exists is ignored. A child that is not its own group leader is killed alone, so a
    foreign group (possibly the caller's own) is never signalled.
    """
    proc.poll()  # reap an exited leader first: macOS answers EPERM for a zombie-only group
    try:
        own_group = os.getpgid(proc.pid) == proc.pid
    except ProcessLookupError:
        own_group = True  # leader gone; any survivors still carry its pid as their group id
    if not own_group:
        proc.kill()
    elif _signal_group(proc.pid, signal.SIGTERM) and not _wait_group_gone(proc, grace_s):
        _signal_group(proc.pid, signal.SIGKILL)
        _wait_group_gone(proc, grace_s)
    try:
        proc.wait(timeout=grace_s)
    except subprocess.TimeoutExpired:
        log.error("cli_unkillable", extra={"pid": proc.pid})


def _signal_group(pgid: int, sig: int) -> bool:
    """True if the signal reached a live member of the group."""
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):  # gone, or only zombies left (macOS: EPERM)
        return False
    return True


def _wait_group_gone(proc: subprocess.Popen, timeout_s: float) -> bool:
    deadline = time.monotonic() + timeout_s
    while True:
        proc.poll()  # keep the leader from lingering as a zombie member
        if not _signal_group(proc.pid, 0):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(GROUP_POLL_S)


def _close_pipes(*pipes: tuple[Any, threading.Thread | None]) -> None:
    """Close each pipe unless the thread that uses it is still running."""
    for pipe, user in pipes:
        if pipe is None or (user is not None and user.is_alive()):
            continue
        try:
            pipe.close()
        except OSError:  # e.g. flushing a prompt the dead CLI never read
            pass


def _log_call(kind: str, *, build_id: str | None, model: str | None, duration_ms: int,
              num_turns: int | None, is_error: bool, failure_kind: str | None,
              total_cost_usd: float | None) -> None:
    id_field = "ask_id" if kind == "ask" else "build_id"
    log.info("claude_call", extra={
        "kind": kind, id_field: build_id, "model": model, "duration_ms": duration_ms,
        "num_turns": num_turns, "is_error": is_error, "failure_kind": failure_kind,
        "total_cost_usd": total_cost_usd,
    })


def _model_of(envelope: dict[str, Any] | None) -> str | None:
    if not envelope:
        return None
    usage = envelope.get("modelUsage")
    if isinstance(usage, dict) and usage:
        return next(iter(usage))
    return envelope.get("model")


# ---- run_json ----------------------------------------------------------------------------------


@dataclass
class JsonResult:
    ok: bool                          # process ran, envelope parsed, not is_error
    envelope: dict[str, Any] | None
    result_text: str
    is_error: bool
    exit_code: int | None
    stderr_tail: str
    duration_ms: int
    session_id: str | None = None
    error: str | None = None          # cli_missing | timeout | bad_envelope | is_error | exit


def run_json(prompt: str, *, argv: list[str], cwd: Path, env: Mapping[str, str], kind: str,
             build_id: str | None = None, timeout_s: float = INTAKE_TIMEOUT_S) -> JsonResult:
    Path(cwd).mkdir(parents=True, exist_ok=True)
    ensure_onboarded(env)  # a fresh HOME + token alone → "Not logged in" without it (onboarding.py)
    start = time.monotonic()
    error: str | None = None
    envelope: dict[str, Any] | None = None
    stdout = stderr = ""
    exit_code: int | None = None
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, cwd=cwd, env=dict(env), text=True,
                                start_new_session=True)
    except FileNotFoundError:
        error = "cli_missing"
    else:
        try:
            stdout, stderr = proc.communicate(prompt, timeout=timeout_s)
        except subprocess.TimeoutExpired:
            error = "timeout"
            kill_process_group(proc)
            stdout, stderr = proc.communicate()
        finally:
            kill_process_group(proc)  # also on any other exception; reaps leftovers
        exit_code = proc.returncode
    if error is None:
        try:
            parsed = json.loads(stdout.strip().splitlines()[-1] if stdout.strip() else "")
            envelope = parsed if isinstance(parsed, dict) else None
        except (ValueError, IndexError):
            envelope = None
        if envelope is None:
            error = "bad_envelope" if exit_code == 0 else "exit"
    is_error = bool(envelope.get("is_error")) if envelope else True
    if error is None and is_error:
        error = "is_error"
    result_text = envelope.get("result", "") if envelope and isinstance(envelope.get("result"), str) \
        else ""
    duration_ms = int((time.monotonic() - start) * 1000)
    _log_call(kind, build_id=build_id, model=_model_of(envelope), duration_ms=duration_ms,
              num_turns=envelope.get("num_turns") if envelope else None, is_error=is_error,
              failure_kind=error, total_cost_usd=envelope.get("total_cost_usd") if envelope else None)
    return JsonResult(ok=error is None, envelope=envelope, result_text=result_text,
                      is_error=is_error, exit_code=exit_code,
                      stderr_tail="\n".join(stderr.splitlines()[-40:]), duration_ms=duration_ms,
                      session_id=envelope.get("session_id") if envelope else None, error=error)


# ---- run_stream --------------------------------------------------------------------------------


@dataclass
class StreamResult:
    exit_code: int | None
    init_event: dict[str, Any] | None
    result_event: dict[str, Any] | None
    session_id: str | None
    cancelled: bool
    cli_missing: bool
    stderr_tail: str
    duration_ms: int
    lines: int = 0
    pid: int | None = None
    extra: dict[str, Any] = field(default_factory=dict)


def run_stream(prompt: str, *, argv: list[str], cwd: Path, env: Mapping[str, str], kind: str,
               on_line: Callable[[str, dict[str, Any] | None], None] | None = None,
               should_cancel: Callable[[], bool] | None = None,
               on_start: Callable[[subprocess.Popen], None] | None = None,
               build_id: str | None = None) -> StreamResult:
    """Run a stream-json session to completion, calling ``on_line(raw, parsed_or_None)`` per line.

    ``should_cancel`` is polled every 2 s; when true the whole process group is terminated. If
    ``on_start`` or ``on_line`` raises, the group is terminated at once and the exception
    propagates (the CLI is never left blocked on a full stdout pipe). When the session ends, any
    process it left running in its group is terminated too.
    """
    ensure_onboarded(env)  # after any session-snapshot restore, before the CLI starts (onboarding.py)
    start = time.monotonic()
    try:
        proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, cwd=cwd, env=dict(env), text=True,
                                bufsize=1, start_new_session=True)
    except FileNotFoundError:
        duration_ms = int((time.monotonic() - start) * 1000)
        _log_call(kind, build_id=build_id, model=None, duration_ms=duration_ms, num_turns=None,
                  is_error=True, failure_kind="cli_missing", total_cost_usd=None)
        return StreamResult(None, None, None, None, False, True, "", duration_ms)
    stderr_tail: deque[str] = deque(maxlen=40)
    cancelled = threading.Event()
    done = threading.Event()

    def _stdin() -> None:
        try:
            assert proc.stdin is not None
            proc.stdin.write(prompt)
            proc.stdin.close()
        except (BrokenPipeError, OSError):
            pass

    def _stderr() -> None:
        assert proc.stderr is not None
        for line in proc.stderr:
            stderr_tail.append(line.rstrip("\n"))

    def _watch() -> None:
        while not done.wait(CANCEL_POLL_S):
            try:
                if should_cancel and should_cancel():
                    cancelled.set()
                    kill_process_group(proc)
                    return
            except Exception:  # noqa: BLE001 — a failing cancel probe must not kill the run
                log.warning("cancel_probe_failed", exc_info=True)

    stdin_writer = threading.Thread(target=_stdin, daemon=True)
    stderr_reader = threading.Thread(target=_stderr, daemon=True)
    threads = [stdin_writer, stderr_reader]
    if should_cancel:
        threads.append(threading.Thread(target=_watch, daemon=True))

    init_event = result_event = None
    session_id = None
    n = 0
    assert proc.stdout is not None
    try:
        if on_start:
            on_start(proc)
        for t in threads:
            t.start()
        for raw in proc.stdout:
            raw = raw.rstrip("\n")
            if not raw:
                continue
            n += 1
            try:
                parsed = json.loads(raw)
                if not isinstance(parsed, dict):
                    parsed = None
            except ValueError:
                parsed = None
            if parsed:
                if parsed.get("type") == "system" and parsed.get("subtype") == "init":
                    init_event = init_event or parsed
                elif parsed.get("type") == "result":
                    result_event = parsed
                session_id = parsed.get("session_id") or session_id
            if on_line:
                on_line(raw, parsed)
    except BaseException:
        kill_process_group(proc)  # don't wait on a CLI that may be blocked writing to us
        raise
    finally:
        exit_code = proc.wait()
        done.set()
        kill_process_group(proc)  # whatever the session left running (e.g. a dev server)
        for t in threads:
            if t.is_alive():
                t.join(timeout=KILL_GRACE_S)
        _close_pipes((proc.stdin, stdin_writer), (proc.stdout, None), (proc.stderr, stderr_reader))
    duration_ms = int((time.monotonic() - start) * 1000)
    is_error = result_event is None or bool(result_event.get("is_error"))
    _log_call(kind, build_id=build_id,
              model=(init_event or {}).get("model") or _model_of(result_event),
              duration_ms=duration_ms,
              num_turns=(result_event or {}).get("num_turns"), is_error=is_error,
              failure_kind="cancelled" if cancelled.is_set() else
              (None if not is_error else (result_event or {}).get("subtype", "no_result")),
              total_cost_usd=(result_event or {}).get("total_cost_usd"))
    return StreamResult(exit_code=exit_code, init_event=init_event, result_event=result_event,
                        session_id=session_id, cancelled=cancelled.is_set(), cli_missing=False,
                        stderr_tail="\n".join(stderr_tail), duration_ms=duration_ms, lines=n,
                        pid=proc.pid)
