"""CloudRunJobRunner — Phase-2 ``BuildRunner`` on Cloud Run Jobs (spec/architecture.md → Runner on Cloud Run).

Same protocol as ``LocalRunner`` (``start`` / ``is_alive`` / ``stop``); selected with
``CODE0_RUNNER=cloudrun``.

* **start(build_id, env)** → Cloud Run Admin API v2 ``jobs.run`` on
  ``projects/<CODE0_GCP_PROJECT>/locations/<CODE0_GCP_REGION>/jobs/<CODE0_JOB_NAME>`` with overrides
  ``container_overrides=[{args: ["worker", "run", <build_id>], env: [CODE0_BUILD_CLAIM=…, …]}]``,
  ``task_count=1`` and ``timeout=effective_job_timeout_s`` (23 400 s). Returns ``"cloudrun:<execution name>"``
  (the full resource name ``projects/…/jobs/…/executions/…`` from the operation's metadata). The
  long-running operation is **not** awaited — it completes when the execution does.
* **Claim passing (Phase 4, slice 4B):** the execution overrides carry the dispatcher's env —
  ``CODE0_BUILD_CLAIM`` (a one-time, 15-minute code), ``CODE0_STORAGE=service``,
  ``CODE0_INTERNAL_URL`` — and nothing secret (``runner.WORKER_ENV_STRIPPED`` is dropped even if
  passed). Overrides are readable by anyone with ``run.executions.get``; the claim code is single-use
  and the worker redeems it within seconds (spec/architecture.md → "Worker isolation (B3)": accepted),
  the raw bridge token never appears there. The job itself has no secrets and no VPC
  (deploy/deploy.sh, Phase 4 plan).
* **is_alive(ref)** → ``executions.get``: alive while the execution has no ``completion_time``
  (pending/running); completed / failed / cancelled → False; ``NotFound`` (deleted) or a non-cloudrun
  ref → False. A transient API failure that outlasts the retries → **True** (unknown ≠ dead; the
  heartbeat watchdog still fails a truly dead build after 3 min). ``PermissionDenied`` /
  ``Unauthenticated`` is a misconfiguration (the service SA needs ``run.executions.get`` —
  ``roles/run.viewer`` on the job, see deploy/deploy.sh): logged at **error** level once per execution
  (``cloudrun_liveness_denied``) and treated as unknown, so the stale-heartbeat path decides.
  Results are cached for
  ``alive_ttl_s`` (running) / ``finished_ttl_s`` (finished, 5 min) so the 2 s dispatcher tick doesn't
  hammer the API; the cache is an LRU bounded at ``ALIVE_CACHE_MAX`` executions.
* **stop(ref)** → ``executions.cancel`` (not awaited). Already finished / not found → no-op; other
  failures are logged, never raised (same contract as ``LocalRunner.stop``).
* **Credentials:** Application Default Credentials (Cloud Run service account; locally
  ``gcloud auth application-default login``). Clients are created lazily on first use — importing this
  module, or constructing the runner, makes no network call.
* **Retries/timeouts:** every call has a per-request ``timeout``. ``get``/``cancel`` retry on transient
  errors (429/500/503/504, exponential backoff). ``run`` is not idempotent (a retry after a request
  that did reach the API would start a second execution), so it retries only on ``ServiceUnavailable``
  (connection-level, request not processed). Anything else becomes ``RunnerError`` (dispatcher → build
  ``failed internal``). Error messages carry the exception class and API message only — never env.
"""

from __future__ import annotations

import re
import threading
import time
from collections import OrderedDict
from typing import Any, Literal

from code0.config import Settings, get_settings
from code0.logging import get_logger

from .runner import WORKER_ENV_STRIPPED, RunnerError

log = get_logger("code0.runner.cloudrun")

REF_PREFIX = "cloudrun:"
ASK_TIMEOUT_S = 900          # Round 2 R4: a code question's execution (the same job, args ``worker ask <id>``)
REQUEST_TIMEOUT_S = 30.0
RETRY_DEADLINE_S = 60.0
ALIVE_TTL_S = 10.0
FINISHED_TTL_S = 300.0
ALIVE_CACHE_MAX = 256
_EXEC_RE = re.compile(r"^projects/[^/]+/locations/[^/]+/jobs/[^/]+/executions/[^/]+$")


