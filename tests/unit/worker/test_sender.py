"""Phase 5 slice 5G (H5): ``worker/sender.py`` — the background event sender (spec/agent.md §4.9
"Non-blocking I/O"): producers never wait on the network, events keep their order and ``idem`` keys
across failures, the session id and the Claude status are latest-wins, a 401/409 sets the "ended"
flag, and ``flush`` delivers everything before a transition. The last test drives ``BuildWorker`` in
process: every buffered event is stored before the terminal transition."""

from __future__ import annotations

import threading
import time
from pathlib import Path

from code0.worker import api as wapi
from code0.worker.sender import PENDING_EVENTS_MAX, SEND_BUDGET_S, EventSender

STREAMS = Path(__file__).resolve().parents[2] / "fixtures" / "streams"


class Api:
    """In-memory ``WorkerApi`` stand-in; ``block`` holds every call until set; ``fail`` makes the next
    n event posts answer 503 (``ApiUnavailable``)."""

    def __init__(self, *, block: threading.Event | None = None, fail: int = 0, gone: bool = False):
        self.block = block
        self.fail = fail
        self.gone = gone
        self.log: list[tuple] = []          # ("events", [idem…], stage, budget) | ("session", sid) | …
        self.stored: list[str] = []
        self.entered = threading.Event()

    def _enter(self):
        self.entered.set()
        if self.block is not None:
            assert self.block.wait(20)
        if self.gone:
            raise wapi.ApiGone("HTTP 409")

    def post_events(self, events, stage=None, *, budget_s=None):
        self._enter()
        self.log.append(("events", [e["idem"] for e in events], stage, budget_s))
        if self.fail:
            self.fail -= 1
            raise wapi.ApiUnavailable("POST events: HTTP 503")
        self.stored += [e["idem"] for e in events if e["idem"] not in self.stored]
        return len(self.stored)

    def set_session(self, sid, *, budget_s=None):
        self._enter()
        self.log.append(("session", sid, budget_s))

    def claude_status(self, payload, *, budget_s=None):
        self._enter()
        self.log.append(("status", payload["state"], budget_s))


def ev(n: int, kind: str = "stage") -> dict:
    return {"idem": f"x:{n}", "kind": kind, "title": f"t{n}", "detail": {}}


def fast(api, **kw) -> EventSender:
    kw.setdefault("backoff_first_s", 0.02)
    kw.setdefault("backoff_max_s", 0.1)
    return EventSender(api, "b_sendertest", **kw)


def test_enqueue_never_waits_while_the_service_hangs():
    block = threading.Event()
    api = Api(block=block)
    s = fast(api)
    s.enqueue([ev(1)])
    assert api.entered.wait(5)                     # the thread is stuck inside the first post
    t0 = time.monotonic()
    for n in range(2, 502):
        s.enqueue([ev(n)], stage="phase")
    s.set_session("sid-1")
    s.claude_status({"state": "near_limit"})
    assert time.monotonic() - t0 < 0.2
    block.set()
    assert s.flush(budget_s=10)
    assert api.stored == [f"x:{n}" for n in range(1, 502)]
    s.close()


def test_every_send_uses_the_short_per_call_budget():
    api = Api()
    s = EventSender(api, "b_sendertest")
    s.set_session("sid-1")
    s.claude_status({"state": "near_limit"})
    s.enqueue([ev(1)], stage="spec")
    deadline = time.monotonic() + 5
    while s.has_work() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert SEND_BUDGET_S == 10.0
    assert api.log == [("session", "sid-1", 10.0), ("status", "near_limit", 10.0),
                       ("events", ["x:1"], "spec", 10.0)]
    assert s.last_seq == 1
    s.close()


def test_failed_sends_stay_buffered_and_are_resent_in_order_with_the_same_keys():
    api = Api(fail=3)
    s = fast(api)
    s.enqueue([ev(1), ev(2)])
    deadline = time.monotonic() + 5
    while api.fail and time.monotonic() < deadline:
        time.sleep(0.005)
    s.enqueue([ev(3)])
    assert s.flush(budget_s=5)
    posts = [entry[1] for entry in api.log if entry[0] == "events"]
    assert len(posts) >= 4
    for earlier, later in zip(posts, posts[1:]):
        assert later[:len(earlier)] == earlier or earlier[:len(later)] == later   # same front, same keys
    assert api.stored == ["x:1", "x:2", "x:3"]                                     # once each, in order
    s.close()


