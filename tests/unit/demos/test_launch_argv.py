"""Slice 5C (M6): the demo server comes from the MVP's own lockfile — ``uv run --frozen --no-sync``,
no ``--with`` — and only a legacy MVP (no server in its ``uv.lock``) gets the pinned fallback
(spec/architecture.md → Interfaces "Demo launch commands", "Demo start control")."""

from __future__ import annotations

import logging
import re
import shutil
import sys
from pathlib import Path

import pytest

from code0.demos import launcher, manifest
from code0.demos.manifest import Manifest

BID = "b_abcdefghij"
FIXTURES = Path(__file__).resolve().parents[2] / "fixtures"
ASGI = Manifest(version=1, kind="asgi", app="app.main:app")
WSGI = Manifest(version=1, kind="wsgi", app="wsgi:app")


@pytest.fixture
def uv_bin(monkeypatch):
    from code0.config import reset_settings

    monkeypatch.setenv("CODE0_UV_BIN", "/opt/uv --quiet")
    reset_settings()
    yield
    reset_settings()


def _lock(tmp_path: Path, *names: str, raw: str | None = None) -> Path:
    """A uv.lock whose root project (``source = { virtual = "." }``) depends on every one of ``names``."""
    deps = ", ".join(f'{{ name = "{n}" }}' for n in names)
    body = raw if raw is not None else (
        f'version = 1\n\n[[package]]\nname = "mvp"\nversion = "0.1.0"\nsource = {{ virtual = "." }}\n'
        f"dependencies = [{deps}]\n" + "".join(
            f'\n[[package]]\nname = "{n}"\nversion = "1.0"\n' for n in names))
    (tmp_path / "uv.lock").write_text(body)
    return tmp_path


# ---- server_in_lock -----------------------------------------------------------------------------------


def test_server_in_lock_reads_the_package_table(tmp_path):
    d = _lock(tmp_path, "fastapi", "uvicorn")
    assert launcher.server_in_lock(d, "asgi") is True
    assert launcher.server_in_lock(d, "wsgi") is False
    d = _lock(tmp_path, "flask", "gunicorn")
    assert launcher.server_in_lock(d, "wsgi") is True
    assert launcher.server_in_lock(d, "asgi") is False


@pytest.mark.parametrize("raw", [
    None,                                         # no uv.lock at all
    "this is [not toml",                          # unreadable
    'version = 1\npackage = "uvicorn"\n',          # wrong shape
    'version = 1\n# name = "uvicorn"\n[[package]]\nname = "uvicorn-extras"\n',   # a comment / other name
])
def test_server_in_lock_is_false_for_missing_or_malformed_locks(tmp_path, raw):
    if raw is not None:
        _lock(tmp_path, raw=raw)
    assert launcher.server_in_lock(tmp_path, "asgi") is False


_ROOT = 'version = 1\n\n[[package]]\nname = "mvp"\nversion = "0.1.0"\nsource = {{ {src} = "." }}\n'


def test_server_only_in_an_extra_or_a_group_is_not_in_the_lock(tmp_path):
    """(F3) ``uv sync --frozen`` installs neither the root's extras nor non-default groups."""
    extra = _ROOT.format(src="virtual") + (
        'dependencies = [{ name = "fastapi" }]\n\n[package.optional-dependencies]\n'
        'serve = [{ name = "uvicorn" }]\n\n[[package]]\nname = "fastapi"\nversion = "1"\n'
        '\n[[package]]\nname = "uvicorn"\nversion = "1"\n')
    assert launcher.server_in_lock(_lock(tmp_path, raw=extra), "asgi") is False
    group = _ROOT.format(src="editable") + (
        'dependencies = [{ name = "fastapi" }]\n\n[package.dev-dependencies]\n'
        'dev = [{ name = "uvicorn" }]\n\n[[package]]\nname = "fastapi"\nversion = "1"\n'
        '\n[[package]]\nname = "uvicorn"\nversion = "1"\n')
    assert launcher.server_in_lock(_lock(tmp_path, raw=group), "asgi") is False
    # an extra of a DEPENDENCY's package (not the root's) that no regular entry asks for → not installed
    dep_extra = _ROOT.format(src="virtual") + (
        'dependencies = [{ name = "fastapi" }]\n\n[[package]]\nname = "fastapi"\nversion = "1"\n'
        '\n[package.optional-dependencies]\nstandard = [{ name = "uvicorn" }]\n'
        '\n[[package]]\nname = "uvicorn"\nversion = "1"\n')
    assert launcher.server_in_lock(_lock(tmp_path, raw=dep_extra), "asgi") is False