def job_path(settings: Settings) -> str:
    missing = [name for name, value in (("CODE0_GCP_PROJECT", settings.gcp_project),
                                        ("CODE0_GCP_REGION", settings.gcp_region),
                                        ("CODE0_JOB_NAME", settings.job_name)) if not value]
    if missing:
        raise RunnerError(f"CODE0_RUNNER=cloudrun needs {', '.join(missing)}")
    return f"projects/{settings.gcp_project}/locations/{settings.gcp_region}/jobs/{settings.job_name}"


def parse_ref(runner_ref: str) -> str:
    """``"cloudrun:<execution name>"`` → the execution name; ValueError otherwise."""
    if not isinstance(runner_ref, str) or not runner_ref.startswith(REF_PREFIX):
        raise ValueError(f"not a cloudrun runner ref: {runner_ref!r}")
    name = runner_ref[len(REF_PREFIX):]
    if not _EXEC_RE.match(name):
        raise ValueError(f"not a cloudrun execution name: {name!r}")
    return name


def _gexc():
    from google.api_core import exceptions

    return exceptions


def _api_errors() -> tuple[type[Exception], ...]:
    """Everything the Google client can raise for a failed call (API, retry exhausted, credentials)."""
    from google.auth.exceptions import GoogleAuthError

    return (_gexc().GoogleAPIError, GoogleAuthError)


def _transient_retry(deadline: float):
    from google.api_core.retry import Retry, if_exception_type

    e = _gexc()
    return Retry(predicate=if_exception_type(e.TooManyRequests, e.InternalServerError,
                                             e.ServiceUnavailable, e.DeadlineExceeded),
                 initial=1.0, maximum=10.0, multiplier=2.0, timeout=deadline)


def _run_retry(deadline: float):
    from google.api_core.retry import Retry, if_exception_type

    return Retry(predicate=if_exception_type(_gexc().ServiceUnavailable),
                 initial=1.0, maximum=8.0, multiplier=2.0, timeout=deadline)


def _describe(exc: Exception) -> str:
    message = getattr(exc, "message", None) or str(exc) or ""
    message = message.splitlines()[0][:200] if message else ""
    return f"{exc.__class__.__name__}: {message}" if message else exc.__class__.__name__


