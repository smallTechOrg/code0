"""CloudRunJobRunner against fake Jobs/Executions clients (no GCP call ever leaves the process)."""

from __future__ import annotations

import datetime as dt
from types import SimpleNamespace

import pytest
from google.api_core import exceptions as gexc
from google.auth.exceptions import DefaultCredentialsError

from code0.builds.runner import RunnerError
from code0.builds.runner_cloudrun import CloudRunJobRunner, execution_running, parse_ref
from code0.config import ConfigError, Settings

EXEC = "projects/proj-x/locations/us-central1/jobs/code0-worker/executions/code0-worker-abc12"
TOKEN = "raw-token-" + "z" * 40


def settings(**kw) -> Settings:
    base = dict(_env_file=None, runner="cloudrun", gcp_project="proj-x", gcp_region="us-central1",
                job_name="code0-worker", job_timeout_s=7200)
    return Settings(**{**base, **kw})


class FakeJobs:
    def __init__(self, *results, apply_retry=False):
        self.results = list(results)
        self.calls: list[dict] = []
        self.apply_retry = apply_retry

    def run_job(self, request=None, *, retry=None, timeout=None):
        self.calls.append({"request": request, "retry": retry, "timeout": timeout})

        def once():
            r = self.results.pop(0)
            if isinstance(r, Exception):
                raise r
            return r

        return retry(once)() if self.apply_retry else once()


class FakeExecutions:
    def __init__(self, get=None, cancel=None):
        self.get_result = get
        self.cancel_result = cancel
        self.gets: list[dict] = []
        self.cancels: list[dict] = []

    def get_execution(self, *, name, retry=None, timeout=None):
        self.gets.append({"name": name, "retry": retry, "timeout": timeout})
        if isinstance(self.get_result, Exception):
            raise self.get_result
        return self.get_result

    def cancel_execution(self, *, name, retry=None, timeout=None):
        self.cancels.append({"name": name, "retry": retry, "timeout": timeout})
        if isinstance(self.cancel_result, Exception):
            raise self.cancel_result
        return SimpleNamespace(operation=SimpleNamespace(name="op"))


def op(name=EXEC):
    return SimpleNamespace(metadata=SimpleNamespace(name=name))


def running():
    return SimpleNamespace(name=EXEC, completion_time=None, running_count=1)


def finished():
    return SimpleNamespace(name=EXEC, completion_time=dt.datetime.now(dt.UTC), running_count=0)


# ---- start -------------------------------------------------------------------------------------


def test_start_request_shape_and_ref():
    jobs = FakeJobs(op())
    r = CloudRunJobRunner(settings(), jobs_client=jobs, executions_client=FakeExecutions())
    ref = r.start("b_abcdefghij", {"CODE0_BUILD_TOKEN": TOKEN, "EXTRA": "1",
                                   "CODE0_BUILD_CLAIM": "one-time", "CODE0_DATABASE_URL": "pg://x",
                                   "CLAUDE_CODE_OAUTH_TOKEN": "oauth"})
    assert ref == f"cloudrun:{EXEC}"
    [call] = jobs.calls
    req = call["request"]
    assert req.name == "projects/proj-x/locations/us-central1/jobs/code0-worker"
    [co] = req.overrides.container_overrides
    assert list(co.args) == ["worker", "run", "b_abcdefghij"]
    env = {e.name: e.value for e in co.env}
    # 4B: the dispatcher's env (the one-time claim…) is forwarded; a token, the DB URL or a Claude
    # token never land in the execution spec, even if passed
    assert env == {"EXTRA": "1", "CODE0_BUILD_CLAIM": "one-time"}
    for secret in (TOKEN, "pg://x", "oauth"):
        assert secret not in str(req)
    assert req.overrides.task_count == 1
    assert req.overrides.timeout.total_seconds() == 7200
    assert call["timeout"] == r.request_timeout_s
    # run is not idempotent: only "request never processed" is retried
    assert call["retry"]._predicate(gexc.ServiceUnavailable("x"))
    assert not call["retry"]._predicate(gexc.DeadlineExceeded("x"))
    assert not call["retry"]._predicate(gexc.PermissionDenied("x"))


def test_start_retries_service_unavailable_then_succeeds():
    jobs = FakeJobs(gexc.ServiceUnavailable("blip"), op(), apply_retry=True)
    r = CloudRunJobRunner(settings(), jobs_client=jobs, executions_client=FakeExecutions(),
                          retry_deadline_s=20)
    assert r.start("b_abcdefghij", {}) == f"cloudrun:{EXEC}"
    assert not jobs.results


