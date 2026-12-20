"""Slice 5C (M6): real processes. An MVP whose lock carries its server starts with
``uv run --frozen --no-sync <server>`` (no ``--with``); a pre-Phase-5 MVP without it (``mvp_legacy``)
still serves, through the pinned ``--with uvicorn==LEGACY_UVICORN`` fallback, logging
``demo action=legacy_server`` once per start (spec/architecture.md → Interfaces, "Demo start control")."""

from __future__ import annotations

import logging
import shlex

import pytest

from code0.demos import launcher
from code0.storage import get_storage

LEGACY_TEXT = "Fixture legacy MVP says hello"


def _launch_lines(manager, build_id: str) -> list[list[str]]:
    """The ``$ <argv>`` lines ``launcher.start`` wrote into the demo's log."""
    st = manager.states[build_id]
    text = launcher.log_path(manager.dir_for(st)).read_text()
    return [shlex.split(line[2:]) for line in text.splitlines()
            if line.startswith("$ ") and " run " in line]


def _legacy_records(caplog, build_id: str):
    return [r for r in caplog.records
            if getattr(r, "action", None) == "legacy_server" and getattr(r, "build_id", None) == build_id]


async def test_legacy_mvp_is_served_with_the_pinned_server(h, live, ready_build, make_snapshot, caplog):
    client, manager = live
    b = ready_build()
    make_snapshot("mvp_legacy", b.id)
    with caplog.at_level(logging.INFO, logger="code0.demos"):
        page = await h.wait_served(client, f"/apps/{b.id}/", timeout=60)
    assert page.status_code == 200, page.text
    assert LEGACY_TEXT in page.text

    (argv,) = _launch_lines(manager, b.id)
    i = argv.index("run")
    assert argv[i:i + 5] == ["run", "--frozen", "--no-sync", "--with",
                             f"uvicorn=={launcher.LEGACY_UVICORN}"]
    assert argv[i + 5] == "uvicorn"
    (rec,) = _legacy_records(caplog, b.id)
    assert rec.server == f"uvicorn=={launcher.LEGACY_UVICORN}"


@pytest.mark.parametrize("fixture,text", [("mvp_fastapi", "Fixture FastAPI MVP says hello"),
                                          ("mvp_flask", "Fixture Flask MVP says hello")])
async def test_an_mvp_with_its_server_in_the_lock_runs_it_without_with(h, live, ready_build, make_snapshot,
                                                                       caplog, fixture, text):
    client, manager = live
    b = ready_build()
    make_snapshot(fixture, b.id)
    with caplog.at_level(logging.INFO, logger="code0.demos"):
        page = await h.wait_served(client, f"/apps/{b.id}/", timeout=60)
    assert page.status_code == 200 and text in page.text
    (argv,) = _launch_lines(manager, b.id)
    i = argv.index("run")
    assert argv[i:i + 3] == ["run", "--frozen", "--no-sync"]
    assert not any(a.startswith("--with") for a in argv)
    assert _legacy_records(caplog, b.id) == []


def test_verify_snapshot_uses_the_same_launch_for_a_legacy_mvp(make_build, make_snapshot, caplog):
    """The worker's demo check runs the same command as serving: a legacy snapshot verifies."""
    b = make_build(status="running")
    make_snapshot("mvp_legacy", b.id)
    with caplog.at_level(logging.INFO, logger="code0.demos"):
        v = launcher.verify_snapshot(b.id, get_storage())
    assert v.ok, (v.reason, v.log_tail)
    assert "--no-sync" in v.log_tail and f"uvicorn=={launcher.LEGACY_UVICORN}" in v.log_tail
    assert len(_legacy_records(caplog, b.id)) == 1