def test_backoff_grows_between_failed_attempts():
    api = Api(fail=4)
    s = EventSender(api, "b_sendertest", backoff_first_s=0.05, backoff_max_s=0.4)
    times: list[float] = []
    real = api.post_events

    def timed(events, stage=None, *, budget_s=None):
        times.append(time.monotonic())
        return real(events, stage, budget_s=budget_s)

    api.post_events = timed
    s.enqueue([ev(1)])
    deadline = time.monotonic() + 5
    while api.stored != ["x:1"] and time.monotonic() < deadline:
        time.sleep(0.005)
    gaps = [b - a for a, b in zip(times, times[1:])]
    assert len(gaps) == 4
    assert gaps[0] >= 0.04 and gaps[1] >= 0.09 and gaps[2] >= 0.18 and gaps[3] >= 0.36
    s.close()


def test_session_id_is_latest_wins():
    block = threading.Event()
    api = Api(block=block)
    s = fast(api)
    s.set_session("sid-1")
    assert api.entered.wait(5)                    # sid-1 is being sent
    s.set_session("sid-2")
    s.set_session("sid-3")                        # replaces sid-2 before it is sent
    block.set()
    assert s.flush(budget_s=5)
    assert [e[1] for e in api.log if e[0] == "session"] == ["sid-1", "sid-3"]
    s.close()


def test_claude_status_is_latest_wins():
    block = threading.Event()
    api = Api(block=block)
    s = fast(api)
    s.claude_status({"state": "near_limit"})
    assert api.entered.wait(5)
    s.claude_status({"state": "near_limit", "n": 2})
    s.claude_status({"state": "limited"})
    block.set()
    assert s.flush(budget_s=5)
    assert [e[1] for e in api.log if e[0] == "status"] == ["near_limit", "limited"]
    s.close()


def test_the_buffer_is_bounded_dropping_progress_and_notes_first_while_the_service_hangs():
    block = threading.Event()
    api = Api(block=block)
    s = fast(api)
    s.enqueue([ev(0, "stage")])
    assert api.entered.wait(5)
    s.enqueue([ev(n, "progress") for n in range(1, PENDING_EVENTS_MAX + 50)])
    s.enqueue([ev(9999, "commit")])
    pending = s.pending
    assert len(pending) == PENDING_EVENTS_MAX and s.dropped >= 50
    assert pending[-1]["idem"] == "x:9999" and pending[0]["idem"] == "x:0"   # milestones kept
    block.set()
    assert s.flush(budget_s=10)
    assert api.stored[0] == "x:0" and api.stored[-1] == "x:9999"
    s.close()


def test_a_401_409_sets_ended_and_stops_sending():
    ended = threading.Event()
    api = Api(gone=True)
    s = fast(api, on_gone=ended.set)
    s.enqueue([ev(1)])
    assert ended.wait(5) and s.gone
    calls = len(api.log)
    s.enqueue([ev(2)])
    time.sleep(0.2)
    assert len(api.log) == calls                  # nothing more is sent
    assert s.flush(budget_s=1) is False           # and flush gives up at once
    assert [e["idem"] for e in s.pending] == ["x:1", "x:2"]
    s.close()


def test_flush_gives_up_after_its_budget_and_keeps_the_items():
    class Down(Api):
        def post_events(self, events, stage=None, *, budget_s=None):
            self.log.append(("events", [e["idem"] for e in events], stage, budget_s))
            raise wapi.ApiUnavailable("POST events: connection refused")

    api = Down()
    s = EventSender(api, "b_sendertest", backoff_first_s=5, backoff_max_s=5)
    s.enqueue([ev(1)])
    t0 = time.monotonic()
    assert s.flush(budget_s=0.5) is False
    assert time.monotonic() - t0 < 2
    assert [e["idem"] for e in s.pending] == ["x:1"]
    s.close()


def test_a_rejected_batch_is_dropped_and_later_events_still_go():
    class Rejecting(Api):
        def post_events(self, events, stage=None, *, budget_s=None):
            if any(e["kind"] == "bogus" for e in events):
                self.log.append(("rejected", [e["idem"] for e in events]))
                raise wapi.ApiRejected("POST events: HTTP 422")
            return super().post_events(events, stage, budget_s=budget_s)

    api = Rejecting()
    s = fast(api)
    s.enqueue([ev(1, "bogus")])
    deadline = time.monotonic() + 5
    while not api.log and time.monotonic() < deadline:
        time.sleep(0.005)
    s.enqueue([ev(2)])
    assert s.flush(budget_s=5)
    assert api.stored == ["x:2"]
    s.close()


