"""Demo install/start/verify (spec/architecture.md → Interfaces, demos/launcher.py).

Snapshot = ``builds/<id>/repo.bundle`` (``git bundle create <file> --all`` of the build workspace,
HEAD → the branch to serve, normally ``main``). ``prepare`` clones it into ``dest`` with hooks and
the user's git config disabled and object fsck on, rejects symlinks that escape ``dest``, validates
``code0.json`` and runs ``uv sync --frozen`` into ``dest/.venv`` (the shared uv cache keeps repeat
installs fast). ``start`` launches the MVP in its own process group with a scrubbed env.

Phase 5 (M6): the server (uvicorn for asgi, gunicorn for wsgi) comes from the MVP's own lockfile —
``uv run --frozen --no-sync <server> …``, nothing fetched from PyPI at start. ``server_in_lock`` decides;
an MVP built before Phase 5 without it (only those: the worker's manifest check refuses new ones) gets
the pinned ``--with uvicorn==LEGACY_UVICORN`` / ``gunicorn==LEGACY_GUNICORN`` fallback and a
``demo action=legacy_server`` log line.

Path handling (verified by the fixture tests, see spec/architecture.md): uvicorn ``--root-path``
prefixes the root path onto every request path itself, so ASGI upstreams receive the path WITHOUT
``/apps/<id>``; gunicorn with ``SCRIPT_NAME`` requires the FULL path. ``upstream_path`` is the one
place that decides.

The same functions serve both the demo manager (``/apps/<id>/``) and the build worker
(``verify_snapshot``), so "verified" means "will be served".
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import time
import tomllib
import uuid
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from code0.config import get_settings
from code0.demos.manifest import Manifest, ManifestError
from code0.demos.manifest import load as load_manifest
from code0.logging import get_logger
from code0.storage.base import Storage, bundle_key

log = get_logger("code0.demos")

BUILD_ID_RE = re.compile(r"^b_[a-z2-7]{10}$")
INSTALL_TIMEOUT_S = 600
GIT_TIMEOUT_S = 120
# Pinned servers for pre-Phase-5 MVPs whose uv.lock has none (M6). Exact versions, never a range:
# uvicorn = the version in code0's own uv.lock at 5C; gunicorn (not a code0 dependency) = the version the
# old ``gunicorn>=22`` launch resolved to at 5C (the one tests/fixtures/mvp_flask now locks).
LEGACY_UVICORN = "0.55.0"
LEGACY_GUNICORN = "27.0.1"
SERVER_FOR_KIND = {"asgi": "uvicorn", "wsgi": "gunicorn"}
LOCK_MAX_BYTES = 4 * 1024 * 1024   # a bigger uv.lock counts as "no server in the lock" (never parsed)
_ABS_URL_RE = re.compile(r"""(?:href|src|action)\s*=\s*["'](/[^"'/][^"']*|/)["']""", re.I)


class PrepareError(Exception):
    """A snapshot could not be made runnable. ``status`` is the HTTP status for the demo page."""

    def __init__(self, reason: str, log_tail: str = "", status: int = 502):
        super().__init__(reason)
        self.reason = reason
        self.log_tail = log_tail
        self.status = status


class SnapshotMissing(PrepareError):
    def __init__(self, build_id: str):
        super().__init__("No demo for this build", "", 404)


class CommitNotFound(PrepareError):
    """(Phase 3) the commit to serve is not in the bundle → the "No demo for this build" page."""

    def __init__(self, ref: str):
        super().__init__("commit not found", "", 404)
        self.ref = ref


DemoUnavailable = CommitNotFound   # the name spec/architecture.md uses for prepare(ref=) misses
REF_RE = re.compile(r"^[0-9a-fA-F]{4,40}$")


class InstallError(PrepareError):
    def __init__(self, reason: str, log_tail: str):
        super().__init__(reason, log_tail, 503)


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
    kind: str = field(default="asgi")


