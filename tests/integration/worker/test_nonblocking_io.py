"""Phase 5 slice 5G (H5): the worker's stdout reader never waits on the network (spec/agent.md §4.9
"Non-blocking I/O").

A worker subprocess (no database, over the internal API) runs against a live service whose ``events``
and ``storage/grants`` endpoints are made to block for ``STALL_S`` (30 s) from the worker's first
highlight on. The fake CLI prints ``N_LINES`` (2000) stream lines incl. ``N_COMMITS`` (5) real commits,
recording when each stdout write completes. Before 5G the reader posted each line's highlights and
uploaded each commit's checkpoint itself, so it stalled for the whole 30 s, the pipe filled and the CLI's
writes blocked. Now the largest gap between consecutive writes must stay under ``MAX_GAP_S`` (0.5 s), and
after the stall every highlight arrives exactly once, in order, all of them before the terminal
``status`` event; each checkpoint is registered (``bundle_kind = 'repo'``).

The stream is larger than the raw log's 256 KiB chunk and lasts longer than its 5 s flush age while the
stall holds, so the log buffer comes due both ways — and its uploads (``storage/grants``) must go up
on the log's background flusher, never on the reader (``storage/chunklog.py``).
"""

from __future__ import annotations

import json
import sys
import threading
import time
from pathlib import Path

from code0.storage.chunklog import CHUNK_BYTES, FLUSH_S

FAKE_CLAUDE = Path(__file__).resolve().parents[2] / "fixtures" / "fake_claude.py"
STALL_S = 30.0
N_LINES = 2000
N_COMMITS = 5
N_TODO_UPDATES = 10
MAX_GAP_S = 0.5
FILLER_PAD = "x" * 200          # ~280-byte filler lines → the raw log passes CHUNK_BYTES
N_PAUSES = 28                   # CLI pauses of PAUSE_S between filler lines → the stream outlasts FLUSH_S
PAUSE_S = 0.25

TIMED_CLI = f'''
import importlib.util, os, sys, time
spec = importlib.util.spec_from_file_location("fake_claude_timed", {str(FAKE_CLAUDE)!r})
fc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fc)
_times = open(os.environ["FAKE_CLAUDE_WRITE_TIMES"], "a")
_orig = fc._out

def _out(text):
    _orig(text)                                   # write + flush: returns once the pipe took it
    _times.write(repr(time.time()) + "\\n")
    _times.flush()

fc._out = _out
sys.exit(fc.main())
'''


def _line(obj) -> str:
    return json.dumps(obj, separators=(",", ":"))


def _todo(done: int, total: int = N_TODO_UPDATES) -> dict:
    todos = [{"content": f"S{i}", "status": "completed" if i < done else "pending",
              "activeForm": f"D{i}"} for i in range(total)]
    return {"type": "assistant", "message": {"role": "assistant", "content": [
        {"type": "tool_use", "id": f"toolu_todo_{done}", "name": "TodoWrite", "input": {"todos": todos}}]},
        "parent_tool_use_id": None}


