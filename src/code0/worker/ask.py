"""The code-question worker: ``python -m code0.worker ask <ask_id>`` (also ``python -m code0 worker ask <id>``);
Round 2 R4, slice R4-D, spec/agent.md §4.12.

A short, slot-free execution that reads ONE snapshot of a repository and answers ONE question, never inside the
service (repo text is untrusted and the service holds code0's secrets). It imports no database code (the §4.9
rule) and holds no GitHub token, no bridge token and no code0 setting but what the claim hands it:

1. pop ``CODE0_ASK_CLAIM`` and redeem it at ``POST /internal/asks/<id>/claim`` (refused → exit 1);
2. download the snapshot grant into ``{CODE0_DATA_DIR}/asks/<id>/tree.tar.gz`` and ``extract_tree`` it **safely**
   into ``…/repo/`` (regular files and directories only; no symlink, hard link, device, absolute or ``..`` path);
3. run the Claude CLI (``cli.ask_argv`` — only Read, Grep and Glob) with its cwd in the extracted tree and the
   scrubbed env of §4.2 (no ``CODE0_*``, no API keys, no GitHub-like name);
4. the answer is the text between the last ``CODE0_ANSWER_BEGIN`` and the following ``CODE0_ANSWER_END`` (else the
   whole result); ``cited_files`` keeps the files it names that exist in the snapshot;
5. ``POST /internal/asks/<id>/answer`` — ``{answer, files}`` or ``{failure_kind, resets_at?}`` — and remove the
   working directory. The service redacts and clips the answer; nothing here is trusted by it.
"""

from __future__ import annotations

import os
import re
import shutil
import signal
import sys
import tarfile
import time
from pathlib import Path
from typing import Any

import httpx

from code0 import prompts
from code0.claude import cli, limits
from code0.logging import get_logger
from code0.usertext import strip_user_tags
from code0.worker import failures
from code0.worker.api import ApiError, AskApi, AskClaim, ApiGone, ApiRefused

log = get_logger("code0.worker.ask")

CLAIM_ENV = "CODE0_ASK_CLAIM"
MAX_MEMBERS = 50_000
MAX_BYTES = 1024 ** 3                      # extracted
DOWNLOAD_TIMEOUT_S = 300.0
TOO_BIG = "This repository is too big to read here."
ANSWER_BEGIN, ANSWER_END = "CODE0_ANSWER_BEGIN", "CODE0_ANSWER_END"
ANSWER_SEND_MAX = 20_000                   # the service takes ≤ 20 000 and clips to 3000
CITED_MAX = 20
_CHUNK = 64 * 1024
USAGE = "usage: python -m code0.worker ask <ask_id>"


class ExtractError(Exception):
    """The snapshot cannot be extracted. ``too_big`` → the ``too_big`` failure; otherwise ``internal``."""

    def __init__(self, message: str, *, too_big: bool = False):
        super().__init__(message)
        self.too_big = too_big


# ---- safe extraction ------------------------------------------------------------------------------------------


