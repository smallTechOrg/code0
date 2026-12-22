"""Code questions: the service side (Round 2 R4, slice R4-D; spec/architecture.md → "Code questions" and "Answer
hygiene", spec/agent.md §4.12, spec/api.md → "Internal — code questions").

A question is **not** a build: it holds no login-pool slot and starts at once. ``start_ask`` checks the limits, borrows
the person's ``github:read`` token, checks the repo, makes (or reuses) the snapshot ``asks/<id>/tree.tar.gz``, writes
the ``code_asks`` row and starts the worker execution ``worker ask <id>`` (``runner.start(…, command="ask")``). The
worker redeems the one-time claim (``record_claim``), reads the snapshot with Read/Grep/Glob only and posts its answer
(``record_answer``), which is redacted and clipped here before anyone sees it. ``sweep`` fails questions that were not
answered 900 s after creation; ``prune`` deletes rows and snapshots after 24 h.

A usage limit hit by a question is NOT written to the shared ``claude_pool_status`` row (builds detect the same limit
themselves; the pre-check before the next question reads the row builds maintain).
"""

from __future__ import annotations

import asyncio
import re
import threading
import time
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import quote

from sqlalchemy import delete, func, select, update

from code0.builds import worker_ops
from code0.claude import limits, policy
from code0.config import get_settings
from code0.db.engine import session_scope
from code0.db.models import (
    AskStatus,
    ClaudeState,
    CodeAsk,
    FailureKind,
    User,
    new_ask_id,
    utcnow,
)
from code0.errors import AppError
from code0.github import access
from code0.github.exchange import SCOPE_READ, access_error
from code0.export.github import GitHubError
from code0.logging import get_logger
from code0.repo import clone
from code0.repo.service import NOT_FOUND_REPO, REPO_RE, clean_text
from code0.storage import get_storage
from code0.storage.base import ask_tree_key
from code0.storage.grants import grant_ask_tree, grant_dict
from code0.timefmt import resume_label
from code0.tokens import hash_token, new_token

if TYPE_CHECKING:  # pragma: no cover
    from sqlalchemy.orm import Session

log = get_logger("code0.asks")

ASK_WAIT_S = 170.0             # how long ``ask_code`` waits inside its call (Zer0's MCP timeout is 240 s)
ASK_DEADLINE_S = 900           # a question not answered this long after creation fails (``sweep``)
ASK_SESSION_S = 420            # the worker's CLI timeout, sent in the claim
ASK_MAX_TURNS = 40
ANSWER_MAX = 3000
TENANT_OPEN_MAX = 2
PROCESS_OPEN_MAX = 4
TENANT_HOURLY_MAX = 30
REUSE_WINDOW = timedelta(hours=24)
RETENTION = timedelta(hours=24)
CLAIM_TTL_S = 15 * 60
TREE_GRANT_TTL_S = 900
POLL_S = 2.0
QUESTION_MIN, QUESTION_MAX = 5, 2000
QUESTION_RAW_MAX = 4 * QUESTION_MAX
FILES_MAX = 20
PATH_MAX = 300
ANSWER_BODY_MAX = 20_000
RESET_AHEAD_MAX = timedelta(days=8)       # a reported reset time is clamped to [now, now + 8 days]

BUSY = "code0 is answering other code questions for your team right now. Try again in a minute."
HOURLY = f"Your team has asked code0 {TENANT_HOURLY_MAX} code questions in the last hour. Try again later."
START_FAILED = "code0 couldn't start reading the repository. Try again in a minute."
DEADLINE = "code0 couldn't answer in time. Try again in a minute."
FAILURE_KINDS = ("usage_limit", "auth", "timeout", "too_big", "crashed", "internal")
_EXECUTION_RE = worker_ops._EXECUTION_RE


class ClaimRefused(Exception):
    """The claim is not valid (wrong, used or expired code; the question not queued; another execution)."""


# ---- validation ---------------------------------------------------------------------------------------------


