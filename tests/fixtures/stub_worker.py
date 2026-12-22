#!/usr/bin/env python3
"""Stub build worker for the builds tests — stands in for ``python -m code0.worker``.

Invoked by ``LocalRunner`` as ``CODE0_WORKER_CMD="<python> tests/fixtures/stub_worker.py"`` →
``... stub_worker.py run <build_id>`` (or by the fake Cloud Run Jobs API in
``tests/integration/builds/conftest.py``). Phase 4 (slice 4B, B3): like the real worker it has **no
database access** — the database engine and the queue are made unimportable at start — and reaches
its build only through the service's internal API (``code0.worker.api.WorkerApi``): it redeems the
one-time claim code from ``CODE0_BUILD_CLAIM`` for its bridge token, heartbeats, and finishes with a
``transition``.

Env:
- ``STUB_WORKER_DIR`` (required): writes ``<id>.json`` = ``{argv, pid, pgid, token_sha256, cwd,
  env_claim, env_db, claimed, grandchild_pid?, ask_result?}`` and waits for ``<id>.release`` to finish
  successfully.
- ``STUB_WORKER_MODE``:
  * ``hold`` (default): heartbeat every 0.3 s; cancel requested → transition ``cancelled``; release
    file → transition ``succeeded`` (demo ready).
  * ``ignore_term``: ignores SIGTERM, starts a ``sleep`` grandchild in its group, never finishes
    (the server must SIGKILL the group).
  * ``crash``: exits 3 at once without touching the build (not even claiming it).
  * ``ask``: posts one ``ask_user`` call to ``/internal/builds/<id>/questions`` with the bearer
    token, polls until answered/assumed (calling ``/assume`` after the deadline), records the
    answers, then behaves like ``hold``.
  * ``park`` (Phase 5, H3): a usage-limit pause = checkpoint and exit — transition ``paused``
    (``resets_at`` = now + ``STUB_WORKER_PARK_RESET_S``, default 1 s), records the answer
    (``pause``), transition ``parked`` and exits 0 (no ``/finished``). A start whose claim says
    ``after_limit`` (the re-dispatch) records ``after_limit: true`` and behaves like ``hold``.
- ``STUB_WORKER_NOTIFY=1``: after finishing (succeeded/cancelled) calls the real
  ``code0.worker.token.notify_finished`` → ``POST /internal/builds/<id>/finished``.
"""

from __future__ import annotations

import hashlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

ASK_INPUT = {
    "context": "Need to pick the storage for uploads",
    "questions": [{"question": "Where should uploaded files live?",
                   "options": [{"label": "Local disk", "description": "simple"},
                               {"label": "SQLite blobs", "description": "one file"}],
                   "multi_select": False, "default": ["Local disk"]}],
}
DB_ENV = ("CODE0_DATABASE_URL", "CODE0_TEST_DATABASE_URL")
SECRET_ENV = ("CLAUDE_CODE_OAUTH_TOKEN", "CODE0_SESSION_SECRET", "CODE0_ZER0_CLIENT_SECRET",
              "CODE0_GITHUB_TOKEN", "CODE0_MCP_TOKEN", "CODE0_CREDENTIALS_KEY", "CODE0_BUILD_TOKEN")


def _record(path: Path, **fields) -> None:
    data = json.loads(path.read_text()) if path.exists() else {}
    data.update(fields)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data))
    tmp.replace(path)


def _ask(api, build_id: str, token: str, rec: Path) -> None:
    import httpx

    headers = {"Authorization": f"Bearer {token}"}
    with httpx.Client(base_url=api.base_url, headers=headers, timeout=10) as c:
        r = c.post(f"/internal/builds/{build_id}/questions", json=ASK_INPUT)
        r.raise_for_status()
        card_id = r.json()["card_id"]
        deadline = r.json()["deadline_at"]
        _record(rec, card_id=card_id)
        from datetime import UTC, datetime

        dl = datetime.fromisoformat(deadline)
        while True:
            api.heartbeat()
            state = c.get(f"/internal/builds/{build_id}/questions/{card_id}").json()
            if state["status"] in ("answered", "assumed", "cancelled"):
                _record(rec, ask_result=state)
                return
            if datetime.now(UTC) >= dl:
                state = c.post(f"/internal/builds/{build_id}/questions/{card_id}/assume").json()
                _record(rec, ask_result=state)
                return
            time.sleep(0.2)