def _target(root: Path, name: str) -> Path | None:
    """The path ``name`` names under ``root``, or ``None`` when it is absolute, has a ``..`` part or a NUL."""
    if not name or "\x00" in name or name.startswith(("/", "\\")) or "\\" in name:
        return None
    parts = [p for p in name.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        return None
    if parts[0] in (".claude", ".mcp.json"):     # defence in depth: the CLI must never see a repo's own config
        return None
    return root.joinpath(*parts)


def extract_tree_stats(archive: Path, dest: Path) -> tuple[int, int]:
    """Extract ``archive`` into ``dest`` → ``(written, skipped)``. Only regular files and directories are written;
    a symlink, hard link, device or FIFO, an absolute path or one with a ``..`` part is skipped (and counted).
    More than ``MAX_MEMBERS`` members, or more than ``MAX_BYTES`` bytes actually written, →
    ``ExtractError(TOO_BIG)``. Permissions are never taken from the archive."""
    dest.mkdir(parents=True, exist_ok=True)
    root = dest.resolve()
    written = skipped = seen = total = 0
    try:
        with tarfile.open(archive, "r:gz") as tar:
            for member in tar:
                seen += 1
                if seen > MAX_MEMBERS:
                    raise ExtractError(TOO_BIG, too_big=True)
                if not (member.isreg() or member.isdir()):
                    skipped += 1
                    continue
                target = _target(root, member.name)
                if target is None:
                    skipped += 1
                    continue
                try:
                    if member.isdir():
                        target.mkdir(parents=True, exist_ok=True)
                        written += 1
                        continue
                    target.parent.mkdir(parents=True, exist_ok=True)
                    if not target.parent.resolve().is_relative_to(root) or target.is_symlink():
                        skipped += 1
                        continue
                    src = tar.extractfile(member)
                    if src is None:
                        skipped += 1
                        continue
                    with src, open(target, "wb") as out:
                        while True:
                            chunk = src.read(_CHUNK)
                            if not chunk:
                                break
                            total += len(chunk)
                            if total > MAX_BYTES:
                                raise ExtractError(TOO_BIG, too_big=True)
                            out.write(chunk)
                    written += 1
                except (FileExistsError, NotADirectoryError, IsADirectoryError):
                    skipped += 1
    except ExtractError:
        raise
    except (tarfile.TarError, EOFError, OSError, ValueError) as e:
        raise ExtractError(f"the snapshot could not be read ({e.__class__.__name__})") from None
    if skipped:
        log.info("ask_extract_skipped", extra={"skipped": skipped, "written": written})
    return written, skipped


def extract_tree(archive: Path, dest: Path) -> int:
    """``extract_tree_stats`` → the number of members written."""
    return extract_tree_stats(archive, dest)[0]


# ---- the answer -----------------------------------------------------------------------------------------------

_FILE_RE = re.compile(r"(?<![A-Za-z0-9_./-])([A-Za-z0-9_./-]+\.[A-Za-z0-9]+)(?::(\d{1,7}))?(?![A-Za-z0-9_])")


def extract_answer(result_text: str) -> str:
    """The text between the last ``CODE0_ANSWER_BEGIN`` and the following ``CODE0_ANSWER_END``, else the whole text."""
    text = result_text or ""
    start = text.rfind(ANSWER_BEGIN)
    if start >= 0:
        after = text[start + len(ANSWER_BEGIN):]
        end = after.find(ANSWER_END)
        if end >= 0:
            return after[:end].strip()
    return text.strip()


def cited_files(answer: str, repo_dir: Path) -> list[dict[str, Any]]:
    """Backticked or bare ``path.ext[:line]`` tokens of ``answer`` that name an existing regular file under
    ``repo_dir`` (no symlink out of it): the first 20, de-duplicated by path, each with its line when given."""
    root = Path(repo_dir).resolve()
    found: dict[str, int | None] = {}
    for m in _FILE_RE.finditer(answer or ""):
        raw, line = m.group(1), m.group(2)
        path = raw[2:] if raw.startswith("./") else raw
        if not path or path.startswith("/") or ".." in path.split("/"):
            continue
        if path not in found:
            candidate = root / path
            try:
                if not candidate.is_file() or candidate.is_symlink() or not candidate.resolve().is_relative_to(root):
                    continue
            except OSError:
                continue
            if len(found) >= CITED_MAX:
                break
            found[path] = None
        if found[path] is None and line is not None and int(line) >= 1:
            found[path] = int(line)
    return [{"path": p, "line": n} for p, n in found.items()]


# ---- the session ----------------------------------------------------------------------------------------------


def _download(url: str, headers: dict[str, str], dest: Path, max_bytes: int) -> None:
    """GET the snapshot grant into ``dest`` (≤ ``max_bytes``, ≤ ``DOWNLOAD_TIMEOUT_S``)."""
    deadline = time.monotonic() + DOWNLOAD_TIMEOUT_S
    last: Exception | None = None
    for attempt in range(3):
        try:
            with httpx.Client(timeout=30.0, follow_redirects=False) as client, \
                    client.stream("GET", url, headers=headers) as r:
                if r.status_code >= 500:
                    raise httpx.HTTPError(f"HTTP {r.status_code}")
                if r.status_code != 200:
                    raise OSError(f"snapshot download refused (HTTP {r.status_code})")
                total = 0
                with open(dest, "wb") as out:
                    for chunk in r.iter_bytes(_CHUNK):
                        total += len(chunk)
                        if total > max_bytes:
                            raise ExtractError(TOO_BIG, too_big=True)
                        if time.monotonic() > deadline:
                            raise OSError("snapshot download timed out")
                        out.write(chunk)
            return
        except httpx.HTTPError as e:
            last = e
            if time.monotonic() > deadline:
                break
            time.sleep(min(2.0 ** attempt, 5.0))
    raise OSError(f"snapshot download failed ({last.__class__.__name__ if last else 'error'})")


def _cli_env(settings, claim: AskClaim) -> dict[str, str]:
    """§4.2: no ``CODE0_*``, no API keys, no code0 venv — and no GitHub-like name either."""
    env = cli.child_env("", settings, credential_env=claim.claude_env)
    return {k: v for k, v in env.items()
            if "GITHUB" not in k.upper() and k.upper() not in ("GH_TOKEN", "GH_HOST", "GH_ENTERPRISE_TOKEN")}


def render_prompt(claim: AskClaim) -> str:
    a = claim.ask
    return prompts.render("ask_code", repo=a.repo_full_name, base_branch=a.base_branch,
                          base_sha=a.base_sha[:12], question=strip_user_tags(a.question).strip())


def _limit_signal(res: cli.JsonResult, tz: str | None) -> limits.LimitSignal | None:
    candidates = []
    if res.envelope:
        candidates.append(res.envelope)
    if res.stderr_tail or res.result_text:
        candidates.append({"type": "result", "is_error": True,
                           "result": "\n".join(filter(None, [res.result_text, res.stderr_tail]))})
    for ev in candidates:
        sig = limits.detect(ev, tz=tz)
        if sig is not None and sig.kind == "limit":
            return sig
    return None


def outcome_of(res: cli.JsonResult, repo_dir: Path, settings) -> dict[str, Any]:
    """The ``answer`` request body for a finished CLI call."""
    if res.error == "timeout":
        return {"failure_kind": "timeout"}
    if res.error == "cli_missing":
        return {"failure_kind": "internal"}
    sig = _limit_signal(res, getattr(settings, "tz", None))
    if sig is not None:
        body: dict[str, Any] = {"failure_kind": "usage_limit"}
        if sig.resets_at is not None:
            body["resets_at"] = sig.resets_at.isoformat()
        return body
    if not res.ok:
        if failures.AUTH_RE.search(f"{res.result_text}\n{res.stderr_tail}"):
            return {"failure_kind": "auth"}
        return {"failure_kind": "crashed"}
    answer = extract_answer(res.result_text)
    if not answer:
        return {"failure_kind": "crashed"}
    answer = answer[:ANSWER_SEND_MAX]
    return {"answer": answer, "files": cited_files(answer, repo_dir)}


def _session(claim: AskClaim, work: Path, settings) -> dict[str, Any]:
    """Download, extract and ask. → the ``answer`` request body (never raises for an expected failure)."""
    archive = work / "tree.tar.gz"
    repo_dir = work / "repo"
    try:
        _download(claim.tree.url, claim.tree.headers, archive, settings.repo_max_mb * 1024 * 1024)
        extract_tree(archive, repo_dir)
    except ExtractError as e:
        return {"failure_kind": "too_big" if e.too_big else "internal"}
    except OSError:
        log.error("ask_snapshot_failed", extra={"ask_id": claim.ask.id}, exc_info=True)
        return {"failure_kind": "internal"}
    finally:
        archive.unlink(missing_ok=True)
    cfg = claim.config
    argv_settings = settings.model_copy(update={"ask_model": cfg.ask_model, "ask_effort": cfg.ask_effort})
    argv = cli.ask_argv(argv_settings)
    if cfg.max_turns != cli.ASK_MAX_TURNS:
        argv[argv.index("--max-turns") + 1] = str(int(cfg.max_turns))
    res = cli.run_json(render_prompt(claim), argv=argv, cwd=repo_dir, env=_cli_env(settings, claim), kind="ask",
                       build_id=claim.ask.id, timeout_s=cfg.session_timeout_s)
    return outcome_of(res, repo_dir, settings)


def run_ask(ask_id: str) -> int:
    """Run one code question → the process exit code (0: the outcome — an answer or a failure — was recorded)."""
    claim_code = os.environ.pop(CLAIM_ENV, "")
    for name in ("CODE0_BUILD_CLAIM", "CODE0_BUILD_TOKEN", "CODE0_BUILD_TOKEN_SOURCE"):
        os.environ.pop(name, None)
    from code0.config import ConfigError, get_settings, set_process_role
    from code0.logging import setup_logging

    set_process_role("worker")
    try:
        settings = get_settings()
    except (ConfigError, ValueError) as e:
        msg = str(e).splitlines()[0] if str(e) else e.__class__.__name__
        print(f"refusing to start: {msg}", file=sys.stderr)
        return 2
    setup_logging(settings.log_level)
    import logging

    for name in ("httpx", "httpcore"):      # signed storage URLs are short-lived capabilities
        logging.getLogger(name).setLevel(logging.WARNING)
    if not claim_code:
        print(f"refusing to answer {ask_id}: no claim code ({CLAIM_ENV})", file=sys.stderr)
        return 1

    def _terminate(signum, _frame):
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGTERM, _terminate)
    signal.signal(signal.SIGINT, _terminate)
    api = AskApi(settings.effective_internal_url, ask_id)
    try:
        try:
            claim = api.ask_claim(claim_code)
        except ApiRefused:
            print(f"refusing to answer {ask_id}: claim refused", file=sys.stderr)
            return 1
        except ApiError as e:
            log.error("ask_claim_failed", extra={"ask_id": ask_id, "error": e.__class__.__name__})
            print(f"refusing to answer {ask_id}: could not claim it ({e.__class__.__name__})", file=sys.stderr)
            return 1
        finally:
            claim_code = ""
        work = settings.data_path / "asks" / ask_id
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        try:
            try:
                body = _session(claim, work, settings)
            except Exception:  # noqa: BLE001 — anything unexpected is the ``internal`` failure
                log.error("ask_session_failed", extra={"ask_id": ask_id}, exc_info=True)
                body = {"failure_kind": "internal"}
            signal.signal(signal.SIGTERM, signal.SIG_DFL)
            try:
                api.answer(body)
            except ApiGone:
                log.info("ask_answer_gone", extra={"ask_id": ask_id})     # the sweep ended it first
            except ApiError as e:
                log.error("ask_answer_failed", extra={"ask_id": ask_id, "error": e.__class__.__name__})
                return 1
        finally:
            shutil.rmtree(work, ignore_errors=True)
        log.info("ask_done", extra={"ask_id": ask_id, "answered": "answer" in body,
                                    "failure_kind": body.get("failure_kind")})
        return 0
    finally:
        api.close()


__all__ = ["run_ask", "extract_tree", "extract_tree_stats", "cited_files", "extract_answer", "ExtractError",
           "outcome_of", "render_prompt"]