def test_server_as_a_transitive_regular_dependency_is_in_the_lock(tmp_path):
    """(F3) reachable through ``dependencies`` → installed by ``uv sync --frozen``."""
    transitive = _ROOT.format(src="virtual") + (
        'dependencies = [{ name = "web-kit" }]\n\n[[package]]\nname = "web-kit"\nversion = "1"\n'
        'dependencies = [{ name = "uvicorn" }]\n\n[[package]]\nname = "uvicorn"\nversion = "1"\n')
    assert launcher.server_in_lock(_lock(tmp_path, raw=transitive), "asgi") is True
    # a regular entry asking for a dependency's extra (fastapi[standard] → uvicorn) is installed too
    via_extra = _ROOT.format(src="editable") + (
        'dependencies = [{ name = "fastapi", extra = ["standard"] }]\n'
        '\n[[package]]\nname = "fastapi"\nversion = "1"\n'
        '\n[package.optional-dependencies]\nstandard = [{ name = "uvicorn" }]\n'
        '\n[[package]]\nname = "uvicorn"\nversion = "1"\n')
    assert launcher.server_in_lock(_lock(tmp_path, raw=via_extra), "asgi") is True


def test_server_in_a_lock_without_a_root_project_is_not_in_the_lock(tmp_path):
    flat = 'version = 1\n\n[[package]]\nname = "uvicorn"\nversion = "1"\n'
    assert launcher.server_in_lock(_lock(tmp_path, raw=flat), "asgi") is False


def test_symlinked_lock_is_not_trusted(tmp_path):
    real = _lock(tmp_path / "real", "fastapi", "uvicorn") if (tmp_path / "real").mkdir() is None else None
    assert launcher.server_in_lock(real, "asgi") is True
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "uv.lock").symlink_to(real / "uv.lock")
    assert launcher.server_in_lock(repo, "asgi") is False


def test_server_in_lock_unknown_kind_is_false(tmp_path):
    assert launcher.server_in_lock(_lock(tmp_path, "uvicorn"), "rsgi") is False


