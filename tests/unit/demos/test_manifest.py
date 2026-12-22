"""Run manifest code0.json: parse/validate/check (spec/agent.md §4.4)."""

from __future__ import annotations

import json
import os

import pytest

from code0.demos.manifest import Manifest, ManifestError, check, load, parse


def _repo(tmp_path, manifest, lock=True):
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "pyproject.toml").write_text("[project]\nname='x'\nversion='0'\n")
    if lock:
        # Phase 5 (M6): ``check`` also wants the server in the lock
        # (a regular dependency of the root project, F3)
        (tmp_path / "uv.lock").write_text(
            'version = 1\n\n[[package]]\nname = "x"\nversion = "0"\nsource = { virtual = "." }\n'
            'dependencies = [{ name = "gunicorn" }, { name = "uvicorn" }]\n'
            '\n[[package]]\nname = "gunicorn"\n\n[[package]]\nname = "uvicorn"\n')
    if manifest is not None:
        (tmp_path / "code0.json").write_text(manifest if isinstance(manifest, str) else json.dumps(manifest))
    return tmp_path


def test_valid_manifests():
    m = parse('{"version": 1, "kind": "asgi", "app": "app.main:app", "health_path": "/healthz"}')
    assert m == Manifest(version=1, kind="asgi", app="app.main:app", health_path="/healthz")
    assert parse('{"version": 1, "kind": "wsgi", "app": "wsgi:app"}').health_path == "/"


@pytest.mark.parametrize("raw,needle", [
    ("", "not valid JSON"),
    ("[1]", "must be a JSON object"),
    ('{"version": 2, "kind": "asgi", "app": "a:b"}', "version"),
    ('{"version": 1, "kind": "django", "app": "a:b"}', "kind"),
    ('{"version": 1, "kind": "asgi"}', "app"),
    ('{"version": 1, "kind": "asgi", "app": "a.b"}', "package.module:attribute"),
    ('{"version": 1, "kind": "asgi", "app": "a:b; rm -rf /"}', "package.module:attribute"),
    ('{"version": 1, "kind": "asgi", "app": "a:b", "health_path": "healthz"}', "health_path"),
    ('{"version": 1, "kind": "asgi", "app": "a:b", "health_path": "//evil.com"}', "health_path"),
    ('{"version": 1, "kind": "asgi", "app": "a:b", "health_path": "/../x"}', "health_path"),
    ('{"version": 1, "kind": "asgi", "app": "a:b", "cmd": "bash"}', "unknown key"),
    ('{"version": 1, "kind": "asgi", "app": "a:b\\n"}', "package.module:attribute"),
])
def test_invalid_manifests_have_plain_problems(raw, needle):
    with pytest.raises(ManifestError) as exc:
        parse(raw)
    assert needle in str(exc.value)


def test_too_large_and_non_utf8():
    with pytest.raises(ManifestError, match="too large"):
        parse(b" " * 20000)
    with pytest.raises(ManifestError, match="UTF-8"):
        parse(b"\xff\xfe")


def test_check_and_load(tmp_path):
    ok = _repo(tmp_path / "ok", {"version": 1, "kind": "wsgi", "app": "wsgi:app"})
    assert check(ok) is None and load(ok).kind == "wsgi"
    (tmp_path / "none").mkdir()
    assert "missing" in check(_repo(tmp_path / "none", None))
    (tmp_path / "nolock").mkdir()
    assert "uv.lock" in check(_repo(tmp_path / "nolock", {"version": 1, "kind": "wsgi",
                                                           "app": "wsgi:app"}, lock=False))


def test_symlinked_manifest_is_refused(tmp_path):
    (tmp_path / "r").mkdir()
    repo = _repo(tmp_path / "r", None)
    target = tmp_path / "elsewhere.json"
    target.write_text('{"version": 1, "kind": "wsgi", "app": "wsgi:app"}')
    os.symlink(target, repo / "code0.json")
    assert "symlink" in check(repo)
