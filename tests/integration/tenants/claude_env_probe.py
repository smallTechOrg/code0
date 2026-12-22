#!/usr/bin/env python3
"""A wrapper "claude" for 4C tests: records how the Claude login reached the CLI, then runs the fake CLI.

Appends one JSON line to ``$FAKE_CLAUDE_ENV_PROBE`` per call: ``{"token_sha256": <sha256 of
CLAUDE_CODE_OAUTH_TOKEN or null>, "argv": [...]}`` — a hash, so the probe file never holds the token
either — and then ``exec``s ``tests/fixtures/fake_claude.py`` with the same argv/stdin/env.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path

FAKE = Path(__file__).resolve().parents[2] / "fixtures" / "fake_claude.py"

token = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN")
probe = os.environ.get("FAKE_CLAUDE_ENV_PROBE")
if probe:
    with open(probe, "a", encoding="utf-8") as f:
        f.write(json.dumps({
            "token_sha256": hashlib.sha256(token.encode()).hexdigest() if token else None,
            "argv": sys.argv[1:],
        }) + "\n")
os.execv(sys.executable, [sys.executable, str(FAKE), *sys.argv[1:]])