# ---- small pure helpers -------------------------------------------------------------------------


def valid_build_id(build_id: str) -> bool:
    return bool(BUILD_ID_RE.fullmatch(build_id or ""))


def base_path(build_id: str) -> str:
    return f"/apps/{build_id}"


def upstream_path(kind: str, build_id: str, rel: str) -> str:
    """Path to request on the MVP for ``rel`` (a path relative to the base path, starting "/")."""
    if not rel.startswith("/"):
        rel = "/" + rel
    return rel if kind == "asgi" else base_path(build_id) + rel


def log_path(dir: Path) -> Path:
    dir = Path(dir)
    return dir.parent / f"{dir.name}.log"


def pid_path(dir: Path) -> Path:
    """``<dir>.pid`` = "<pgid> <port>" of the running demo, for the startup sweep."""
    dir = Path(dir)
    return dir.parent / f"{dir.name}.pid"


def _group_matches(pgid: int, port: int) -> bool:
    """True if a live process in group ``pgid`` has the demo's port in its command line — so a
    recycled pid after a reboot is never killed."""
    try:
        out = subprocess.run(["ps", "-A", "-o", "pgid=,command="], capture_output=True, text=True,
                             timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    mark = re.compile(rf"(--port {port}|127\.0\.0\.1:{port})(?!\d)")
    for line in out.splitlines():
        head, _, cmd = line.strip().partition(" ")
        if head == str(pgid) and mark.search(cmd):
            return True
    return False


def kill_recorded(dir: Path) -> bool:
    """Kill the process group recorded in ``<dir>.pid`` (a previous code0 run's demo) if it is
    still that demo. Returns True if a group was signalled."""
    try:
        pgid_s, port_s = pid_path(dir).read_text().split()
        pgid, port = int(pgid_s), int(port_s)
    except (OSError, ValueError):
        return False
    if pgid <= 1 or not _group_matches(pgid, port):
        return False
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        return False
    log.info("demo", extra={"build_id": Path(dir).name, "action": "stale_killed", "port": port,
                            "ms": 0})
    return True


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def uv_argv() -> list[str]:
    return shlex.split(get_settings().uv_bin)


def base_env() -> dict[str, str]:
    """The only parent variables a demo (or its install) ever sees. No CODE0_*, no tokens."""
    env = {k: os.environ[k] for k in ("PATH", "HOME", "LANG", "UV_CACHE_DIR") if os.environ.get(k)}
    env.setdefault("PATH", "/usr/bin:/bin")
    env.setdefault("LANG", "C.UTF-8")
    return env


def demo_env(build_id: str, dir: Path, port: int, kind: str) -> dict[str, str]:
    root = base_path(build_id)
    env = base_env()
    env.update({"ROOT_PATH": root, "BASE_PATH": root, "DATA_DIR": str(Path(dir) / "data"),
                "PORT": str(port), "PYTHONUNBUFFERED": "1"})
    if kind == "wsgi":
        env["SCRIPT_NAME"] = root
    return env


def _dep_entries(value) -> list[dict]:
    return [d for d in value if isinstance(d, dict) and isinstance(d.get("name"), str)] \
        if isinstance(value, list) else []


def _default_closure(packages: list) -> set[str]:
    """Names of every package ``uv sync --frozen`` installs by default: walked from the root project
    (``source = { editable|virtual = "." }``) through ``dependencies`` only — never the root's
    ``optional-dependencies`` (extras) or ``dev-dependencies`` (groups). A dependency entry that asks
    for extras (``{ name = "x", extra = ["standard"] }``) also pulls in x's
    ``optional-dependencies`` of those extras (uv installs them)."""
    by_name: dict[str, list[dict]] = {}
    roots: list[dict] = []
    for p in packages:
        if not isinstance(p, dict) or not isinstance(p.get("name"), str):
            continue
        by_name.setdefault(p["name"], []).append(p)
        src = p.get("source")
        if isinstance(src, dict) and (src.get("editable") == "." or src.get("virtual") == "."):
            roots.append(p)
    seen: set[str] = set()
    seen_extras: set[tuple[str, str]] = set()
    todo: list[dict] = []
    for root in roots:
        seen.add(root["name"])
        todo += _dep_entries(root.get("dependencies"))
    while todo:
        dep = todo.pop()
        name = dep["name"]
        extras = dep.get("extra") if isinstance(dep.get("extra"), list) else []
        if name not in seen:
            seen.add(name)
            for p in by_name.get(name, []):
                todo += _dep_entries(p.get("dependencies"))
        for extra in extras:
            if not isinstance(extra, str) or (name, extra) in seen_extras:
                continue
            seen_extras.add((name, extra))
            for p in by_name.get(name, []):
                optional = p.get("optional-dependencies")
                if isinstance(optional, dict):
                    todo += _dep_entries(optional.get(extra))
    return seen


def server_in_lock(dir: Path, kind: str) -> bool:
    """True when ``dir/uv.lock`` installs uvicorn (asgi) / gunicorn (wsgi) by default: the server is
    reachable from the root project's regular ``dependencies`` (directly or transitively), not only
    through an extra or a dependency group, which ``uv sync --frozen`` would leave out. A missing,
    symlinked, unreadable or malformed lock, one without a root project, or one over
    ``LOCK_MAX_BYTES`` (not parsed at all) → False.

    Blocking (file read + TOML parse): call it from a worker thread — the demo manager runs it on its
    own executor, never on the event loop."""
    server = SERVER_FOR_KIND.get(kind)
    lock = Path(dir) / "uv.lock"
    if server is None or lock.is_symlink() or not lock.is_file():
        return False
    try:
        with open(lock, "rb") as f:
            raw = f.read(LOCK_MAX_BYTES + 1)
        if len(raw) > LOCK_MAX_BYTES:
            return False
        data = tomllib.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return False
    packages = data.get("package")
    if not isinstance(packages, list):
        return False
    return server in _default_closure(packages)


def legacy_server(kind: str) -> str:
    """The pinned requirement a legacy MVP is started with (``uvicorn==…`` / ``gunicorn==…``)."""
    return f"uvicorn=={LEGACY_UVICORN}" if kind == "asgi" else f"gunicorn=={LEGACY_GUNICORN}"


def launch_argv(build_id: str, manifest: Manifest, port: int, legacy: bool = False) -> list[str]:
    """``uv run --frozen --no-sync <server> …`` with the server from the MVP's lock; ``legacy`` (no
    server in the lock, pre-Phase-5 MVPs only) adds ``--with <server>==<pinned>``."""
    run = uv_argv() + ["run", "--frozen", "--no-sync"]
    if legacy:
        run += ["--with", legacy_server(manifest.kind)]
    if manifest.kind == "asgi":
        return run + ["uvicorn", manifest.app, "--host", "127.0.0.1", "--port", str(port),
                      "--root-path", base_path(build_id)]
    return run + ["gunicorn", manifest.app, "--bind", f"127.0.0.1:{port}", "--access-logfile", "-"]


def _tail_text(text: str, lines: int = 20) -> str:
    return "\n".join(text.rstrip("\n").splitlines()[-lines:])


def _file_tail(path: Path, lines: int = 20) -> str:
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 64 * 1024))
            data = f.read()
    except OSError:
        return ""
    return _tail_text(data.decode("utf-8", "replace"), lines)