def _question_error(n: int) -> AppError:
    return AppError("validation", f"Ask the question in {QUESTION_MIN}–{QUESTION_MAX} characters.",
                    detail={"field": "question", "length": n})


def validate_question(raw: Any) -> str:
    """5–2000 characters after trimming and ``strip_user_tags`` (a raw text over 4× the maximum is refused before
    any cleaning, so the tag strip stays bounded)."""
    if not isinstance(raw, str):
        raise AppError("validation", "Ask a question about the code.", detail={"field": "question"})
    if len(raw) > QUESTION_RAW_MAX:
        raise _question_error(len(raw))
    question = clean_text(raw)
    if not QUESTION_MIN <= len(question) <= QUESTION_MAX:
        raise _question_error(len(question))
    return question


# ---- answer hygiene -----------------------------------------------------------------------------------------

_PATTERNS = tuple(re.compile(p) for p in (
    r"sk-ant-[A-Za-z0-9_-]{10,}",
    r"ghs_[A-Za-z0-9]{20,}",
    r"gh[pousr]_[A-Za-z0-9]{20,}",
    r"github_pat_[A-Za-z0-9_]{20,}",
    r"z0d_[A-Za-z0-9_-]{20,}",
    r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}",
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----",
))
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def redact(text: str, secrets: Sequence[str]) -> str:
    """``[redacted]`` for every secret value of 16+ characters and every token-shaped string, then control
    characters (but newlines) removed. The caller clips."""
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n").replace("\t", "    ")
    text = _CONTROL.sub("", text)
    for value in sorted({s for s in secrets if isinstance(s, str) and len(s) >= 16}, key=len, reverse=True):
        text = text.replace(value, "[redacted]")
    for pattern in _PATTERNS:
        text = pattern.sub("[redacted]", text)
    return text


def _pool_secrets(pool: str) -> list[str]:
    """The Claude credential values of the pool (never logged); an unreadable store just adds nothing."""
    from code0.claude.credentials import get_credential_provider

    try:
        return [str(v) for v in get_credential_provider().env_for_pool(pool).values()]
    except Exception:  # noqa: BLE001 — the token-shaped patterns still apply
        return []


def _clean_path(path: Any) -> str | None:
    if not isinstance(path, str) or not path or len(path) > PATH_MAX:
        return None
    if path.startswith("/") or "\\" in path or "\x00" in path or ".." in path.split("/"):
        return None
    return path