def _scenario(path: Path) -> Path:
    """``N_LINES`` printed lines: init, the fixture app + manifest, 5 commits, 10 to-do updates, padded
    filler narration (no highlight) with short pauses, and the success result."""
    head = [{"type": "system", "subtype": "init", "session_id": "{{session_id}}", "model": "fake",
             "tools": ["Bash", "Write", "TodoWrite"], "mcp_servers": []},
            {"_copy_fixture": "mvp_fastapi"},
            {"_write": {"file_path": "code0.json", "content": json.dumps(
                {"version": 1, "kind": "asgi", "app": "app.main:app", "health_path": "/healthz"})}}]
    tail = [{"type": "result", "subtype": "success", "is_error": False, "num_turns": 9,
             "duration_ms": 60000, "result": "Phase 1 is committed and green.\nCODE0_DONE phase=1",
             "session_id": "{{session_id}}"}]
    printed = 1 + 2 + N_COMMITS * 4 + N_TODO_UPDATES + 1   # write/commit = tool_use + tool_result
    filler = N_LINES - printed
    body: list[dict] = []
    blocks = N_COMMITS
    per_block_filler = filler // blocks
    todos_per_block = N_TODO_UPDATES // blocks
    done = 0
    pause_every = max(1, filler // N_PAUSES)
    filled = 0
    for c in range(blocks):
        n_fill = per_block_filler + (filler - per_block_filler * blocks if c == blocks - 1 else 0)
        for i in range(n_fill):
            body.append({"type": "assistant", "message": {"role": "assistant", "content": [
                {"type": "text", "text": f"c{c} n{i} {FILLER_PAD}"}]}})
            filled += 1
            if filled % pause_every == 0:
                body.append({"_sleep": PAUSE_S})            # prints nothing
            if i % max(1, n_fill // todos_per_block) == 0 and done < (c + 1) * todos_per_block:
                done += 1
                body.append(_todo(done))
        body.append({"_write": {"file_path": f"app/part_{c}.py", "content": f"PART = {c}\n"}})
        body.append({"_commit": f"phase-1: part {c}"})
    while done < N_TODO_UPDATES:
        done += 1
        body.append(_todo(done))
    path.write_text("\n".join(_line(x) for x in head + body + tail) + "\n")
    return path


class Stall:
    """Blocks the live service's events and grants handlers for ``STALL_S`` from the first events call."""

    def __init__(self):
        self.until: float | None = None
        self.started_at: float | None = None
        self.lock = threading.Lock()
        self.hits = {"events": 0, "grants": 0}

    def wrap(self, name: str, fn, *, starts: bool):
        def stalled(*args, **kwargs):
            with self.lock:
                if self.until is None and starts:
                    self.started_at = time.time()
                    self.until = self.started_at + STALL_S
                until = self.until
            if until is not None and time.time() < until:
                with self.lock:
                    self.hits[name] += 1
                time.sleep(max(0.0, until - time.time()))
            return fn(*args, **kwargs)
        return stalled


def test_reader_never_waits_while_events_and_grants_hang(fake_claude, running_build, live_server, h,
                                                        monkeypatch, tmp_path):
    from sqlalchemy import select

    from code0.builds import internal_routes
    from code0.config import reset_settings
    from code0.db.engine import session_scope
    from code0.db.models import Event
    from code0.storage import get_storage

    stall = Stall()
    monkeypatch.setattr(internal_routes, "_worker_events",
                        stall.wrap("events", internal_routes._worker_events, starts=True))
    monkeypatch.setattr(internal_routes, "_worker_grants",
                        stall.wrap("grants", internal_routes._worker_grants, starts=False))
    live_server()
    cli = tmp_path / "timed_claude.py"
    cli.write_text(TIMED_CLI)
    times_file = tmp_path / "write_times.txt"
    fake_claude.use(_scenario(tmp_path / "nonblocking.jsonl"))
    monkeypatch.setenv("CODE0_CLAUDE_BIN", f"{sys.executable} {cli}")
    monkeypatch.setenv("FAKE_CLAUDE_WRITE_TIMES", str(times_file))
    reset_settings()
    b, claim = running_build()

    status = h.run_worker(b.id, claim, verify=h.VerifyStub([(True, None, "")]), timeout=240)

    assert status == "succeeded", h.last.output[-4000:]
    # the stall really covered the stream, on both endpoints
    times = [float(x) for x in times_file.read_text().split()]
    assert len(times) == N_LINES
    assert stall.started_at is not None and times[-1] < stall.until
    assert times[-1] - max(stall.started_at, times[0]) > FLUSH_S + 1   # the log came due by age, stalled
    assert stall.hits["events"] >= 1 and stall.hits["grants"] >= 1
    # the reader kept draining stdout: no write waited on a full pipe
    gaps = [b2 - a for a, b2 in zip(times, times[1:])]
    assert max(gaps) < MAX_GAP_S, f"largest gap {max(gaps):.2f}s at line {gaps.index(max(gaps)) + 2}"

    # after the stall: every highlight once, in order, all before the terminal status event
    with session_scope() as s:
        rows = s.execute(select(Event.seq, Event.kind, Event.idem, Event.detail)
                         .where(Event.build_id == b.id).order_by(Event.seq)).all()
    worker_rows = [r for r in rows if r.idem]
    numbers = [int(r.idem.rsplit(":", 1)[1]) for r in worker_rows]
    assert numbers == list(range(1, len(numbers) + 1))
    assert len({r.idem.rsplit(":", 1)[0] for r in worker_rows}) == 1       # one worker run
    assert [r.kind for r in worker_rows].count("commit") == N_COMMITS
    assert [r.kind for r in worker_rows].count("progress") >= N_TODO_UPDATES // 2
    raw = get_storage().read_log(b.id)
    assert raw.count(b"\n") == N_LINES and len(raw) > CHUNK_BYTES          # due by size too
    terminal = next(r.seq for r in rows if r.kind == "status" and r.detail.get("status") == "succeeded")
    assert max(r.seq for r in worker_rows) < terminal
    row = h.build_row(b.id)
    assert (row.status, row.bundle_kind) == ("succeeded", "repo")