# ---- snapshot → runnable directory --------------------------------------------------------------


def _git(args: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess:
    env = base_env()
    env.update({"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
                "GIT_TERMINAL_PROMPT": "0"})
    argv = ["git", "-c", f"core.hooksPath={os.devnull}", "-c", "transfer.fsckObjects=true",
            "-c", "core.symlinks=true", "-c", "advice.detachedHead=false", *args]
    return subprocess.run(argv, cwd=cwd, env=env, capture_output=True, text=True,
                          timeout=GIT_TIMEOUT_S, check=False)


def check_tree(dest: Path) -> str | None:
    """Reject symlinks that resolve outside ``dest`` and non-regular files. ``None`` if clean."""
    root = Path(os.path.realpath(dest))
    for dirpath, dirnames, filenames in os.walk(dest, followlinks=False):
        dirnames[:] = [d for d in dirnames if not (Path(dirpath) == Path(dest) and d == ".git")]
        for name in list(dirnames) + filenames:
            p = Path(dirpath) / name
            if p.is_symlink():
                target = Path(os.path.realpath(p))
                if target != root and root not in target.parents:
                    return f"the snapshot contains a symlink pointing outside the app: {p.relative_to(dest)}"
    return None


def checkout_ref(dest: Path, ref: str) -> str:
    """Check out commit ``ref`` (a short or full sha) detached in the clone at ``dest``. Returns the
    full sha. Anything that is not a hex sha, or not a commit in the bundle → CommitNotFound."""
    if not REF_RE.fullmatch(ref or ""):
        raise CommitNotFound(ref)
    rev = _git(["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], cwd=dest)
    full = rev.stdout.strip()
    if rev.returncode != 0 or not re.fullmatch(r"[0-9a-f]{40,64}", full):
        raise CommitNotFound(ref)
    co = _git(["checkout", "--quiet", "--detach", full], cwd=dest)
    if co.returncode != 0:
        raise PrepareError("the commit could not be checked out", _tail_text(co.stdout + co.stderr))
    return full


def extract(build_id: str, storage: Storage, dest: Path, ref: str | None = None) -> None:
    """Fetch ``repo.bundle`` and check it out into ``dest`` (replaced if present): HEAD (``main``),
    or (Phase 3) commit ``ref`` detached."""
    if not valid_build_id(build_id):
        raise PrepareError("invalid build id", "", 404)
    dest = Path(dest)
    if dest.exists() or dest.is_symlink():
        shutil.rmtree(dest, ignore_errors=True)
    dest.parent.mkdir(parents=True, exist_ok=True)
    bundle = dest.parent / f".{dest.name}.{uuid.uuid4().hex[:8]}.bundle"
    try:
        if not storage.get_file(bundle_key(build_id), bundle):
            raise SnapshotMissing(build_id)
        out = _git(["clone", "--quiet", "--no-hardlinks", str(bundle), str(dest)])
        if out.returncode != 0:
            raise PrepareError("the repo snapshot could not be unpacked",
                               _tail_text(out.stdout + out.stderr))
        if _git(["rev-parse", "--verify", "--quiet", "HEAD"], cwd=dest).returncode != 0:
            # bundle without a usable HEAD: fall back to main, then master
            for branch in ("main", "master"):
                co = _git(["checkout", "--quiet", branch], cwd=dest)
                if co.returncode == 0:
                    break
            else:
                if ref is None:
                    raise PrepareError("the repo snapshot has no HEAD and no main branch", "")
        if ref is not None:
            try:
                checkout_ref(dest, ref)
            except PrepareError:
                shutil.rmtree(dest, ignore_errors=True)
                raise
    finally:
        bundle.unlink(missing_ok=True)
    problem = check_tree(dest)
    if problem:
        shutil.rmtree(dest, ignore_errors=True)
        raise PrepareError(problem, "")


def install(dest: Path) -> None:
    """``uv sync --frozen`` into ``dest/.venv``; output to the demo log. Raises InstallError."""
    lp = log_path(dest)
    argv = uv_argv() + ["sync", "--frozen", "--no-progress"]
    try:
        with open(lp, "ab") as logf:
            logf.write(f"$ {shlex.join(argv)}\n".encode())
            logf.flush()
            proc = subprocess.run(argv, cwd=dest, env=base_env(), stdout=logf,
                                  stderr=subprocess.STDOUT, timeout=INSTALL_TIMEOUT_S, check=False)
    except subprocess.TimeoutExpired as exc:
        raise InstallError("installing the demo's dependencies timed out", _file_tail(lp)) from exc
    except OSError as exc:
        raise InstallError(f"could not run uv ({exc.strerror})", _file_tail(lp)) from exc
    if proc.returncode != 0:
        raise InstallError("installing the demo's dependencies failed", _file_tail(lp))


def prepare(build_id: str, storage: Storage, dest: Path, ref: str | None = None) -> Manifest:
    """Clone the bundle into ``dest`` (checking out commit ``ref`` detached instead of ``main`` when
    given) and run ``uv sync --frozen``. Raises PrepareError (CommitNotFound for an unknown ref)."""
    started = time.monotonic()
    extract(build_id, storage, dest, ref=ref)
    log_path(dest).unlink(missing_ok=True)
    try:
        manifest = load_manifest(dest)
    except ManifestError as exc:
        raise PrepareError(str(exc), "", 502) from exc
    install(dest)
    log.info("demo", extra={"build_id": build_id, "action": "prepared", "port": None, "ref": ref,
                            "ms": int((time.monotonic() - started) * 1000)})
    return manifest


# ---- process lifecycle --------------------------------------------------------------------------


def start(build_id: str, dir: Path, manifest: Manifest, port: int,
          legacy: bool | None = None) -> DemoProcess:
    """Spawn the MVP. ``legacy`` = no server in the lock (``not server_in_lock(dir, kind)``): the demo
    manager decides it off the event loop and passes it in; ``None`` (the worker's ``verify_snapshot``,
    already in a thread) decides it here — the same rule, so verified = served."""
    dir = Path(dir)
    (dir / "data").mkdir(parents=True, exist_ok=True)
    if legacy is None:
        legacy = not server_in_lock(dir, manifest.kind)
    if legacy:
        log.info("demo", extra={"build_id": build_id, "action": "legacy_server", "port": port, "ms": 0,
                                "server": legacy_server(manifest.kind)})
        argv = launch_argv(build_id, manifest, port, True)
    else:
        argv = launch_argv(build_id, manifest, port)
    with open(log_path(dir), "ab") as logf:
        logf.write(f"$ {shlex.join(argv)}\n".encode())
        logf.flush()
        popen = subprocess.Popen(argv, cwd=dir, env=demo_env(build_id, dir, port, manifest.kind),
                                 stdin=subprocess.DEVNULL, stdout=logf, stderr=subprocess.STDOUT,
                                 start_new_session=True)
    pid_path(dir).write_text(f"{popen.pid} {port}\n")
    log.info("demo", extra={"build_id": build_id, "action": "spawned", "port": port, "ms": 0})
    return DemoProcess(build_id=build_id, port=port, popen=popen, dir=dir, kind=manifest.kind)


def health_url(proc: DemoProcess, manifest: Manifest) -> str:
    return f"http://127.0.0.1:{proc.port}{upstream_path(manifest.kind, proc.build_id, manifest.health_path)}"


def wait_healthy(proc: DemoProcess, manifest: Manifest, timeout_s: float = 60) -> bool:
    """Poll ``health_path`` until HTTP 200; False on timeout or if the process exits."""
    url = health_url(proc, manifest)
    deadline = time.monotonic() + timeout_s
    with httpx.Client(timeout=2.0, follow_redirects=False, trust_env=False) as client:
        while time.monotonic() < deadline:
            if proc.popen.poll() is not None:
                return False
            try:
                if client.get(url).status_code == 200:
                    return True
            except httpx.HTTPError:
                pass
            time.sleep(0.2)
    return False


def log_tail(proc: DemoProcess, lines: int = 20) -> str:
    return _file_tail(log_path(proc.dir), lines)


def stop(proc: DemoProcess, grace_s: float = 5.0) -> None:
    """SIGTERM the process group, SIGKILL after ``grace_s``. Safe to call twice."""
    popen = proc.popen
    # start_new_session=True made the child a group leader: its pid IS the group id, even after uv
    # itself exited (os.getpgid would raise then and the server left in the group would survive).
    pgid = popen.pid
    # An already-exiting group answers ESRCH (ProcessLookupError) — or, on macOS, EPERM
    # (PermissionError) once its leader is a zombie: both mean "already gone".
    try:
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        popen.wait(timeout=grace_s)
    except subprocess.TimeoutExpired:
        pass
    try:  # the group may still hold the server even after uv itself exited
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        popen.wait(timeout=grace_s)
    except subprocess.TimeoutExpired:  # pragma: no cover
        log.error("demo_stop_failed", extra={"build_id": proc.build_id, "pid": popen.pid})


def absolute_link_problem(build_id: str, html_text: str) -> str | None:
    """An ``href/src/action="/…"`` outside the base path breaks under the proxy."""
    prefix = base_path(build_id) + "/"
    for m in _ABS_URL_RE.finditer(html_text):
        url = m.group(1)
        if not (url + "/").startswith(prefix):
            return (f'the home page links to "{url}", an absolute URL outside {prefix} — use relative '
                    "URLs or url_for so links work under the base path")
    return None


def verify_snapshot(build_id: str, storage: Storage) -> VerifyResult:
    """From repo.bundle: clone to temp, install, start on a free port, GET health_path and "/", stop."""
    started = time.monotonic()
    work = get_settings().data_path / "tmp" / f"verify-{build_id}-{uuid.uuid4().hex[:8]}"
    dest = work / "repo"
    proc: DemoProcess | None = None
    try:
        try:
            manifest = prepare(build_id, storage, dest)
        except PrepareError as exc:
            return VerifyResult(False, exc.reason, exc.log_tail or _file_tail(log_path(dest)))
        proc = start(build_id, dest, manifest, free_port())
        if not wait_healthy(proc, manifest, timeout_s=60):
            exited = proc.popen.poll() is not None
            reason = (f"the app exited (code {proc.popen.returncode}) before answering"
                      if exited else "the app did not answer HTTP 200")
            return VerifyResult(False, f"{reason} at {base_path(build_id)}{manifest.health_path}",
                                log_tail(proc))
        url = f"http://127.0.0.1:{proc.port}{upstream_path(manifest.kind, build_id, '/')}"
        try:
            with httpx.Client(timeout=10.0, follow_redirects=False, trust_env=False) as c:
                home = c.get(url, headers={"Accept": "text/html"})
        except httpx.HTTPError as exc:
            return VerifyResult(False, f"GET {base_path(build_id)}/ failed ({exc.__class__.__name__})",
                                log_tail(proc))
        if home.status_code != 200:
            return VerifyResult(False, f"GET {base_path(build_id)}/ returned HTTP {home.status_code}"
                                       " (the home page must answer 200 without login)", log_tail(proc))
        if "html" in home.headers.get("content-type", ""):
            problem = absolute_link_problem(build_id, home.text)
            if problem:
                return VerifyResult(False, problem, log_tail(proc))
        log.info("demo", extra={"build_id": build_id, "action": "verified", "port": proc.port,
                                "ms": int((time.monotonic() - started) * 1000)})
        return VerifyResult(True, None, log_tail(proc))
    except Exception as exc:  # noqa: BLE001 — verification must always return a result
        log.error("demo_verify_error", extra={"build_id": build_id}, exc_info=True)
        return VerifyResult(False, f"code0 could not run the demo check ({exc.__class__.__name__})",
                            log_tail(proc) if proc else "")
    finally:
        if proc is not None:
            stop(proc)
        shutil.rmtree(work, ignore_errors=True)