def main() -> int:
    if len(sys.argv) != 3 or sys.argv[1] != "run":
        print("usage: stub_worker.py run <build_id>", file=sys.stderr)
        return 2
    for name in ("code0.db.engine", "code0.builds.queue"):
        sys.modules[name] = None  # type: ignore[assignment]  # B3: no database in a worker
    build_id = sys.argv[2]
    out_dir = Path(os.environ["STUB_WORKER_DIR"])
    rec = out_dir / f"{build_id}.json"
    release = out_dir / f"{build_id}.release"
    mode = os.environ.get("STUB_WORKER_MODE", "hold")
    claim = os.environ.pop("CODE0_BUILD_CLAIM", "")
    facts = dict(argv=sys.argv, env_claim=bool(claim), pid=os.getpid(), pgid=os.getpgid(0),
                 cwd=os.getcwd(), mode=mode, env_db=[k for k in DB_ENV if k in os.environ],
                 env_secrets=[k for k in SECRET_ENV if k in os.environ],
                 env_storage=os.environ.get("CODE0_STORAGE"))
    if mode == "crash":
        _record(rec, **facts)
        return 3
    if not claim:
        # Started without a claim (runner mechanics tests): never touch the network — just hold
        # (ignore_term: ignore SIGTERM with a grandchild) until released or killed.
        _record(rec, **facts)
        if mode == "ignore_term":
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            child = subprocess.Popen(["sleep", "300"])
            _record(rec, grandchild_pid=child.pid)
        while not release.exists():
            time.sleep(0.3)
        return 0
    from code0.config import get_settings
    from code0.worker.api import ApiError, ApiGone, WorkerApi

    api = WorkerApi(get_settings().effective_internal_url, build_id, retry_budget_s=10)
    try:
        claimed = api.claim(claim)
    except ApiError as e:
        _record(rec, **facts, claimed=False, claim_error=e.__class__.__name__)
        return 1
    token = claimed.token
    # one write: a test that sees the pid also sees the claimed token's hash
    _record(rec, **facts, claimed=True, token_sha256=hashlib.sha256(token.encode()).hexdigest(),
            after_limit=claimed.build.after_limit)
    if mode == "park" and not claimed.build.after_limit:
        from datetime import UTC, datetime, timedelta

        ahead = float(os.environ.get("STUB_WORKER_PARK_RESET_S", "1"))
        resets = datetime.now(UTC) + timedelta(seconds=ahead)
        pause = api.transition({"to": "paused", "resets_at": resets.isoformat(),
                                "paused_until": resets.isoformat(), "shape": 1,
                                "rate_limit_type": "five_hour", "message": "limit (stub)"})
        _record(rec, pause=pause)
        parked = api.transition({"to": "parked"})
        _record(rec, parked=parked)
        return 0
    if mode == "ignore_term":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        child = subprocess.Popen(["sleep", "300"])
        _record(rec, grandchild_pid=child.pid)
        while True:
            try:
                api.heartbeat(budget_s=0)
            except ApiError:
                pass
            time.sleep(0.3)
    if mode == "ask":
        _ask(api, build_id, token, rec)
    while True:
        try:
            beat = api.heartbeat()
        except ApiGone:
            return 0                       # the build ended server-side
        if beat["status"] in ("succeeded", "failed", "cancelled"):
            return 0
        if beat["cancel_requested"] or release.exists():
            final = "cancelled" if beat["cancel_requested"] else "succeeded"
            body = {"to": final}
            if final == "succeeded":
                body["result_summary"] = "CODE0_DONE phase=1"
            try:
                api.transition(body)
            except ApiGone:
                return 0
            if os.environ.get("STUB_WORKER_NOTIFY") == "1":
                from code0.worker.token import notify_finished

                _record(rec, notified=notify_finished(build_id, token, final))
            return 0
        time.sleep(0.3)


if __name__ == "__main__":
    sys.exit(main())
