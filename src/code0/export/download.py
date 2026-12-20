"""Download repo — ``GET /api/builds/{id}/download.zip`` (spec/api.md → Phase 4, spec/architecture.md
→ "GitHub export and download").

The zip is the working tree of the build's HEAD (``main``) under ``<slug>/`` — the same content as
``git archive --format=zip --prefix=<slug>/ HEAD`` — built here from git objects so the guards are
ours, not git's:

- the bundle is cloned bare with ``transfer.fsckObjects`` and hooks off (no checkout: nothing from
  the repo is ever written to disk as files);
- ``git ls-tree -r -l -z HEAD`` lists blobs with their sizes **before** a byte is streamed: totals over
  ``DOWNLOAD_MAX_BYTES`` / ``DOWNLOAD_MAX_FILES`` → 409 "too big";
- only regular files go in: symlinks (mode 120000) and submodules are left out; a path that is
  absolute, has ``..``/``.``/empty parts, a backslash, a control char or a drive letter is left out
  (zip-slip), as are ``.git`` parts and the top-level ``.code0/``;
- blobs are read through one ``git cat-file --batch`` process in 64 KiB chunks and written straight
  into a streaming ``ZipFile`` whose output is yielded as it is produced — no file is held in memory
  whole and nothing is buffered beyond one chunk's compressed output;
- at most ``MAX_CONCURRENT`` downloads at once per process (503 "try again" beyond that); the temp
  clone is removed when the stream ends, fails or is abandoned.
"""

from __future__ import annotations

import re
import shutil
import subprocess
import threading
import time
import uuid
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

from code0.builds import code
from code0.config import Settings, get_settings
from code0.db.models import Build
from code0.errors import AppError
from code0.logging import get_logger
from code0.storage import StorageError

from .service import git_env, run_git, slugify

log = get_logger("code0.export.download")

DOWNLOAD_MAX_BYTES = 512 * 1024 * 1024   # uncompressed total
DOWNLOAD_MAX_FILES = 50_000
CHUNK = 64 * 1024
MAX_CONCURRENT = 4
CLONE_TIMEOUT_S = 120
LIST_TIMEOUT_S = 60

NO_CODE = "This build has no code to download yet."
TOO_BIG = "This repo is too big to download here."
BUSY = "Too many downloads are running right now. Try again in a minute."
BROKEN = "This build's code snapshot could not be unpacked."
STORAGE_DOWN = "code0 couldn't read this build's code. Try again in a minute."

_slots = threading.BoundedSemaphore(MAX_CONCURRENT)

_BAD_CHARS = re.compile(r"[\x00-\x1f\x7f\\]")
_DRIVE = re.compile(r"^[A-Za-z]:")


def safe_path(path: str) -> bool:
    """A repo path that can't escape the zip's ``<slug>/`` folder on any unzip tool."""
    if not path or path.startswith("/") or _BAD_CHARS.search(path) or _DRIVE.match(path):
        return False
    parts = path.split("/")
    return not any(p in ("", ".", "..") or p.lower() == ".git" for p in parts)


@dataclass
class Entry:
    path: str
    mode: str
    sha: str
    size: int


