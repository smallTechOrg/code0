"""The build worker's only interface: the service's internal API (slice 4B, B3 structural fix;
spec/api.md → "Phase 4 — the worker's whole interface", spec/agent.md §4.9).

The worker holds no database URL, no storage credentials and no secrets. ``WorkerApi`` redeems the
one-time claim code for the per-build bridge token and then makes every state change through
``/internal/builds/<id>/…`` with that bearer.

**Failure handling (§4.9).** Each call retries connection errors / 5xx / 429 with backoff (1 s, 2 s,
… ≤ 30 s) for up to ``retry_budget_s`` (5 min: covers a cold start of a scaled-to-zero service), then
raises ``ApiUnavailable``; a call may pass a shorter per-call ``budget_s`` (Phase 5, H5: the worker's
background sender uses 10 s, so a stuck service never holds the stdout reader). 401/409 → ``ApiGone`` (the token was retired: the build ended server-side —
the worker stops like a cancel). 403 → ``ApiRefused`` (claim refused / key outside the build). Other
4xx → ``ApiRejected`` (a bug; never retried). The bearer token and claim code never appear in logs,
exceptions or argv.

This module must never import ``code0.db.engine`` / ``code0.builds.queue``
(``tests/unit/worker/test_no_db_imports.py``).
"""

from __future__ import annotations

import itertools
import os
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

import httpx

from code0.logging import get_logger

log = get_logger("code0.worker.api")

CLAIM_ENV = "CODE0_BUILD_CLAIM"
REQUEST_TIMEOUT_S = 30.0
RETRY_BUDGET_S = 300.0
BACKOFF_FIRST_S = 1.0
BACKOFF_MAX_S = 30.0
# Tests shorten the budget for the worker subprocess (not a setting: never configured in deploys).
_BUDGET_ENV = "CODE0_WORKER_API_RETRY_BUDGET_S"


class ApiError(Exception):
    """Base for internal-API failures (never carries the token or the claim code)."""


class ApiGone(ApiError):
    """401/409: the build ended server-side (its token is retired) — stop like a cancel."""


class ApiRefused(ApiError):
    """403: the claim was refused, or a storage key is outside this build."""


class ApiRejected(ApiError):
    """Another 4xx (malformed request): a bug, never retried. ``status`` and the service's error
    ``detail`` (a small dict; never a secret) are kept — the plan session reads the 422 error list."""

    def __init__(self, message: str = "", *, status: int | None = None,
                 detail: dict[str, Any] | None = None):
        super().__init__(message)
        self.status = status
        self.detail = detail or {}


class ApiUnavailable(ApiError):
    """Connection errors / 5xx / 429 for longer than the retry budget."""


@dataclass
class RetryInfo:
    """The hint & retry the server queued (spec/agent.md §4.7), handed over in the claim."""
    attempt: int
    hint: str
    failure_kind: str | None
    failure_reason: str | None


@dataclass
class WorkerBuild:
    """The build as the worker sees it (spec/api.md → ``WorkerBuild``)."""
    id: str
    tenant: str
    title: str | None = None
    brief: str | None = None
    idea: str | None = None
    phase1_path: str | None = None
    assumptions: list[str] = field(default_factory=list)
    scope: str = "phase1"
    status: str = "running"
    claude_session_id: str | None = None
    resume_attempts: int = 0
    paused_seconds: int = 0
    retry: RetryInfo | None = None
    revision: int = 1
    parent_build_id: str | None = None
    change_request: str | None = None
    lineage_requests: list[dict[str, Any]] = field(default_factory=list)
    answer_timeout_min: float | None = None   # the effective value travels in ClaimConfig
    after_limit: bool = False   # Phase 5 (H3): this start resumes a build parked by a usage-limit pause
    kind: str = "mvp"           # Round 2 R3: ``mvp`` | ``repo_change``
    repo_change: dict[str, Any] | None = None   # R3: the repo-change claim object (spec/api.md → claim)

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> WorkerBuild:
        retry = d.get("retry")
        return cls(
            id=str(d["id"]), tenant=str(d.get("tenant") or ""), title=d.get("title"),
            brief=d.get("brief"), idea=d.get("idea"), phase1_path=d.get("phase1_path"),
            assumptions=[str(a) for a in d.get("assumptions") or []],
            scope=str(d.get("scope") or "phase1"), status=str(d.get("status") or "running"),
            claude_session_id=d.get("claude_session_id"),
            resume_attempts=int(d.get("resume_attempts") or 0),
            paused_seconds=int(d.get("paused_seconds") or 0),
            retry=RetryInfo(attempt=int(retry.get("attempt") or 1), hint=str(retry.get("hint") or ""),
                            failure_kind=retry.get("failure_kind"),
                            failure_reason=retry.get("failure_reason"))
            if isinstance(retry, dict) else None,
            revision=int(d.get("revision") or 1), parent_build_id=d.get("parent_build_id"),
            change_request=d.get("change_request"),
            lineage_requests=list(d.get("lineage_requests") or []),
            after_limit=d.get("after_limit") is True,
            kind=str(d.get("kind") or "mvp"),
            repo_change=dict(d["repo_change"]) if isinstance(d.get("repo_change"), dict) else None)


