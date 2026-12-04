#!/usr/bin/env python3
"""Stub build worker for slice 1D tests — stands in for ``python -m code0.worker`` (slice 1B).

Invoked by ``LocalRunner`` as ``CODE0_WORKER_CMD="<python> tests/fixtures/stub_worker.py"`` →
``... stub_worker.py run <build_id>``. Talks to the same Postgres as the server (inherited env).

Env:
- ``STUB_WORKER_DIR`` (required): writes ``<id>.json`` = ``{argv, pid, pgid, token_sha256, cwd,
  grandchild_pid?, ask_result?}`` and waits for ``<id>.release`` to finish successfully.
- ``STUB_WORKER_MODE``:
  * ``hold`` (default): heartbeat every 0.3 s, poll ``cancel_requested``; cancel → ``cancelled``;
    release file → ``succeeded`` (demo ready).
  * ``ignore_term``: ignores SIGTERM, starts a ``sleep`` grandchild in its group, never finishes
    (the server must SIGKILL the group).
  * ``crash``: exits 3 at once without touching the build.
  * ``ask``: posts one ``ask_user`` call to ``/internal/builds/<id>/questions`` with the bearer
    token, polls until answered/assumed (calling ``/assume`` after the deadline), records the
    answers, then behaves like ``hold``.
- ``CODE0_BUILD_TOKEN_SOURCE=mint`` (set by ``CloudRunJobRunner``) with no ``CODE0_BUILD_TOKEN``: mints
  its own token like the real worker (``code0.worker.token.mint_build_token``).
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


def _record(path: Path, **fields) -> None:
    data = json.loads(path.read_text()) if path.exists() else {}
    data.update(fields)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data))
    tmp.replace(path)


def _heartbeat_and_check(build_id: str) -> tuple[str, bool]:
    from sqlalchemy import update

    from code0.db.engine import session_scope
    from code0.db.models import Build, utcnow

    with session_scope() as s:
        s.execute(update(Build).where(Build.id == build_id).values(heartbeat_at=utcnow()))
        b = s.get(Build, build_id)
        return b.status, bool(b.cancel_requested)


def _finish(build_id: str, status: str) -> None:
    from code0 import events
    from code0.builds import queue
    from code0.db.engine import session_scope
    from code0.db.models import utcnow

    with session_scope() as s:
        b = queue.lock_build(s, build_id)
        if b.status in ("succeeded", "failed", "cancelled"):
            return
        b.finished_at = utcnow()
        queue.retire_token(b)
        if status == "succeeded":
            b.demo_status = "ready"
            b.result_summary = "CODE0_DONE phase=1"
            events.append(s, build_id, "demo_ready", "Demo ready", {"url": f"/apps/{build_id}/"})
            queue.set_status(s, b, "succeeded")
            events.append(s, build_id, "done", "Done", {})
        else:
            queue.set_status(s, b, "cancelled")
            events.append(s, build_id, "cancelled", "Cancelled", {})


def _ask(build_id: str, token: str, rec: Path) -> None:
    import httpx

    from code0.config import get_settings

    base = get_settings().effective_internal_url
    headers = {"Authorization": f"Bearer {token}"}
    with httpx.Client(base_url=base, headers=headers, timeout=10) as c:
        r = c.post(f"/internal/builds/{build_id}/questions", json=ASK_INPUT)
        r.raise_for_status()
        card_id = r.json()["card_id"]
        deadline = r.json()["deadline_at"]
        _record(rec, card_id=card_id)
        from datetime import datetime

        dl = datetime.fromisoformat(deadline)
        while True:
            _heartbeat_and_check(build_id)
            state = c.get(f"/internal/builds/{build_id}/questions/{card_id}").json()
            if state["status"] in ("answered", "assumed", "cancelled"):
                _record(rec, ask_result=state)
                return
            from code0.db.models import utcnow

            if utcnow() >= dl:
                state = c.post(f"/internal/builds/{build_id}/questions/{card_id}/assume").json()
                _record(rec, ask_result=state)
                return
            time.sleep(0.2)


def main() -> int:
    if len(sys.argv) != 3 or sys.argv[1] != "run":
        print("usage: stub_worker.py run <build_id>", file=sys.stderr)
        return 2
    build_id = sys.argv[2]
    out_dir = Path(os.environ["STUB_WORKER_DIR"])
    rec = out_dir / f"{build_id}.json"
    release = out_dir / f"{build_id}.release"
    mode = os.environ.get("STUB_WORKER_MODE", "hold")
    token = os.environ.get("CODE0_BUILD_TOKEN", "")
    env_token = bool(token)
    if not token and os.environ.get("CODE0_BUILD_TOKEN_SOURCE") == "mint":
        from code0.worker.token import mint_build_token

        token = mint_build_token(build_id)
    _record(rec, argv=sys.argv, env_token=env_token, pid=os.getpid(), pgid=os.getpgid(0), cwd=os.getcwd(), mode=mode,
            token_sha256=hashlib.sha256(token.encode()).hexdigest() if token else None)
    if mode == "crash":
        return 3
    if mode == "ignore_term":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        child = subprocess.Popen(["sleep", "300"])
        _record(rec, grandchild_pid=child.pid)
        while True:
            _heartbeat_and_check(build_id)
            time.sleep(0.3)
    if mode == "ask":
        _ask(build_id, token, rec)
    while True:
        status, cancel = _heartbeat_and_check(build_id)
        if status in ("succeeded", "failed", "cancelled"):
            return 0
        if cancel or release.exists():
            final = "cancelled" if cancel else "succeeded"
            _finish(build_id, final)
            if os.environ.get("STUB_WORKER_NOTIFY") == "1":
                from code0.worker.token import notify_finished

                _record(rec, notified=notify_finished(build_id, token, final))
            return 0
        time.sleep(0.3)


if __name__ == "__main__":
    sys.exit(main())