# ---- the worker: every buffered event is stored before the terminal transition --------------------------


def test_every_buffered_event_is_stored_before_the_terminal_transition(fake_claude, settings):
    """The events endpoint is down for the whole CLI run (the sender keeps everything buffered); the
    main thread's ``flush`` before ``succeeded`` delivers it all first."""
    from code0.storage.local import LocalBucket
    from code0.worker import session as wsession

    order: list[str] = []

    class WorkerFake:
        retry_budget_s = 30.0

        def __init__(self):
            self.outage = True
            self.stored: list[dict] = []

        def heartbeat(self, *, budget_s=None):
            return {"status": "running", "cancel_requested": False}

        def post_events(self, events, stage=None, *, budget_s=None):
            if self.outage:
                raise wapi.ApiUnavailable("POST events: HTTP 503")
            for e in events:
                if e["idem"] not in {x["idem"] for x in self.stored}:
                    self.stored.append(e)
                    order.append(f"event:{e['kind']}")
            return len(self.stored)

        def events_since(self, since=0):
            return []

        def state(self):
            return {"status": "running", "last_seq": len(self.stored), "stage": None,
                    "resume_attempts": 0, "claude_session_id": None}

        def set_session(self, sid, *, budget_s=None):
            pass

        def claude_status(self, payload, *, budget_s=None):
            pass

        def checkpoint(self, head, *, budget_s=None):
            order.append("checkpoint")

        def transition(self, payload):
            order.append(f"transition:{payload['to']}")
            return {"applied": True, "status": payload["to"]}

    api = WorkerFake()
    buffered: list[int] = []

    class Worker(wsession.BuildWorker):
        def _final_checkpoint(self, **kw):
            buffered.append(len(self.sender.pending))   # the CLI has exited: all of it still buffered
            api.outage = False                         # …and the service is back
            return super()._final_checkpoint(**kw)

    def verify(build_id, storage):
        from code0.demos.launcher import VerifyResult

        return VerifyResult(True, None, "")

    fake_claude.use(STREAMS / "build_happy.jsonl")
    claim = wapi.Claim(token="bridge-token", build=wapi.WorkerBuild(
        id="b_senderflush", tenant="smalltech", title="Todo", brief="A todo list.",
        phase1_path="add a todo"))
    status = Worker(claim, api, storage=LocalBucket(settings.data_path / "bucket"), verify=verify).run()
    assert status == "succeeded"
    assert buffered and buffered[0] >= 10
    assert order[-1] == "transition:succeeded"
    n_events = sum(1 for o in order if o.startswith("event:"))
    assert n_events >= 10 and "event:commit" in order
    assert all(o.startswith(("event:", "checkpoint")) for o in order[:-1])
    idems = [int(e["idem"].rsplit(":", 1)[1]) for e in api.stored]
    assert idems == list(range(1, len(idems) + 1))            # once each, in order


# ---- WorkerApi: the per-call budget and checkpoint() ------------------------------------------------------


def test_worker_api_per_call_budget_bounds_the_retries_and_checkpoint_posts_the_head():
    import httpx

    seen: list[tuple[str, str, bytes]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, request.content))
        if request.url.path.endswith("/events"):
            return httpx.Response(503)
        return httpx.Response(204)

    api = wapi.WorkerApi("http://svc", "b_budgetapi1", "tok", transport=httpx.MockTransport(handler),
                         retry_budget_s=300)
    t0 = time.monotonic()
    try:
        api.post_events([ev(1)], budget_s=0.3)
    except wapi.ApiUnavailable:
        pass
    else:  # pragma: no cover - the 503 must surface
        raise AssertionError("expected ApiUnavailable")
    assert time.monotonic() - t0 < 2                    # the 300 s default budget did not apply
    api.checkpoint("abc123", budget_s=5)
    method, path, body = seen[-1]
    assert (method, path) == ("POST", "/internal/builds/b_budgetapi1/checkpoint")
    assert __import__("json").loads(body) == {"head": "abc123"}
    api.close()