@dataclass
class ClaimConfig:
    answer_timeout_min: float | None = None
    build_model: str | None = None
    build_effort: str | None = None
    harness_mode: str | None = None
    build_max_hours: float | None = None
    internal_url: str | None = None
    repo_plan_max_min: float | None = None   # Round 2 R3: a plan session's active-time cap


@dataclass
class Claim:
    """What ``POST …/claim`` hands the worker. ``repr`` never shows the token or the Claude env."""
    token: str = field(repr=False)
    build: WorkerBuild
    claude_env: dict[str, str] = field(repr=False, default_factory=dict)
    config: ClaimConfig = field(default_factory=ClaimConfig)
    result_key: str = field(repr=False, default="")   # R3-F: kept in memory only, sent with repo-result


@dataclass
class AskInfo:
    """The question as the worker sees it (spec/api.md → ``POST /internal/asks/{id}/claim``)."""
    id: str
    repo_full_name: str
    base_branch: str
    base_sha: str
    question: str


@dataclass
class AskConfig:
    ask_model: str = "claude-sonnet-5-5"
    ask_effort: str = "low"
    max_turns: int = 40
    session_timeout_s: float = 420.0
    internal_url: str | None = None


@dataclass
class AskGrant:
    url: str = field(repr=False, default="")
    headers: dict[str, str] = field(repr=False, default_factory=dict)
    expires_at: str | None = None


@dataclass
class AskClaim:
    """What ``POST /internal/asks/<id>/claim`` hands the worker. ``repr`` never shows the token, the Claude
    env or the grant."""
    token: str = field(repr=False)
    ask: AskInfo
    claude_env: dict[str, str] = field(repr=False, default_factory=dict)
    config: AskConfig = field(default_factory=AskConfig)
    tree: AskGrant = field(default_factory=AskGrant)


def _error_detail(r: httpx.Response) -> dict[str, Any]:
    """The ``error.detail`` object of a service error envelope ({} when there is none)."""
    try:
        detail = r.json()["error"]["detail"]
    except (ValueError, KeyError, TypeError):
        return {}
    return detail if isinstance(detail, dict) else {}


def current_execution() -> str:
    """This process's execution identity: ``cloudrun:<CLOUD_RUN_EXECUTION>`` (set by Cloud Run Jobs)
    or ``local:<pid>`` (what ``LocalRunner`` stores as ``runner_ref``)."""
    execution = os.environ.get("CLOUD_RUN_EXECUTION", "").strip()
    return f"cloudrun:{execution}" if execution else f"local:{os.getpid()}"


def _budget() -> float:
    try:
        return max(0.0, float(os.environ.get(_BUDGET_ENV, RETRY_BUDGET_S)))
    except ValueError:
        return RETRY_BUDGET_S


