"""``python -m code0`` refuses to start on bad config with one line, no traceback, no values."""

from __future__ import annotations

import os
import subprocess
import sys

import pytest

SECRET_ISH = "short-secret-value"


def _unused_port() -> int:
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest.mark.parametrize("env, expect", [
    ({"CODE0_ENV": "production", "CODE0_DEV_LOGIN": "1", "CODE0_SESSION_SECRET": "s" * 40},
     "CODE0_DEV_LOGIN=1 is only allowed with CODE0_ENV=local"),
    ({"CODE0_SESSION_SECRET": SECRET_ISH}, "CODE0_SESSION_SECRET must be at least 32 characters"),
    ({"CODE0_PORT": "not-a-port"}, "CODE0_PORT:"),
])
def test_refuses_with_one_line(env, expect):
    # An unused high port first (a case may override it): a regression that lets the server
    # start must never bind the developer's live code0 on 8001 (audit R4).
    child_env = {**os.environ, "CODE0_ENV_FILE": "", "CODE0_PORT": str(_unused_port()), **env}
    r = subprocess.run([sys.executable, "-m", "code0"], env=child_env, capture_output=True,
                       text=True, timeout=60)
    assert r.returncode == 2
    lines = [ln for ln in r.stderr.splitlines() if ln.strip()]
    assert len(lines) == 1 and lines[0].startswith("refusing to start: ")
    assert expect in lines[0]
    assert "Traceback" not in r.stderr and SECRET_ISH not in r.stderr and "not-a-port" not in r.stderr