@pytest.mark.parametrize("error", [gexc.PermissionDenied("run.jobs.run denied"),
                                   gexc.NotFound("job missing"),
                                   gexc.RetryError("deadline", gexc.ServiceUnavailable("x")),
                                   DefaultCredentialsError("no ADC")])
def test_start_errors_become_runner_error(error):
    r = CloudRunJobRunner(settings(), jobs_client=FakeJobs(error), executions_client=FakeExecutions())
    with pytest.raises(RunnerError) as info:
        r.start("b_abcdefghij", {"CODE0_BUILD_TOKEN": TOKEN})
    assert error.__class__.__name__ in str(info.value)
    assert TOKEN not in str(info.value)


def test_start_without_execution_name_is_an_error():
    r = CloudRunJobRunner(settings(), jobs_client=FakeJobs(op(name="")),
                          executions_client=FakeExecutions())
    with pytest.raises(RunnerError, match="no execution name"):
        r.start("b_abcdefghij", {})


def test_start_without_job_config_is_an_error():
    s = Settings(_env_file=None, runner="local", gcp_project=None)
    jobs = FakeJobs(op())
    with pytest.raises(RunnerError, match="CODE0_GCP_PROJECT"):
        CloudRunJobRunner(s, jobs_client=jobs).start("b_abcdefghij", {})
    assert jobs.calls == []


def test_config_refuses_cloudrun_without_project():
    with pytest.raises((ConfigError, ValueError), match="CODE0_GCP_PROJECT"):
        Settings(_env_file=None, runner="cloudrun", gcp_project="")


def test_construction_makes_no_client():
    r = CloudRunJobRunner(settings())
    assert r._jobs is None and r._executions is None
    assert r.is_alive("local:123") is False and r._executions is None  # foreign ref: no API call


# ---- refs / liveness ---------------------------------------------------------------------------


@pytest.mark.parametrize("ref", ["local:123", "cloudrun:", "cloudrun:projects/p/jobs/j", None, ""])
def test_parse_ref_rejects(ref):
    with pytest.raises(ValueError):
        parse_ref(ref)


def test_is_alive_maps_execution_state():
    ex = FakeExecutions(get=running())
    r = CloudRunJobRunner(settings(), executions_client=ex, alive_ttl_s=0)
    assert r.is_alive(f"cloudrun:{EXEC}") is True
    assert ex.gets[0]["name"] == EXEC and ex.gets[0]["timeout"] == r.request_timeout_s
    assert ex.gets[0]["retry"]._predicate(gexc.ServiceUnavailable("x"))
    assert not ex.gets[0]["retry"]._predicate(gexc.PermissionDenied("x"))
    ex.get_result = finished()
    assert r.is_alive(f"cloudrun:{EXEC}") is False
    assert execution_running(running()) and not execution_running(finished())


def test_is_alive_real_proto_completion_time():
    from google.cloud import run_v2

    assert execution_running(run_v2.Execution(name=EXEC)) is True
    done = run_v2.Execution(name=EXEC, completion_time=dt.datetime.now(dt.UTC), cancelled_count=1)
    assert execution_running(done) is False


def test_is_alive_not_found_is_dead_and_transient_is_unknown_alive():
    r = CloudRunJobRunner(settings(), executions_client=FakeExecutions(get=gexc.NotFound("gone")),
                          alive_ttl_s=0)
    assert r.is_alive(f"cloudrun:{EXEC}") is False
    r = CloudRunJobRunner(settings(), alive_ttl_s=0, executions_client=FakeExecutions(
        get=gexc.RetryError("deadline", gexc.ServiceUnavailable("x"))))
    assert r.is_alive(f"cloudrun:{EXEC}") is True  # unknown → leave it to the heartbeat watchdog


@pytest.mark.parametrize("error", [gexc.PermissionDenied("run.executions.get denied"),
                                   gexc.Unauthenticated("no creds")])
def test_is_alive_permission_denied_is_unknown_and_logged_once_at_error(error, caplog):
    """A missing IAM grant must not be masked: one ERROR line per execution (not one per 2 s
    tick), and liveness is "unknown" (True) so the stale-heartbeat watchdog decides."""
    ex = FakeExecutions(get=error)
    r = CloudRunJobRunner(settings(), executions_client=ex, alive_ttl_s=0)
    other = f"cloudrun:{EXEC.rsplit('/', 1)[0]}/code0-worker-other"
    with caplog.at_level("WARNING", logger="code0.runner.cloudrun"):
        assert all(r.is_alive(f"cloudrun:{EXEC}") is True for _ in range(5))
        assert r.is_alive(other) is True
    denied = [rec for rec in caplog.records if rec.getMessage() == "cloudrun_liveness_denied"]
    assert [rec.levelname for rec in denied] == ["ERROR", "ERROR"]
    assert [rec.execution for rec in denied] == [EXEC, other[len("cloudrun:"):]]
    assert "run.viewer" in denied[0].hint
    assert not [rec for rec in caplog.records if rec.getMessage() == "cloudrun_liveness_unknown"]
    assert len(ex.gets) == 6                         # not cached as alive: re-asked every tick
    assert EXEC not in r._alive