def _pad_over_cap(lock: Path) -> None:
    pad = "# " + "x" * 1021 + "\n"
    with open(lock, "a") as f:
        f.write(pad * (launcher.LOCK_MAX_BYTES // len(pad) + 1))
    assert lock.stat().st_size > launcher.LOCK_MAX_BYTES


def test_a_lock_over_the_size_cap_is_never_parsed_and_has_no_server(tmp_path, monkeypatch):
    """(5C fix round 2) a uv.lock over ``LOCK_MAX_BYTES`` (4 MB) counts as "no server": legacy launch
    when serving, a failed manifest check in the worker — and it is never handed to the TOML parser."""
    assert launcher.LOCK_MAX_BYTES == 4 * 1024 * 1024
    d = _repo(tmp_path, "mvp_fastapi")
    assert launcher.server_in_lock(d, "asgi") is True and manifest.check(d) is None
    _pad_over_cap(d / "uv.lock")
    parsed = []
    real_tomllib = launcher.tomllib

    class Recording:
        TOMLDecodeError = real_tomllib.TOMLDecodeError

        @staticmethod
        def loads(text):
            parsed.append(len(text))
            return real_tomllib.loads(text)

    monkeypatch.setattr(launcher, "tomllib", Recording)
    assert launcher.server_in_lock(d, "asgi") is False
    problem = manifest.check(d)
    assert problem is not None and "uvicorn is not in uv.lock" in problem
    assert parsed == []


def test_lock_size_cap_boundary(tmp_path, monkeypatch):
    d = _lock(tmp_path, "fastapi", "uvicorn")
    size = (d / "uv.lock").stat().st_size
    monkeypatch.setattr(launcher, "LOCK_MAX_BYTES", size)
    assert launcher.server_in_lock(d, "asgi") is True            # exactly at the cap: parsed
    monkeypatch.setattr(launcher, "LOCK_MAX_BYTES", size - 1)
    assert launcher.server_in_lock(d, "asgi") is False           # one byte over: not parsed


def test_start_with_legacy_given_never_reads_the_lock(tmp_path, monkeypatch):
    """The demo manager decides ``legacy`` off the loop and passes it: ``start`` must not re-read."""
    d = tmp_path / BID
    d.mkdir()
    _lock(d, "uvicorn")
    monkeypatch.setattr(launcher, "server_in_lock",
                        lambda *a: (_ for _ in ()).throw(AssertionError("read the lock")))
    seen = {}

    def argv(build_id, manifest_, port, legacy=False):
        seen["legacy"] = legacy
        return [sys.executable, "-c", "import time; time.sleep(30)"]

    monkeypatch.setattr(launcher, "launch_argv", argv)
    for legacy in (False, True):
        proc = launcher.start(BID, d, ASGI, 40003, legacy=legacy)
        launcher.stop(proc, grace_s=0.5)
        assert seen["legacy"] is legacy


@pytest.mark.parametrize("fixture,kind,has", [
    ("mvp_fastapi", "asgi", True), ("mvp_spy", "asgi", True), ("mvp_flask", "wsgi", True),
    ("mvp_legacy", "asgi", False),
])
def test_fixture_lockfiles(fixture, kind, has):
    assert launcher.server_in_lock(FIXTURES / fixture, kind) is has


# ---- launch argv --------------------------------------------------------------------------------------


def test_launch_argv_server_from_the_lock_has_no_sync_and_no_with(uv_bin):
    asgi = launcher.launch_argv(BID, ASGI, 4321)
    assert asgi == ["/opt/uv", "--quiet", "run", "--frozen", "--no-sync", "uvicorn", "app.main:app",
                    "--host", "127.0.0.1", "--port", "4321", "--root-path", f"/apps/{BID}"]
    wsgi = launcher.launch_argv(BID, WSGI, 4321)
    assert wsgi[:6] == ["/opt/uv", "--quiet", "run", "--frozen", "--no-sync", "gunicorn"]
    assert "--bind" in wsgi and "127.0.0.1:4321" in wsgi
    assert not any(a.startswith("--with") for a in asgi + wsgi)


def test_launch_argv_legacy_pins_an_exact_version(uv_bin):
    asgi = launcher.launch_argv(BID, ASGI, 4321, True)
    assert asgi[:8] == ["/opt/uv", "--quiet", "run", "--frozen", "--no-sync",
                        "--with", f"uvicorn=={launcher.LEGACY_UVICORN}", "uvicorn"]
    wsgi = launcher.launch_argv(BID, WSGI, 4321, True)
    assert wsgi[:8] == ["/opt/uv", "--quiet", "run", "--frozen", "--no-sync",
                        "--with", f"gunicorn=={launcher.LEGACY_GUNICORN}", "gunicorn"]


def test_legacy_pins_are_exact_versions_and_uvicorn_matches_code0s_own_lock():
    for v in (launcher.LEGACY_UVICORN, launcher.LEGACY_GUNICORN):
        assert re.fullmatch(r"\d+\.\d+\.\d+", v), v
    lock = (Path(__file__).resolve().parents[3] / "uv.lock").read_text()
    assert f'name = "uvicorn"\nversion = "{launcher.LEGACY_UVICORN}"' in lock


def _start(monkeypatch, d: Path, m: Manifest):
    seen = {}

    def argv(build_id, manifest_, port, legacy=False):
        seen["legacy"] = legacy
        return [sys.executable, "-c", "import time; time.sleep(30)"]

    monkeypatch.setattr(launcher, "launch_argv", argv)
    proc = launcher.start(BID, d, m, 40002)
    launcher.stop(proc, grace_s=0.5)
    return seen["legacy"]


def test_start_uses_the_lock_server_and_logs_nothing_legacy(tmp_path, monkeypatch, caplog):
    d = tmp_path / BID
    d.mkdir()
    _lock(d, "uvicorn")
    with caplog.at_level(logging.INFO, logger="code0.demos"):
        assert _start(monkeypatch, d, ASGI) is False
    assert not [r for r in caplog.records if getattr(r, "action", None) == "legacy_server"]


def test_start_without_the_server_in_the_lock_falls_back_and_logs_legacy_server_once(
        tmp_path, monkeypatch, caplog):
    d = tmp_path / BID
    d.mkdir()
    _lock(d, "flask")
    with caplog.at_level(logging.INFO, logger="code0.demos"):
        assert _start(monkeypatch, d, WSGI) is True
    legacy = [r for r in caplog.records if getattr(r, "action", None) == "legacy_server"]
    assert len(legacy) == 1
    assert legacy[0].build_id == BID and legacy[0].server == f"gunicorn=={launcher.LEGACY_GUNICORN}"


# ---- the worker's manifest check ----------------------------------------------------------------------


def _repo(tmp_path: Path, fixture: str) -> Path:
    d = tmp_path / fixture
    shutil.copytree(FIXTURES / fixture, d, ignore=shutil.ignore_patterns(".venv", "data", "__pycache__"))
    return d


@pytest.mark.parametrize("fixture", ["mvp_fastapi", "mvp_flask", "mvp_spy"])
def test_manifest_check_passes_with_the_server_in_the_lock(tmp_path, fixture):
    assert manifest.check(_repo(tmp_path, fixture)) is None


def test_manifest_check_names_the_missing_server(tmp_path):
    problem = manifest.check(_repo(tmp_path, "mvp_legacy"))
    assert problem is not None
    assert "uvicorn" in problem and "uv.lock" in problem and "--no-sync" in problem


def test_manifest_check_missing_gunicorn_for_wsgi(tmp_path):
    d = _repo(tmp_path, "mvp_flask")
    lock = (d / "uv.lock").read_text()
    (d / "uv.lock").write_text(lock.replace('name = "gunicorn"', 'name = "gunicorn-not"'))
    problem = manifest.check(d)
    assert problem is not None and "gunicorn" in problem


def test_manifest_load_still_accepts_a_legacy_repo(tmp_path):
    """Serving an existing (pre-5C) MVP must not fail at ``prepare``: only the worker's ``check``
    demands the server; ``load`` (used by ``prepare``) does not."""
    assert manifest.load(_repo(tmp_path, "mvp_legacy")).kind == "asgi"