@dataclass
class Prepared:
    work: Path
    repo: Path
    prefix: str
    filename: str
    entries: list[Entry]
    date_time: tuple[int, int, int, int, int, int]
    skipped: int = 0
    _done: bool = field(default=False, repr=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def cleanup(self) -> None:
        """Idempotent: remove the temp clone and free the slot."""
        with self._lock:
            if self._done:
                return
            self._done = True
        shutil.rmtree(self.work, ignore_errors=True)
        _slots.release()


def parse_ls_tree(raw: bytes) -> tuple[list[Entry], int]:
    """``git ls-tree -r -l -z`` output → (regular-file entries that are safe, number skipped)."""
    entries: list[Entry] = []
    skipped = 0
    for record in raw.split(b"\0"):
        if not record:
            continue
        meta, _, path_b = record.partition(b"\t")
        bits = meta.split()
        if len(bits) != 4:
            skipped += 1
            continue
        mode, kind, sha, size = (b.decode("ascii", "replace") for b in bits)
        path = path_b.decode("utf-8", "replace")
        if kind != "blob" or mode not in ("100644", "100755") or not size.isdigit():
            skipped += 1          # symlinks (120000), submodules (commit), anything odd
            continue
        if not safe_path(path) or path == ".code0" or path.startswith(".code0/"):
            skipped += 1
            continue
        entries.append(Entry(path=path, mode=mode, sha=sha, size=int(size)))
    return entries, skipped


def prepare(build: Build, storage, settings: Settings | None = None) -> Prepared:
    """Fetch + clone the bundle and list HEAD. Raises ``AppError`` (404 / 409 / 503)."""
    settings = settings or get_settings()
    if not _slots.acquire(blocking=False):
        raise AppError("unavailable", BUSY, status=503, detail={"reason": "busy"})
    tmp_root = settings.data_path / "tmp"
    work = tmp_root / f"download-{uuid.uuid4().hex}"
    ok = False
    try:
        work.mkdir(parents=True)
        bundle = work / "repo.bundle"
        try:
            # 5H (H2): the build's code key — its repo.bundle, else a revision's base.bundle
            key = None if build.status == "intake" else code.code_key(None, build, storage)
            found = key is not None and storage.get_file(key, bundle)
        except (StorageError, OSError):
            log.error("download_bundle_fetch_failed", extra={"build_id": build.id}, exc_info=True)
            raise AppError("unavailable", STORAGE_DOWN, status=503) from None
        if not found:
            raise AppError("not_found", NO_CODE)
        repo = work / "repo.git"
        env = git_env(work)
        try:
            out = run_git(["git", "clone", "--bare", "--quiet", "--no-hardlinks", str(bundle),
                           str(repo)], cwd=work, env=env, timeout=CLONE_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            raise AppError("unavailable", BROKEN, status=503) from None
        bundle.unlink(missing_ok=True)
        if out.returncode != 0:
            log.warning("download_clone_failed", extra={"build_id": build.id})
            raise AppError("conflict", BROKEN, detail={"reason": "bad_snapshot"})
        head = None
        for ref in ("HEAD", "refs/heads/main", "refs/heads/master"):
            rev = run_git(["git", "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"],
                          cwd=repo, env=env, timeout=30)
            if rev.returncode == 0 and re.fullmatch(r"[0-9a-f]{40,64}", rev.stdout.strip()):
                head = rev.stdout.strip()
                break
        if head is None:
            raise AppError("not_found", NO_CODE)
        listing = subprocess.run(["git", "ls-tree", "-r", "-l", "-z", "--full-tree", head], cwd=repo,
                                 env=env, capture_output=True, timeout=LIST_TIMEOUT_S, check=False,
                                 stdin=subprocess.DEVNULL)
        if listing.returncode != 0:
            raise AppError("conflict", BROKEN, detail={"reason": "bad_snapshot"})
        entries, skipped = parse_ls_tree(listing.stdout)
        total = sum(e.size for e in entries)
        if total > DOWNLOAD_MAX_BYTES or len(entries) > DOWNLOAD_MAX_FILES:
            raise AppError("conflict", TOO_BIG, detail={"reason": "too_big", "bytes": total,
                                                         "files": len(entries)})
        ct = run_git(["git", "log", "-1", "--format=%ct", head], cwd=repo, env=env, timeout=30)
        try:
            ts = time.gmtime(max(int(ct.stdout.strip()), 315532800))   # zip dates start in 1980
        except ValueError:
            ts = time.gmtime()
        slug = slugify(build.title, fallback=build.id.replace("_", "-"))[:60].strip("-") or "app"
        prep = Prepared(work=work, repo=repo, prefix=f"{slug}/",
                        filename=f"{slug}-r{build.revision or 1}.zip", entries=entries,
                        date_time=tuple(ts[:6]), skipped=skipped)
        ok = True
        log.info("download_prepared", extra={"build_id": build.id, "files": len(entries),
                                             "bytes": total, "skipped": skipped})
        return prep
    finally:
        if not ok:
            shutil.rmtree(work, ignore_errors=True)
            _slots.release()


class _Sink:
    """A write-only, unseekable file for ``ZipFile``: collects bytes until ``drain()``."""

    def __init__(self) -> None:
        self._parts: list[bytes] = []

    def write(self, data) -> int:
        b = bytes(data)
        if b:
            self._parts.append(b)
        return len(b)

    def flush(self) -> None:
        pass

    def drain(self) -> bytes:
        out = b"".join(self._parts)
        self._parts.clear()
        return out


def _read_exact(stream, n: int) -> Iterator[bytes]:
    left = n
    while left > 0:
        chunk = stream.read(min(CHUNK, left))
        if not chunk:
            raise OSError("git cat-file ended early")
        left -= len(chunk)
        yield chunk


def stream_zip(prep: Prepared) -> Iterator[bytes]:
    """Yield the zip bytes for ``prep``; always cleans up (also when the consumer stops early)."""
    proc = None
    try:
        sink = _Sink()
        proc = subprocess.Popen(["git", "cat-file", "--batch"], cwd=prep.repo,
                                env=git_env(prep.work), stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        with zipfile.ZipFile(sink, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for e in prep.entries:
                proc.stdin.write(f"{e.sha}\n".encode("ascii"))
                proc.stdin.flush()
                header = proc.stdout.readline().split()
                if len(header) != 3 or header[1] != b"blob":
                    raise OSError("git cat-file gave an unexpected answer")
                size = int(header[2])
                info = zipfile.ZipInfo(prep.prefix + e.path, date_time=prep.date_time)
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = (0o100755 if e.mode == "100755" else 0o100644) << 16
                with zf.open(info, "w", force_zip64=size > 0x7FFFFFFF) as dst:
                    for chunk in _read_exact(proc.stdout, size):
                        dst.write(chunk)
                        data = sink.drain()
                        if data:
                            yield data
                proc.stdout.read(1)   # the LF after each object
                data = sink.drain()
                if data:
                    yield data
        tail = sink.drain()
        if tail:
            yield tail
    finally:
        if proc is not None:
            try:
                proc.stdin.close()
            except OSError:
                pass
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=10)
        prep.cleanup()


def cleanup_stale(settings: Settings | None = None, older_than_s: float = 3600) -> int:
    """Remove ``download-*`` / ``export-*`` temp dirs left by a crash (called at startup)."""
    settings = settings or get_settings()
    tmp_root = settings.data_path / "tmp"
    removed = 0
    if not tmp_root.is_dir():
        return 0
    now = time.time()
    for p in tmp_root.iterdir():
        if p.name.startswith(("download-", "export-")) and p.is_dir() and not p.is_symlink():
            try:
                if now - p.stat().st_mtime > older_than_s:
                    shutil.rmtree(p, ignore_errors=True)
                    removed += 1
            except OSError:
                continue
    return removed


__all__ = ["prepare", "stream_zip", "safe_path", "parse_ls_tree", "cleanup_stale", "Prepared",
           "DOWNLOAD_MAX_BYTES", "DOWNLOAD_MAX_FILES"]
