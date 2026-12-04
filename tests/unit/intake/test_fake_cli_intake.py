"""The fake CLI can drive intake rounds + a build from ONE scenario dir (used by 1F's e2e)."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"
FAKE = FIXTURES / "fake_claude.py"
E2E = FIXTURES / "intake" / "e2e"


def run(d: Path, prompt: str, fmt: str = "json") -> str:
    out = subprocess.run([sys.executable, str(FAKE), "-p", "--output-format", fmt], input=prompt,
                         capture_output=True, text=True, env={"FAKE_CLAUDE_SCENARIO": str(d),
                                                              "PATH": "/usr/bin:/bin"}, timeout=30)
    assert out.returncode == 0, out.stderr
    return out.stdout


def result(stdout: str) -> dict:
    return json.loads(json.loads(stdout.strip().splitlines()[-1])["result"])


def test_e2e_dir_rounds_brief_and_build(tmp_path):
    d = tmp_path / "s"
    shutil.copytree(E2E, d)
    (d / "build.jsonl").write_text(json.dumps({"type": "result", "subtype": "success",
                                               "is_error": False, "result": "BUILD"}) + "\n")
    assert result(run(d, "This is round 1. Decide whether another round is needed."))["round"] == 1
    assert result(run(d, "This is round 2. Decide whether another round is needed."))["round"] == 2
    assert result(run(d, "This is round 3. Decide whether another round is needed."))["round"] == 3
    assert result(run(d, "This is round 4. Decide whether another round is needed."))["kind"] == "brief"
    # Last allowed round / "Just build it": brief even though round_1.json exists.
    assert result(run(d, "This is round 1. This is the last allowed round: reply with the brief now."
                      ))["kind"] == "brief"
    assert '"result": "BUILD"' in run(d, "/zero-shot-harness:zero-shot-build ...", "stream-json")
