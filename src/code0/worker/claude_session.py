"""Claude session snapshot for resume-from-checkpoint (spec/agent.md §4.6).

The Claude CLI keeps a session's transcript at
``<config>/projects/<encoded cwd>/<session_id>.jsonl`` plus an optional sibling directory
``<session_id>/`` (sub-agent transcripts, large tool results). ``<config>`` is ``$CLAUDE_CONFIG_DIR``
or ``~/.claude``; ``<encoded cwd>`` is the real path of the session's cwd with every character outside
``[A-Za-z0-9]`` replaced by ``-`` (``/data/workspaces/b-x1`` → ``-data-workspaces-b-x1``).

``pack`` writes a ``.tar.gz`` holding **only** that transcript and that directory (regular files; no
symlinks, no other sessions, never ``.credentials.json``, ``settings*.json``, memory or other
projects). ``unpack`` restores it under the project dir matching the (new) workspace cwd, accepting
only members named ``<session_id>.jsonl`` / ``<session_id>/…`` — so ``claude --resume <session_id>``
started in that cwd finds it.
"""

from __future__ import annotations

import os
import re
import shutil
import tarfile
from pathlib import Path

from code0.logging import get_logger

log = get_logger("code0.worker")

SESSION_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,127}$")
MAX_MEMBER_BYTES = 512 * 1024 * 1024


def config_dir() -> Path:
    value = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
    return Path(value).expanduser() if value else Path.home() / ".claude"


def encode_project(cwd: str | Path) -> str:
    return re.sub(r"[^A-Za-z0-9]", "-", os.path.realpath(str(cwd)))


def project_dir(cwd: str | Path, config: Path | None = None) -> Path:
    return (config or config_dir()) / "projects" / encode_project(cwd)


def valid_session_id(session_id: str | None) -> bool:
    return bool(session_id) and SESSION_ID_RE.match(session_id or "") is not None


def find_transcript(session_id: str, cwd: str | Path, config: Path | None = None) -> Path | None:
    """The transcript for ``session_id``: the cwd's project dir first, else any project dir (the CLI
    shortens very long encoded names; session ids are UUIDs, so a match elsewhere is that session)."""
    if not valid_session_id(session_id):
        return None
    config = config or config_dir()
    direct = project_dir(cwd, config) / f"{session_id}.jsonl"
    if direct.is_file() and not direct.is_symlink():
        return direct
    projects = config / "projects"
    if projects.is_dir():
        for p in sorted(projects.glob(f"*/{session_id}.jsonl")):
            if p.is_file() and not p.is_symlink():
                return p
    return None


def signature(session_id: str | None, cwd: str | Path) -> tuple | None:
    """Cheap change marker (path, size, mtime of the transcript); None if there is none."""
    if not session_id:
        return None
    path = find_transcript(session_id, cwd)
    if path is None:
        return None
    st = path.stat()
    return (str(path), st.st_size, st.st_mtime_ns)


def pack(session_id: str, cwd: str | Path, dest: Path, config: Path | None = None) -> bool:
    """Write ``dest`` (tar.gz) with the session's transcript + sibling dir; False if no transcript."""
    transcript = find_transcript(session_id, cwd, config)
    if transcript is None:
        return False
    base = transcript.parent
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tarfile.open(dest, "w:gz") as tar:
        tar.add(transcript, arcname=f"{session_id}.jsonl", recursive=False)
        sub = base / session_id
        if sub.is_dir() and not sub.is_symlink():
            for root, dirs, files in os.walk(sub, followlinks=False):
                dirs[:] = sorted(d for d in dirs if not (Path(root) / d).is_symlink())
                for name in sorted(files):
                    f = Path(root) / name
                    if f.is_symlink() or not f.is_file():
                        continue
                    tar.add(f, arcname=f"{session_id}/{f.relative_to(sub).as_posix()}",
                            recursive=False)
    return True


def _member_ok(member: tarfile.TarInfo, session_id: str) -> bool:
    name = member.name
    if not member.isfile() or member.size > MAX_MEMBER_BYTES:
        return False
    if name.startswith("/") or "\\" in name or "\x00" in name:
        return False
    parts = name.split("/")
    if any(p in ("", ".", "..") for p in parts):
        return False
    return name == f"{session_id}.jsonl" or (parts[0] == session_id and len(parts) > 1)


def unpack(src: Path, session_id: str, cwd: str | Path, config: Path | None = None) -> Path | None:
    """Restore the snapshot under the project dir for ``cwd``; returns the transcript path or None."""
    if not valid_session_id(session_id):
        return None
    target = project_dir(cwd, config)
    target.mkdir(parents=True, exist_ok=True)
    os.chmod(target, 0o700)
    stale = target / session_id
    if stale.is_dir() and not stale.is_symlink():
        shutil.rmtree(stale)
    try:
        with tarfile.open(src, "r:gz") as tar:
            for member in tar:
                if not _member_ok(member, session_id):
                    log.warning("session_snapshot_member_skipped", extra={"member": member.name[:200]})
                    continue
                out = target / member.name
                out.parent.mkdir(parents=True, exist_ok=True)
                f = tar.extractfile(member)
                if f is None:
                    continue
                with f, open(out, "wb") as w:
                    shutil.copyfileobj(f, w)
                os.chmod(out, 0o600)
    except (tarfile.TarError, OSError, EOFError):
        log.warning("session_snapshot_unreadable", exc_info=True)
        return None
    transcript = target / f"{session_id}.jsonl"
    return transcript if transcript.is_file() else None