def _clean_files(raw: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        path = _clean_path(item.get("path"))
        line = item.get("line")
        if path is None:
            continue
        if isinstance(line, bool) or not (line is None or isinstance(line, int)):
            line = None
        if isinstance(line, int) and line < 1:
            line = None
        out.append({"path": path, "line": line})
        if len(out) >= FILES_MAX:
            break
    return out


# ---- failure sentences -----------------------------------------------------------------------------------------


def failure_sentence(kind: str, resets_at: datetime | None = None) -> str:
    """spec/agent.md §4.12's table."""
    from code0.worker import failures

    if kind == "usage_limit":
        if resets_at is None:
            return "code0's Claude login hit its usage limit — try again later."
        return ("code0's Claude login hit its usage limit — try again after ~"
                f"{resume_label(resets_at, get_settings().tz)}.")
    if kind == "auth":
        return failures.sentence(FailureKind.auth)
    return {
        "timeout": "code0 couldn't answer within 7 minutes. Ask a narrower question.",
        "too_big": "This repository is too big to read here.",
        "crashed": "code0 couldn't answer this time. Try again in a minute.",
        "internal": "code0 couldn't answer this time. Try again in a minute.",
        "deadline": DEADLINE,
        "start_failed": START_FAILED,
    }[kind]


def _parse_reset(value: Any, now: datetime) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return min(max(parsed, now), now + RESET_AHEAD_MAX)


def _fail(ask: CodeAsk, kind: str, now: datetime, resets_at: datetime | None = None) -> None:
    ask.status = AskStatus.failed.value
    ask.failure_kind = kind
    ask.error = failure_sentence(kind, resets_at)
    ask.answer = None
    ask.finished_at = now
    ask.claim_hash = None
    ask.claim_expires_at = None
    if ask.token_hash and not ask.token_hash.startswith(RETIRED):
        ask.token_hash = RETIRED + ask.token_hash


RETIRED = "retired:"


# ---- the runner (a seam for tests: ``set_runner``) ---------------------------------------------------------------

_runner: Any = None


def set_runner(runner: Any) -> None:
    """Tests: install a runner (``None`` restores ``get_runner()``)."""
    global _runner
    _runner = runner


def get_asks_runner() -> Any:
    if _runner is not None:
        return _runner
    from code0.builds.runner import get_runner

    return get_runner()


# ---- limits -------------------------------------------------------------------------------------------------

_process_lock = threading.Lock()
_mine: set[str] = set()          # questions started by this process (counted while open)
_snapshotting = 0                # snapshots in progress in this process (no row yet)
_snapshotting_by_tenant: dict[str, int] = {}


def _lock_tenant(session: Session, tenant: str) -> None:
    session.execute(select(func.pg_advisory_xact_lock(func.hashtext(f"code0.ask:{tenant}"))))


def _open_rows(session: Session, tenant: str, now: datetime) -> int:
    return session.execute(
        select(func.count()).select_from(CodeAsk).where(
            CodeAsk.tenant == tenant, CodeAsk.status.in_([AskStatus.queued.value, AskStatus.running.value]),
            CodeAsk.created_at > now - timedelta(seconds=ASK_DEADLINE_S))).scalar_one()


def _process_open(session: Session, now: datetime) -> int:
    with _process_lock:
        mine = list(_mine)
        extra = _snapshotting
    if not mine:
        return extra
    open_ids = set(session.execute(
        select(CodeAsk.id).where(CodeAsk.id.in_(mine), CodeAsk.status.in_([AskStatus.queued.value,
                                                                              AskStatus.running.value]),
                                 CodeAsk.created_at > now - timedelta(seconds=ASK_DEADLINE_S))).scalars())
    with _process_lock:
        _mine.intersection_update(open_ids | (set(_mine) - set(mine)))
    return len(open_ids) + extra


def _check_limits(session: Session, tenant: str, now: datetime) -> None:
    _lock_tenant(session, tenant)
    with _process_lock:
        in_progress = _snapshotting_by_tenant.get(tenant, 0)
    if _open_rows(session, tenant, now) + in_progress >= TENANT_OPEN_MAX or _process_open(session, now) >= PROCESS_OPEN_MAX:
        raise AppError("conflict", BUSY, detail={"reason": "asks_busy"})
    _check_hourly(session, tenant, now)


def _check_hourly(session: Session, tenant: str, now: datetime) -> None:
    hour = session.execute(select(func.count()).select_from(CodeAsk).where(
        CodeAsk.tenant == tenant, CodeAsk.created_at > now - timedelta(hours=1))).scalar_one()
    if hour >= TENANT_HOURLY_MAX:
        raise AppError("conflict", HOURLY, detail={"reason": "asks_hourly"})


def _check_pool(session: Session, pool: str, now: datetime) -> None:
    status = limits.read_pool_status(session, pool, now)
    if status["state"] == ClaudeState.limited and status["resets_at"]:
        resets = datetime.fromisoformat(status["resets_at"])
        if resets > now:
            raise AppError("conflict", "code0's Claude login is at its usage limit until "
                           f"~{resume_label(resets, get_settings().tz)}. Try again then.",
                           detail={"reason": "claude_limited"})


# ---- start ----------------------------------------------------------------------------------------------------


def _resolve_repo(repo: str, account: str | None) -> str:
    from code0.zer0.repo_tools import resolve_repo

    return resolve_repo(repo, account)


def _reuse_finder(tenant: str, repo_id: int, now: datetime):
    def find(sha: str) -> str | None:
        storage = get_storage()
        with session_scope() as s:
            ids = list(s.execute(
                select(CodeAsk.id).where(CodeAsk.tenant == tenant, CodeAsk.repo_id == repo_id,
                                         CodeAsk.base_sha == sha, CodeAsk.created_at > now - REUSE_WINDOW)
                .order_by(CodeAsk.created_at.desc()).limit(5)).scalars())
        for ask_id in ids:
            try:
                if storage.exists(ask_tree_key(ask_id)):
                    return ask_id
            except Exception:  # noqa: BLE001 — a storage hiccup just means "no reuse"
                continue
        return None

    return find


def precheck(session: Session, tenant: str) -> policy.LoginDecision:
    """The team's Claude login (the policy's sentence) and its pool's usage limit — before any Zer0 or GitHub call."""
    decision = policy.require_login(tenant, "ask")
    _check_pool(session, decision.pool, utcnow())
    return decision


def start_ask(session: Session, user: User, repo: str, question: str) -> CodeAsk:
    """Check, snapshot and create a code question, then start its worker (module doc). Raises ``AppError`` or
    ``GitHubAccessError``. The session's transaction is committed after the checks (no connection is held during
    the snapshot); the returned row is committed and detached."""
    global _snapshotting
    settings = get_settings()
    question = validate_question(question)
    now = utcnow()
    decision = precheck(session, user.tenant)
    _check_limits(session, user.tenant, now)
    tenant, user_id, pool = user.tenant, user.id, decision.pool
    with _process_lock:          # counted from the moment the limits passed (still under the tenant lock)
        _snapshotting += 1
        _snapshotting_by_tenant[tenant] = _snapshotting_by_tenant.get(tenant, 0) + 1
    client = None
    stored = False
    ask_id = new_ask_id()
    storage = get_storage()
    try:
        token = access.get_access(settings).borrow(session, user, [SCOPE_READ])
        repo = _resolve_repo(repo, token.account) if not REPO_RE.match(repo or "") else repo.strip()
        client = access.client_for(token, settings)
        session.commit()
        try:
            info = client.get_repo(repo)
        except GitHubError as e:
            log.warning("github", extra={"op": "get_repo", "tenant": tenant, "repo": repo, "status": e.code})
            raise access_error("unavailable" if e.code == "unavailable" else "refused") from None
        if info is None or not token.account or info.owner.lower() != token.account.lower():
            log.info("ask_repo_not_in_team", extra={"tenant": tenant, "repo": repo})
            raise AppError("not_found", NOT_FOUND_REPO)
        if info.archived:
            raise AppError("conflict", "This repository is archived.", detail={"reason": "repo_archived"})
        if info.size_kb == 0:
            raise clone.empty()
        if info.size_kb > settings.repo_max_mb * 1024:
            raise clone.too_big(settings.repo_max_mb)
        tree = clone.snapshot_tree(client, info, ask_id, storage, settings,
                                   reuse_from=_reuse_finder(tenant, info.id, now))
        stored = True
        with session_scope() as s2:
            _lock_tenant(s2, tenant)
            now2 = utcnow()
            if _open_rows(s2, tenant, now2) >= TENANT_OPEN_MAX:     # raced during the snapshot
                raise AppError("conflict", BUSY, detail={"reason": "asks_busy"})
            _check_hourly(s2, tenant, now2)
            code = new_token()
            s2.add(CodeAsk(
                id=ask_id, tenant=tenant, user_id=user_id, repo_full_name=info.full_name, repo_id=info.id,
                repo_url=info.html_url, base_branch=tree.base_branch, base_sha=tree.base_sha,
                question=question, status=AskStatus.queued.value, claude_pool=pool,
                claim_hash=worker_ops.hash_claim(code),
                claim_expires_at=utcnow() + timedelta(seconds=CLAIM_TTL_S), files=[]))
        stored = False
    finally:
        with _process_lock:
            _snapshotting -= 1
            left = _snapshotting_by_tenant.get(tenant, 1) - 1
            if left > 0:
                _snapshotting_by_tenant[tenant] = left
            else:
                _snapshotting_by_tenant.pop(tenant, None)
        close = getattr(client, "close", None)
        if close is not None:
            close()
        if stored:
            clone.discard_tree(storage, ask_id)
    with _process_lock:
        _mine.add(ask_id)
    log.info("ask_started", extra={"ask_id": ask_id, "tenant": tenant, "repo": info.full_name,
                                   "user_id": str(user_id), "reused": tree.reused})
    _start_worker(ask_id, code)
    with session_scope() as s3:
        ask = s3.get(CodeAsk, ask_id)
        s3.expunge(ask)
    return ask


def _start_worker(ask_id: str, code: str) -> None:
    from code0.builds.runner import RunnerError

    env = {"CODE0_ASK_CLAIM": code, "CODE0_STORAGE": "service",
           "CODE0_INTERNAL_URL": get_settings().effective_internal_url}
    try:
        ref = get_asks_runner().start(ask_id, env, command="ask")
    except (RunnerError, OSError) as e:
        log.error("ask_start_failed", extra={"ask_id": ask_id, "error": e.__class__.__name__})
        with session_scope() as s:
            ask = s.get(CodeAsk, ask_id, with_for_update=True)
            if ask is not None and ask.status == AskStatus.queued.value:
                _fail(ask, "start_failed", utcnow())
        raise AppError("unavailable", START_FAILED, status=503, detail={"reason": "ask_start_failed"}) from None
    with session_scope() as s:
        s.execute(update(CodeAsk).where(CodeAsk.id == ask_id, CodeAsk.runner_ref.is_(None)).values(runner_ref=ref))
    log.info("ask_worker_started", extra={"ask_id": ask_id, "runner_ref": ref})


# ---- reading ------------------------------------------------------------------------------------------------


def file_url(ask: CodeAsk, path: str, line: int | None) -> str:
    """``<repo_url>/blob/<base_sha>/<path>`` (each path segment percent-encoded) + ``#L<line>`` when cited."""
    quoted = "/".join(quote(part, safe="") for part in path.split("/"))
    url = f"{ask.repo_url.rstrip('/')}/blob/{ask.base_sha}/{quoted}"
    return f"{url}#L{line}" if line else url


def describe(session: Session, ask: CodeAsk) -> dict[str, Any]:
    """The ``get_status`` / ``ask_code`` shape of a question (never the claim, the token or the runner ref)."""
    files = [{"path": f["path"], "line": f.get("line"), "url": file_url(ask, f["path"], f.get("line"))}
             for f in (ask.files or []) if isinstance(f, dict) and f.get("path")]
    created = ask.created_at
    return {"id": ask.id, "kind": "ask", "repo": ask.repo_full_name, "question": ask.question,
            "status": ask.status, "answer": ask.answer if ask.status == AskStatus.answered.value else None,
            "files": files if ask.status == AskStatus.answered.value else [], "base_sha": ask.base_sha,
            "error": ask.error if ask.status == AskStatus.failed.value else None,
            "created_at": created.astimezone(UTC).isoformat() if created else None}


def load_for_person(session: Session, tenant: str, user_id: Any, ask_id: str) -> CodeAsk | None:
    """A question by (``tenant``, ``user_id``, ``id``) — the asker only; every miss is ``None``."""
    if not isinstance(ask_id, str) or not re.fullmatch(r"a_[a-z2-7]{10}", ask_id):
        return None
    return session.execute(select(CodeAsk).where(CodeAsk.id == ask_id, CodeAsk.tenant == tenant,
                                                 CodeAsk.user_id == user_id)).scalar_one_or_none()


def _read_final(ask_id: str) -> CodeAsk | None:
    with session_scope() as s:
        ask = s.get(CodeAsk, ask_id)
        if ask is not None:
            s.expunge(ask)
        return ask


async def wait_for(ask_id: str, deadline_monotonic: float) -> CodeAsk | None:
    """Poll the question every ``POLL_S`` until it is answered or failed, or ``deadline_monotonic`` passes →
    the (detached) row as last read."""
    while True:
        ask = await asyncio.to_thread(_read_final, ask_id)
        if ask is None or ask.status in (AskStatus.answered.value, AskStatus.failed.value):
            return ask
        left = deadline_monotonic - time.monotonic()
        if left <= 0:
            return ask
        await asyncio.sleep(min(POLL_S, left))


# ---- the worker's side: claim and answer -------------------------------------------------------------------------


def record_claim(session: Session, ask_id: str, code: str, execution: Any) -> dict[str, Any]:
    """Redeem the one-time claim (spec/api.md). Raises ``ClaimRefused`` (→ 403) or an ``AppError`` 503 (the
    credential store can't be read; the claim stays redeemable)."""
    from code0.claude.credentials import NoClaudeLogin, get_credential_provider
    from code0.tenants.store import CredentialStoreError

    ask = session.get(CodeAsk, ask_id, with_for_update=True)
    if ask is None or not code or not worker_ops.claim_matches(ask.claim_hash, code):
        raise ClaimRefused("bad claim")
    now = utcnow()
    reason = None
    if ask.claim_expires_at is None or ask.claim_expires_at <= now:
        reason = "expired"
    elif ask.status != AskStatus.queued.value:
        reason = "not_queued"
    elif not isinstance(execution, str) or not _EXECUTION_RE.match(execution):
        reason = "bad_execution"
    elif not worker_ops.ref_matches(ask.runner_ref, execution):
        reason = "other_execution"
    if reason is not None:
        log.warning("ask_claim_refused", extra={"ask_id": ask_id, "reason": reason})
        raise ClaimRefused(reason)
    try:
        claude_env = dict(get_credential_provider().env_for_pool(ask.claude_pool))
    except NoClaudeLogin:
        _fail(ask, "auth", now)
        session.commit()
        log.warning("ask_claim_refused", extra={"ask_id": ask_id, "reason": "no_claude_login"})
        raise ClaimRefused("no_claude_login") from None
    except CredentialStoreError as e:
        log.error("ask_claim_store_error", extra={"ask_id": ask_id, "reason": e.code})
        raise AppError("unavailable", "code0 couldn't read this team's Claude login. Try again shortly.",
                       status=503, detail={"reason": e.code}) from None
    settings = get_settings()
    token = new_token()
    ask.token_hash = hash_token(token)
    ask.claim_hash = None
    ask.claim_expires_at = None
    ask.status = AskStatus.running.value
    ask.started_at = now
    grant = grant_ask_tree(get_storage(), ask.id, base_url=settings.effective_internal_url, ttl_s=TREE_GRANT_TTL_S)
    tree = grant_dict(grant)
    log.info("ask_claimed", extra={"ask_id": ask_id, "execution": execution,
                                   "claude_env": sorted(claude_env)})   # names only
    return {
        "token": token,
        "ask": {"id": ask.id, "repo_full_name": ask.repo_full_name, "base_branch": ask.base_branch,
                "base_sha": ask.base_sha, "question": ask.question},
        "claude_env": claude_env,
        "config": {"ask_model": settings.ask_model, "ask_effort": settings.ask_effort, "max_turns": ASK_MAX_TURNS,
                   "session_timeout_s": ASK_SESSION_S, "internal_url": settings.effective_internal_url},
        "tree": {"url": tree["url"], "headers": tree["headers"], "expires_at": tree["expires_at"]},
    }


def validate_answer_payload(payload: Any) -> dict[str, Any]:
    """The worker's ``answer`` body, checked. → ``{"answer", "files"}`` or ``{"failure_kind", "resets_at"}``."""
    if not isinstance(payload, dict):
        raise AppError("validation", "Send {answer, files} or {failure_kind}.")
    kind = payload.get("failure_kind")
    if kind is not None:
        if kind not in FAILURE_KINDS:
            raise AppError("validation", "Unknown failure_kind.")
        return {"failure_kind": kind, "resets_at": payload.get("resets_at")}
    answer = payload.get("answer")
    if not isinstance(answer, str) or len(answer) > ANSWER_BODY_MAX:
        raise AppError("validation", f"answer must be text of at most {ANSWER_BODY_MAX} characters.")
    files = payload.get("files", [])
    if not isinstance(files, list) or len(files) > FILES_MAX:
        raise AppError("validation", f"files must be a list of at most {FILES_MAX}.")
    return {"answer": answer, "files": files}


def record_answer(session: Session, ask: CodeAsk, payload: dict[str, Any]) -> None:
    """Store the worker's outcome on the (locked, running) question: hygiene first, then ``answered`` / ``failed``,
    ``finished_at``, the token retired."""
    now = utcnow()
    body = validate_answer_payload(payload)
    if "failure_kind" in body:
        _fail(ask, body["failure_kind"], now, _parse_reset(body.get("resets_at"), now))
        log.info("ask_failed", extra={"ask_id": ask.id, "failure_kind": body["failure_kind"]})
        return
    text = redact(body["answer"], _pool_secrets(ask.claude_pool)).strip()[:ANSWER_MAX].rstrip()
    ask.answer = text or "(empty answer)"
    ask.files = _clean_files(body["files"])
    ask.status = AskStatus.answered.value
    ask.error = None
    ask.failure_kind = None
    ask.finished_at = now
    if ask.token_hash and not ask.token_hash.startswith(RETIRED):
        ask.token_hash = RETIRED + ask.token_hash
    log.info("ask_answered", extra={"ask_id": ask.id, "chars": len(ask.answer), "files": len(ask.files)})


# ---- sweep and prune ------------------------------------------------------------------------------------------


def sweep(now: datetime | None = None) -> int:
    """Fail every ``queued`` / ``running`` question older than ``ASK_DEADLINE_S`` (``deadline``) and stop its
    execution. → how many."""
    now = now or utcnow()
    cutoff = now - timedelta(seconds=ASK_DEADLINE_S)
    with session_scope() as s:
        ids = list(s.execute(select(CodeAsk.id).where(
            CodeAsk.status.in_([AskStatus.queued.value, AskStatus.running.value]),
            CodeAsk.created_at < cutoff)).scalars())
    refs: list[str] = []
    n = 0
    for ask_id in ids:
        with session_scope() as s:
            ask = s.get(CodeAsk, ask_id, with_for_update=True)
            if ask is None or ask.status not in (AskStatus.queued.value, AskStatus.running.value):
                continue
            _fail(ask, "deadline", now)
            if ask.runner_ref:
                refs.append(ask.runner_ref)
            n += 1
    if refs:
        runner = get_asks_runner()
        for ref in refs:
            try:
                runner.stop(ref)
            except Exception:  # noqa: BLE001 — best effort; the question is already failed
                log.warning("ask_stop_failed", exc_info=True)
    if n:
        log.info("ask_sweep", extra={"failed": n})
    return n


def prune(now: datetime | None = None) -> int:
    """Delete questions (and their snapshots) older than 24 h: the objects first, then the rows."""
    now = now or utcnow()
    cutoff = now - RETENTION
    with session_scope() as s:
        ids = list(s.execute(select(CodeAsk.id).where(CodeAsk.created_at < cutoff)).scalars())
    if not ids:
        return 0
    storage = get_storage()
    for ask_id in ids:
        clone.discard_tree(storage, ask_id)
    with session_scope() as s:
        s.execute(delete(CodeAsk).where(CodeAsk.id.in_(ids), CodeAsk.created_at < cutoff))
    with _process_lock:
        _mine.difference_update(ids)
    log.info("ask_prune", extra={"deleted": len(ids)})
    return len(ids)


__all__ = ["start_ask", "wait_for", "describe", "record_claim", "record_answer", "sweep", "prune", "redact",
           "validate_question", "validate_answer_payload", "load_for_person", "file_url", "failure_sentence",
           "ClaimRefused", "set_runner", "ASK_WAIT_S", "ASK_DEADLINE_S", "ASK_SESSION_S", "ASK_MAX_TURNS",
           "ANSWER_MAX", "TENANT_OPEN_MAX", "PROCESS_OPEN_MAX", "TENANT_HOURLY_MAX", "REUSE_WINDOW"]