class WorkerApi:
    def __init__(self, base_url: str, build_id: str, token: str = "", *,
                 transport: httpx.BaseTransport | None = None,
                 retry_budget_s: float | None = None, sleep=time.sleep):
        self.base_url = base_url.rstrip("/")
        self.build_id = build_id
        self._token = token
        self._result_key = ""
        self._transport = transport
        self.retry_budget_s = _budget() if retry_budget_s is None else retry_budget_s
        self._sleep = sleep
        self._run_id = uuid.uuid4().hex[:8]
        self._calls = itertools.count(1)
        self._calls_lock = threading.Lock()
        self._client = httpx.Client(base_url=self.base_url, timeout=REQUEST_TIMEOUT_S,
                                    transport=transport, follow_redirects=False)

    def __repr__(self) -> str:  # never the token
        return f"WorkerApi({self.base_url!r}, {self.build_id!r})"

    @property
    def token(self) -> str:
        return self._token

    def close(self) -> None:
        self._client.close()

    # ---- transport ---------------------------------------------------------------------------------
    def _path(self, tail: str) -> str:
        return f"/internal/builds/{self.build_id}/{tail}"

    def _request(self, method: str, tail: str, *, json: Any = None, params: dict | None = None,
                 bearer: str | None = None, budget_s: float | None = None,
                 conflict_reasons: tuple[str, ...] = (),
                 extra_headers: dict[str, str] | None = None) -> httpx.Response:
        budget = self.retry_budget_s if budget_s is None else budget_s
        with self._calls_lock:
            call_no = next(self._calls)
        request_id = f"{self.build_id}.{self._run_id}.{call_no}"   # L6: logged on both sides
        headers = {"Authorization": f"Bearer {bearer if bearer is not None else self._token}",
                   "X-Request-Id": request_id, **(extra_headers or {})}
        deadline = time.monotonic() + budget
        delay = BACKOFF_FIRST_S
        attempt = 0
        while True:
            attempt += 1
            problem: str
            try:
                r = self._client.request(method, self._path(tail), json=json, params=params,
                                         headers=headers)
            except httpx.HTTPError as e:
                problem = e.__class__.__name__
            else:
                if r.status_code < 400:
                    return r
                if r.status_code == 409 and conflict_reasons \
                        and _error_detail(r).get("reason") in conflict_reasons:
                    raise ApiRejected(f"{method} {tail}: HTTP 409", status=409, detail=_error_detail(r))
                if r.status_code in (401, 409):
                    raise ApiGone(f"{method} {tail}: HTTP {r.status_code}")
                if r.status_code == 403:
                    raise ApiRefused(f"{method} {tail}: HTTP 403")
                if r.status_code != 429 and r.status_code < 500:
                    raise ApiRejected(f"{method} {tail}: HTTP {r.status_code}", status=r.status_code,
                                      detail=_error_detail(r))
                problem = f"HTTP {r.status_code}"
            left = deadline - time.monotonic()
            if left <= 0:
                log.warning("worker_api_unavailable", extra={"build_id": self.build_id, "call": tail,
                                                             "request_id": request_id,
                                                             "attempts": attempt, "error": problem})
                raise ApiUnavailable(f"{method} {tail}: {problem}")
            if attempt in (1, 5, 20):
                log.info("worker_api_retry", extra={"build_id": self.build_id, "call": tail,
                                                    "request_id": request_id,
                                                    "attempt": attempt, "error": problem})
            self._sleep(min(delay, left))
            delay = min(delay * 2, BACKOFF_MAX_S)

    # ---- the interface (spec/api.md) -----------------------------------------------------------------
    def claim(self, code: str, execution: str | None = None) -> Claim:
        """Redeem the one-time claim code → bridge token + build + Claude env + config."""
        r = self._request("POST", "claim", json={"execution": execution or current_execution()},
                          bearer=code)
        data = r.json()
        self._token = str(data["token"])
        self._result_key = str(data.get("result_key") or "")
        cfg = data.get("config") or {}
        return Claim(token=self._token, build=WorkerBuild.from_dict(data["build"]),
                     result_key=self._result_key,
                     claude_env={str(k): str(v) for k, v in (data.get("claude_env") or {}).items()},
                     config=ClaimConfig(answer_timeout_min=cfg.get("answer_timeout_min"),
                                        build_model=cfg.get("build_model"),
                                        build_effort=cfg.get("build_effort"),
                                        harness_mode=cfg.get("harness_mode"),
                                        build_max_hours=cfg.get("build_max_hours"),
                                        internal_url=cfg.get("internal_url"),
                                        repo_plan_max_min=cfg.get("repo_plan_max_min")))

    def heartbeat(self, *, budget_s: float | None = None) -> dict[str, Any]:
        return self._request("POST", "heartbeat", budget_s=budget_s).json()

    def post_events(self, events: list[dict[str, Any]], stage: str | None = None, *,
                    budget_s: float | None = None) -> int:
        body: dict[str, Any] = {"events": events}
        if stage:
            body["stage"] = stage
        return int(self._request("POST", "events", json=body, budget_s=budget_s).json()
                   .get("last_seq") or 0)

    def events_since(self, since: int = 0) -> list[dict[str, Any]]:
        return list(self._request("GET", "events", params={"since": since}).json().get("events") or [])

    def state(self) -> dict[str, Any]:
        return self._request("GET", "state").json()

    def set_session(self, session_id: str, *, budget_s: float | None = None) -> None:
        self._request("POST", "session", json={"claude_session_id": session_id}, budget_s=budget_s)

    def claude_status(self, payload: dict[str, Any], *, budget_s: float | None = None) -> None:
        self._request("POST", "claude-status", json=payload, budget_s=budget_s)

    def transition(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self._request("POST", "transition", json=payload).json()

    def grants(self, ops: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return list(self._request("POST", "storage/grants", json={"ops": ops}).json()["grants"])

    def repo_plan(self, payload: dict[str, Any]) -> int:
        """Round 2 R3 (R3-E): hand the plan session's result to the service → the new ``plan_version``.
        A 422 (the service re-validated the plan and disagrees) raises ``ApiRejected`` with
        ``status == 422`` and ``detail["errors"]``."""
        return int(self._request("POST", "repo-plan", json=payload).json().get("plan_version") or 0)

    def repo_result(self, result: dict[str, Any]) -> None:
        """Round 2 R3 (R3-F): hand the change session's ``RepoResult`` to the service. A 409 whose reason is
        ``work_not_saved`` ("The work wasn't saved yet.") raises ``ApiRejected`` with ``status == 409`` — the
        worker re-checkpoints and retries; any other 401/409 is ``ApiGone`` like everywhere else."""
        self._request("POST", "repo-result", json={"result": result}, conflict_reasons=("work_not_saved",),
                      extra_headers={"X-Code0-Result-Key": self._result_key})

    def checkpoint(self, head: str, *, budget_s: float | None = None) -> None:
        """Phase 5 (H5/H2): ``builds/<id>/repo.bundle`` at ``head`` is in storage → the service sets
        ``bundle_kind = 'repo'`` (204)."""
        self._request("POST", "checkpoint", json={"head": head}, budget_s=budget_s)


ASK_RETRY_BUDGET_S = 60.0


class AskApi(WorkerApi):
    """The ask worker's interface (Round 2 R4, spec/api.md → "Internal — code questions"): ``claim`` and
    ``answer`` on ``/internal/asks/<id>/…``, with the §4.9 retry rules and a 60 s budget (a question is short).
    ``401``/``409`` → ``ApiGone`` (the question ended server-side), ``403`` → ``ApiRefused`` (claim refused)."""

    CLAIM_ENV = "CODE0_ASK_CLAIM"

    def __init__(self, base_url: str, ask_id: str, token: str = "", *,
                 transport: httpx.BaseTransport | None = None,
                 retry_budget_s: float | None = None, sleep=time.sleep):
        budget = min(_budget(), ASK_RETRY_BUDGET_S) if retry_budget_s is None else retry_budget_s
        super().__init__(base_url, ask_id, token, transport=transport, retry_budget_s=budget, sleep=sleep)

    def __repr__(self) -> str:  # never the token
        return f"AskApi({self.base_url!r}, {self.build_id!r})"

    def _path(self, tail: str) -> str:
        return f"/internal/asks/{self.build_id}/{tail}"

    def ask_claim(self, code: str, execution: str | None = None) -> AskClaim:
        r = self._request("POST", "claim", json={"execution": execution or current_execution()}, bearer=code)
        data = r.json()
        self._token = str(data["token"])
        a = data["ask"]
        cfg = data.get("config") or {}
        tree = data.get("tree") or {}
        return AskClaim(
            token=self._token,
            ask=AskInfo(id=str(a["id"]), repo_full_name=str(a.get("repo_full_name") or ""),
                        base_branch=str(a.get("base_branch") or ""), base_sha=str(a.get("base_sha") or ""),
                        question=str(a.get("question") or "")),
            claude_env={str(k): str(v) for k, v in (data.get("claude_env") or {}).items()},
            config=AskConfig(ask_model=str(cfg.get("ask_model") or "claude-sonnet-5-5"),
                             ask_effort=str(cfg.get("ask_effort") or ""),
                             max_turns=int(cfg.get("max_turns") or 40),
                             session_timeout_s=float(cfg.get("session_timeout_s") or 420),
                             internal_url=cfg.get("internal_url")),
            tree=AskGrant(url=str(tree.get("url") or ""),
                          headers={str(k): str(v) for k, v in (tree.get("headers") or {}).items()},
                          expires_at=tree.get("expires_at")))

    def answer(self, payload: dict[str, Any]) -> None:
        """``{answer, files}`` or ``{failure_kind, resets_at?}``."""
        self._request("POST", "answer", json=payload)