class CloudRunJobRunner:
    """Each build = one execution of the configured Cloud Run Job (same image, args override)."""

    def __init__(self, settings: Settings | None = None, *, jobs_client: Any = None,
                 executions_client: Any = None, request_timeout_s: float = REQUEST_TIMEOUT_S,
                 retry_deadline_s: float = RETRY_DEADLINE_S, alive_ttl_s: float = ALIVE_TTL_S,
                 finished_ttl_s: float = FINISHED_TTL_S, cache_max: int = ALIVE_CACHE_MAX):
        self._settings = settings
        self._jobs = jobs_client
        self._executions = executions_client
        self.request_timeout_s = request_timeout_s
        self.retry_deadline_s = retry_deadline_s
        self.alive_ttl_s = alive_ttl_s
        self.finished_ttl_s = finished_ttl_s
        self.cache_max = max(1, cache_max)
        self._alive: OrderedDict[str, tuple[bool, float]] = OrderedDict()
        self._denied: OrderedDict[str, None] = OrderedDict()  # executions already logged as denied
        self._lock = threading.Lock()

    @property
    def settings(self) -> Settings:
        return self._settings or get_settings()

    # -- clients (lazy: no network / credential lookup until first use) ------------------------------
    def _jobs_client(self):
        with self._lock:
            if self._jobs is None:
                from google.cloud import run_v2

                self._jobs = run_v2.JobsClient()
            return self._jobs

    def _executions_client(self):
        with self._lock:
            if self._executions is None:
                from google.cloud import run_v2

                self._executions = run_v2.ExecutionsClient()
            return self._executions

    # -- protocol ------------------------------------------------------------------------------------
    def build_request(self, build_id: str, env: dict[str, str], *, command: Literal["run", "ask"] = "run"):
        from google.cloud import run_v2

        settings = self.settings
        env_vars = [run_v2.EnvVar(name=k, value=v) for k, v in sorted(env.items())
                    if k not in WORKER_ENV_STRIPPED]
        overrides = run_v2.RunJobRequest.Overrides(
            container_overrides=[run_v2.RunJobRequest.Overrides.ContainerOverride(
                args=["worker", command, build_id], env=env_vars)],
            task_count=1,
            # Phase 5 (H3): active cap + 30 min; a code question (R4-D) is short: 900 s
            timeout=f"{ASK_TIMEOUT_S if command == 'ask' else settings.effective_job_timeout_s}s",
        )
        return run_v2.RunJobRequest(name=job_path(settings), overrides=overrides)

    def start(self, build_id: str, env: dict[str, str], *, command: Literal["run", "ask"] = "run") -> str:
        request = self.build_request(build_id, env, command=command)
        try:
            operation = self._jobs_client().run_job(request=request,
                                                    retry=_run_retry(self.retry_deadline_s),
                                                    timeout=self.request_timeout_s)
        except _api_errors() as exc:
            raise RunnerError(f"Cloud Run jobs.run failed: {_describe(exc)}") from exc
        metadata = getattr(operation, "metadata", None)
        name = getattr(metadata, "name", "") or ""
        if not _EXEC_RE.match(name):
            raise RunnerError("Cloud Run jobs.run returned no execution name")
        log.info("cloudrun_started", extra={"build_id": build_id, "execution": name})
        return REF_PREFIX + name

    def is_alive(self, runner_ref: str) -> bool:
        try:
            name = parse_ref(runner_ref)
        except ValueError:
            return False
        now = time.monotonic()
        with self._lock:
            cached = self._alive.get(name)
            if cached is not None:
                self._alive.move_to_end(name)
        if cached is not None:
            ttl = self.alive_ttl_s if cached[0] else self.finished_ttl_s
            if now - cached[1] < ttl:
                return cached[0]
        e = _gexc()
        try:
            execution = self._executions_client().get_execution(
                name=name, retry=_transient_retry(self.retry_deadline_s),
                timeout=self.request_timeout_s)
        except e.NotFound:
            alive = False
        except (e.PermissionDenied, e.Unauthenticated) as exc:
            # A misconfiguration (e.g. the service SA lacks run.executions.get), not a blip: say so
            # loudly — once per execution, not every 2 s tick — and report "unknown" (True). The
            # stale-heartbeat check (queue.watchdog, before is_alive) still fails/resumes a dead
            # build; liveness just can't speed that up until the IAM grant is fixed.
            with self._lock:
                first = name not in self._denied
                if first:
                    self._denied[name] = None
                    while len(self._denied) > self.cache_max:
                        self._denied.popitem(last=False)
            if first:
                log.error("cloudrun_liveness_denied", extra={
                    "execution": name, "error": _describe(exc),
                    "hint": "grant roles/run.viewer on the job to the service account"})
            return True
        except _api_errors() as exc:
            log.warning("cloudrun_liveness_unknown", extra={"execution": name,
                                                            "error": _describe(exc)})
            return True
        else:
            alive = execution_running(execution)
        with self._lock:
            self._alive[name] = (alive, now)
            self._alive.move_to_end(name)
            while len(self._alive) > self.cache_max:
                self._alive.popitem(last=False)
        return alive

    def stop(self, runner_ref: str) -> None:
        try:
            name = parse_ref(runner_ref)
        except ValueError:
            return
        e = _gexc()
        try:
            self._executions_client().cancel_execution(
                name=name, retry=_transient_retry(self.retry_deadline_s),
                timeout=self.request_timeout_s)
        except (e.NotFound, e.FailedPrecondition):
            pass  # gone, or already finished
        except _api_errors() as exc:
            log.warning("cloudrun_cancel_failed", extra={"execution": name, "error": _describe(exc)})
            return
        with self._lock:
            self._alive.pop(name, None)
        log.info("cloudrun_cancelled", extra={"execution": name})


def execution_running(execution: Any) -> bool:
    """Pending or running → True; completed (succeeded / failed / cancelled) → False."""
    return getattr(execution, "completion_time", None) is None
