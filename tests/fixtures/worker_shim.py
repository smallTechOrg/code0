#!/usr/bin/env python3
"""The real build worker (``code0.worker.__main__.main``) in a subprocess, with test seams (slice 4B).

``tests/fixtures/worker_harness.py`` starts it as ``<python> worker_shim.py run <build_id>`` with the
env a ``LocalRunner`` gives a worker: **no** ``CODE0_DATABASE_URL`` / ``CODE0_TEST_DATABASE_URL`` /
``CLAUDE_CODE_OAUTH_TOKEN`` / secrets, ``CODE0_STORAGE=service``, ``CODE0_BUILD_CLAIM`` and
``CODE0_INTERNAL_URL`` = a live service on a free port. Before anything else it makes the database
engine (and the queue) unimportable, so a test passes only if the worker reaches its build purely
through the internal API.

Seams (``CODE0_TEST_WORKER_HOOKS``, JSON), all optional:

- ``rpc_dir`` + ``verify`` / ``wait``: the worker's demo check / wait function call back into the test
  process (``req-<n>.json`` → ``resp-<n>.json``), so a test keeps its in-process ``VerifyStub`` /
  ``WaitRecorder`` / custom callables;
- ``result``: the file ``BuildWorker.run()``'s return value is written to;
- ``chunk_bytes`` / ``flush_s``: ``ServiceBucket`` log chunking (due chunks go up on its background
  flusher, as in production — ``append_log`` never uploads);
- ``faults``: ``{"put_file": "oserror"}`` → every ``ServiceBucket.put_file`` raises ``OSError`` (each
  attempt appended to ``<rpc_dir>/faults.log``).
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

FORBIDDEN_ENV = ("CODE0_DATABASE_URL", "CODE0_TEST_DATABASE_URL", "CLAUDE_CODE_OAUTH_TOKEN",
                 "CODE0_SESSION_SECRET", "CODE0_ZER0_CLIENT_SECRET", "CODE0_GITHUB_TOKEN",
                 "CODE0_MCP_TOKEN", "CODE0_CREDENTIALS_KEY")


def _seal() -> None:
    leaked = [k for k in FORBIDDEN_ENV if k in os.environ]
    if leaked:
        print(f"worker_shim: forbidden env in the worker: {leaked}", file=sys.stderr)
        sys.exit(97)
    if os.environ.get("CODE0_STORAGE") != "service":
        print("worker_shim: CODE0_STORAGE must be 'service'", file=sys.stderr)
        sys.exit(97)
    for name in ("code0.db.engine", "code0.builds.queue"):
        sys.modules[name] = None  # type: ignore[assignment]


class Rpc:
    def __init__(self, directory: str):
        self.dir = Path(directory)
        self.n = 0

    def call(self, kind: str, payload: dict, timeout: float = 600) -> dict:
        self.n += 1
        req = self.dir / f"req-{os.getpid()}-{self.n}.json"
        resp = self.dir / f"resp-{os.getpid()}-{self.n}.json"
        tmp = req.with_suffix(".tmp")
        tmp.write_text(json.dumps({"kind": kind, "payload": payload}))
        tmp.replace(req)
        deadline = time.monotonic() + timeout
        while not resp.exists():
            if time.monotonic() > deadline:
                raise RuntimeError(f"no answer to {kind}")
            time.sleep(0.02)
        data = json.loads(resp.read_text())
        resp.unlink(missing_ok=True)
        if data.get("error"):
            raise RuntimeError(data["error"])
        return data["result"]


def main() -> int:
    _seal()
    hooks = json.loads(os.environ.pop("CODE0_TEST_WORKER_HOOKS", "") or "{}")
    import code0.worker.session as wsession
    from code0.storage import service as svc

    rpc = Rpc(hooks["rpc_dir"]) if hooks.get("rpc_dir") else None

    original_init = wsession.BuildWorker.__init__

    def init(self, *args, **kwargs):
        if rpc is not None and hooks.get("verify"):
            from code0.demos.launcher import VerifyResult

            def verify(build_id, storage):
                r = rpc.call("verify", {"build_id": build_id})
                return VerifyResult(r["ok"], r.get("reason"), r.get("log_tail") or "")

            kwargs.setdefault("verify", verify)
        if rpc is not None and hooks.get("wait"):
            kwargs.setdefault("wait", lambda seconds: bool(rpc.call("wait", {"seconds": seconds})["stop"]))
        original_init(self, *args, **kwargs)

    wsession.BuildWorker.__init__ = init

    if hooks.get("result"):
        original_run = wsession.BuildWorker.run

        def run(self):
            status = original_run(self)
            Path(hooks["result"]).write_text(json.dumps({"status": status}))
            return status

        wsession.BuildWorker.run = run

    if hooks.get("chunk_bytes") or hooks.get("flush_s"):
        original_sb_init = svc.ServiceBucket.__init__

        def sb_init(self, *args, **kwargs):
            if hooks.get("chunk_bytes"):
                kwargs.setdefault("chunk_bytes", int(hooks["chunk_bytes"]))
            if hooks.get("flush_s"):
                kwargs.setdefault("flush_s", float(hooks["flush_s"]))
            original_sb_init(self, *args, **kwargs)

        svc.ServiceBucket.__init__ = sb_init

    faults = hooks.get("faults") or {}
    if faults.get("put_file") == "oserror":
        log_path = Path(hooks.get("rpc_dir") or ".") / "faults.log"

        def broken_put(self, key, src):
            with open(log_path, "a") as f:
                f.write(key + "\n")
            raise OSError("disk full")

        svc.ServiceBucket.put_file = broken_put
        import code0.worker.checkpoint as cp

        cp.RETRY_S = 0.01

    from code0.worker.__main__ import main as worker_main

    return worker_main(sys.argv[1:])


if __name__ == "__main__":
    sys.exit(main())
