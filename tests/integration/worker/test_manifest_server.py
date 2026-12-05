"""Slice 5C (M6): a new build whose ``uv.lock`` lacks the server (uvicorn for asgi) is a manifest problem
— the worker (DB-less subprocess, fake CLI) sends the repair prompt naming it, and after the repairs
run out the build fails ``no_manifest`` (spec/architecture.md → "Demo start control", M6)."""

from __future__ import annotations

import json
from pathlib import Path


def _stream(tmp_path: Path, h, fixture: str, name: str) -> Path:
    """``build_resume_ok.jsonl`` with its ``_copy_fixture`` pointed at ``fixture``."""
    lines = []
    for raw in (h.STREAMS / "build_resume_ok.jsonl").read_text().splitlines():
        try:
            obj = json.loads(raw)
        except ValueError:
            obj = None
        if isinstance(obj, dict) and "_copy_fixture" in obj:
            raw = json.dumps({"_copy_fixture": fixture})
        lines.append(raw)
    out = tmp_path / name
    out.write_text("\n".join(lines) + "\n")
    return out


def test_server_missing_from_the_lock_gets_the_repair_prompt_then_no_manifest(fake_claude, running_build,
                                                                             h, tmp_path):
    legacy = _stream(tmp_path, h, "mvp_legacy", "build_legacy_lock.jsonl")
    fake_claude.use(legacy, resume=legacy)
    b, token = running_build()
    verify = h.VerifyStub([(True, None, "")] * 3)
    assert h.run_worker(b.id, token, verify=verify) == "failed"

    calls = fake_claude.calls()
    assert len(calls) == 3 and all("--resume" in c["argv"] for c in calls[1:])
    repair = calls[1]["stdin"]
    assert repair.startswith("code0 tried to start your app as a demo and it failed: uvicorn is not in "
                             "uv.lock")
    assert "--no-sync" in repair and f"/apps/{b.id}/" in repair
    assert verify.calls == []                       # never verified: the manifest check refused first
    row = h.build_row(b.id)
    assert row.failure_kind == "no_manifest"
    assert "uvicorn is not in uv.lock" in row.output_tail
    titles = [e["title"] for e in h.build_events(b.id)]
    assert "Demo check failed — asking the agent to fix it (1 of 2)" in titles
    assert "Demo check failed — asking the agent to fix it (2 of 2)" in titles


def test_adding_the_server_in_the_repair_round_succeeds(fake_claude, running_build, h, tmp_path):
    legacy = _stream(tmp_path, h, "mvp_legacy", "build_legacy_lock.jsonl")
    fake_claude.use(legacy, resume=h.STREAMS / "build_resume_ok.jsonl")   # copies mvp_fastapi (has uvicorn)
    b, token = running_build()
    verify = h.VerifyStub([(True, None, "")])
    assert h.run_worker(b.id, token, verify=verify) == "succeeded"
    calls = fake_claude.calls()
    assert len(calls) == 2 and "uvicorn is not in uv.lock" in calls[1]["stdin"]
    assert verify.calls == [b.id]
