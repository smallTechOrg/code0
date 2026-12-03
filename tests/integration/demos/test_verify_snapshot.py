"""``demos.launcher.verify_snapshot`` — what the build worker (1B) calls before ``succeeded``."""

from __future__ import annotations

import json
import os

import pytest

from code0.demos import launcher
from code0.storage import get_storage


def _no_leftovers(settings) -> None:
    tmp = settings.data_path / "tmp"
    assert not tmp.exists() or not any(tmp.iterdir())


@pytest.mark.parametrize("fixture", ["mvp_fastapi", "mvp_flask"])
def test_fixture_mvps_verify_ok(make_build, make_snapshot, settings, fixture):
    b = make_build(status="running")
    make_snapshot(fixture, b.id)
    v = launcher.verify_snapshot(b.id, get_storage())
    assert v.ok, (v.reason, v.log_tail)
    assert v.reason is None
    _no_leftovers(settings)


def test_missing_module_fails_with_log_tail(make_build, make_snapshot, settings):
    b = make_build(status="running")

    def broken(repo):
        (repo / "code0.json").write_text(json.dumps(
            {"version": 1, "kind": "wsgi", "app": "nope_missing:app", "health_path": "/"}))

    make_snapshot("mvp_flask", b.id, mutate=broken)
    v = launcher.verify_snapshot(b.id, get_storage())
    assert not v.ok
    assert f"/apps/{b.id}/" in v.reason
    assert "nope_missing" in v.log_tail
    _no_leftovers(settings)


def test_missing_bundle_and_bad_id(make_build):
    b = make_build(status="running")
    v = launcher.verify_snapshot(b.id, get_storage())
    assert not v.ok and v.reason == "No demo for this build"
    bad = launcher.verify_snapshot("../../etc", get_storage())
    assert not bad.ok and bad.reason == "invalid build id"


def test_invalid_manifest_is_reported(make_build, make_snapshot):
    b = make_build(status="running")
    make_snapshot("mvp_fastapi", b.id, mutate=lambda r: (r / "code0.json").write_text(
        '{"version": 1, "kind": "rails", "app": "app.main:app"}'))
    v = launcher.verify_snapshot(b.id, get_storage())
    assert not v.ok and "code0.json is invalid" in v.reason and "kind" in v.reason


def test_absolute_links_outside_base_path_fail(make_build, make_snapshot):
    b = make_build(status="running")

    def hardcode(repo):
        main = repo / "app" / "main.py"
        main.write_text(main.read_text().replace('href="{css}"', 'href="/static/app.css"'))

    make_snapshot("mvp_fastapi", b.id, mutate=hardcode)
    v = launcher.verify_snapshot(b.id, get_storage())
    assert not v.ok and '"/static/app.css"' in v.reason


def test_symlink_escaping_the_app_is_rejected(make_build, make_snapshot):
    b = make_build(status="running")

    def escape(repo):
        os.symlink("/etc/passwd", repo / "static" / "passwd")
        os.symlink("../../..", repo / "static" / "up")

    make_snapshot("mvp_fastapi", b.id, mutate=escape)
    v = launcher.verify_snapshot(b.id, get_storage())
    assert not v.ok and "symlink pointing outside" in v.reason


def test_symlink_inside_the_app_is_fine(make_build, make_snapshot):
    b = make_build(status="running")
    make_snapshot("mvp_fastapi", b.id,
                  mutate=lambda r: os.symlink("app.css", r / "static" / "alias.css"))
    v = launcher.verify_snapshot(b.id, get_storage())
    assert v.ok, (v.reason, v.log_tail)