def test_permission_denied_liveness_still_lets_stale_heartbeat_interrupt(make_build):
    """End to end through the dispatcher: liveness denied → the stale heartbeat still frees the
    slot (failed interrupted, no checkpoint) and the execution is cancelled."""
    from datetime import timedelta

    from code0.builds import queue
    from code0.db.engine import session_scope
    from code0.db.models import Build, utcnow

    ex = FakeExecutions(get=gexc.PermissionDenied("run.executions.get denied"))
    r = CloudRunJobRunner(settings(), executions_client=ex, alive_ttl_s=0)
    fresh = make_build(status="running", runner_ref=f"cloudrun:{EXEC}", heartbeat_at=utcnow())
    d = queue.Dispatcher(r)
    d.watchdog()
    with session_scope() as s:
        assert s.get(Build, fresh.id).status == "running"   # unknown + fresh beat → kept
        s.get(Build, fresh.id).heartbeat_at = utcnow() - timedelta(minutes=4)
    d.watchdog()
    with session_scope() as s:
        got = s.get(Build, fresh.id)
        assert (got.status, got.failure_kind) == ("failed", "interrupted")
    assert [c["name"] for c in ex.cancels] == [EXEC]


def test_is_alive_caches_running_for_ttl_and_finished_for_finished_ttl():
    ex = FakeExecutions(get=running())
    r = CloudRunJobRunner(settings(), executions_client=ex, alive_ttl_s=60, finished_ttl_s=60)
    assert r.is_alive(f"cloudrun:{EXEC}") and r.is_alive(f"cloudrun:{EXEC}")
    assert len(ex.gets) == 1
    r.alive_ttl_s = 0
    ex.get_result = finished()
    assert r.is_alive(f"cloudrun:{EXEC}") is False
    ex.get_result = running()
    assert r.is_alive(f"cloudrun:{EXEC}") is False  # finished result cached within finished_ttl_s
    assert len(ex.gets) == 2
    r.finished_ttl_s = 0                             # …but not forever: re-checked after it
    assert r.is_alive(f"cloudrun:{EXEC}") is True
    assert len(ex.gets) == 3


def test_alive_cache_is_a_bounded_lru():
    ex = FakeExecutions(get=finished())
    r = CloudRunJobRunner(settings(), executions_client=ex, alive_ttl_s=60, cache_max=3)
    base = EXEC.rsplit("/", 1)[0]
    refs = [f"cloudrun:{base}/e-{i}" for i in range(5)]
    for ref in refs[:3]:
        r.is_alive(ref)
    r.is_alive(refs[0])                              # touch e-0 → most recently used
    for ref in refs[3:]:
        r.is_alive(ref)
    assert len(r._alive) == 3
    assert list(r._alive) == [refs[0][len("cloudrun:"):], refs[3][len("cloudrun:"):],
                              refs[4][len("cloudrun:"):]]
    gets = len(ex.gets)
    r.is_alive(refs[0])                              # still cached
    assert len(ex.gets) == gets
    r.is_alive(refs[1])                              # evicted → asks the API again
    assert len(ex.gets) == gets + 1


# ---- stop --------------------------------------------------------------------------------------


def test_stop_cancels_execution():
    ex = FakeExecutions(get=running())
    r = CloudRunJobRunner(settings(), executions_client=ex, alive_ttl_s=60)
    r.is_alive(f"cloudrun:{EXEC}")
    r.stop(f"cloudrun:{EXEC}")
    assert [c["name"] for c in ex.cancels] == [EXEC]
    assert ex.cancels[0]["timeout"] == r.request_timeout_s
    ex.get_result = finished()
    assert r.is_alive(f"cloudrun:{EXEC}") is False  # cache dropped on cancel


@pytest.mark.parametrize("error", [gexc.NotFound("gone"), gexc.FailedPrecondition("already done"),
                                   gexc.PermissionDenied("nope"),
                                   gexc.RetryError("deadline", gexc.ServiceUnavailable("x"))])
def test_stop_never_raises(error):
    ex = FakeExecutions(cancel=error)
    CloudRunJobRunner(settings(), executions_client=ex).stop(f"cloudrun:{EXEC}")
    assert len(ex.cancels) == 1


def test_stop_foreign_ref_is_noop():
    ex = FakeExecutions()
    CloudRunJobRunner(settings(), executions_client=ex).stop("local:4242")
    assert ex.cancels == []
