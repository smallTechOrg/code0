"""``code0.claude.onboarding`` — the CLI's global config marker (spec/architecture.md → Deploy).

Token-only auth with a fresh HOME (Cloud Run) makes ``claude -p`` answer "Not logged in" unless the
global config holds ``{"hasCompletedOnboarding":true}``. The helper creates it when missing and never
touches an existing file. Temp dirs only: every test points ``CLAUDE_CONFIG_DIR`` / ``HOME`` into
``tmp_path`` (the conftest already isolates ``CLAUDE_CONFIG_DIR``); the real ``~/.claude.json`` is never
read or written.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
import sys
from pathlib import Path

import pytest

from code0.claude import cli, onboarding


def _env(**kw: str) -> dict[str, str]:
    return {"PATH": os.environ.get("PATH", ""), **kw}


# ---- path resolution (as the CLI 2.1.x resolves it) -------------------------------------------------


def test_path_uses_claude_config_dir_when_set(tmp_path):
    env = _env(HOME=str(tmp_path / "home"), CLAUDE_CONFIG_DIR=str(tmp_path / "cfg"))
    assert onboarding.global_config_path(env) == tmp_path / "cfg" / ".claude.json"
    assert onboarding.legacy_config_path(env) == tmp_path / "cfg" / ".config.json"


def test_path_falls_back_to_home(tmp_path):
    env = _env(HOME=str(tmp_path / "home"))
    assert onboarding.global_config_path(env) == tmp_path / "home" / ".claude.json"
    assert onboarding.legacy_config_path(env) == tmp_path / "home" / ".claude" / ".config.json"
    blank = _env(HOME=str(tmp_path / "home"), CLAUDE_CONFIG_DIR="  ")
    assert onboarding.global_config_path(blank) == tmp_path / "home" / ".claude.json"


def test_default_env_is_the_process_env(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "proc-cfg"))
    assert onboarding.global_config_path() == tmp_path / "proc-cfg" / ".claude.json"
    assert onboarding.ensure_onboarded() is True
    assert (tmp_path / "proc-cfg" / ".claude.json").is_file()


# ---- create when missing ---------------------------------------------------------------------------


def test_creates_the_file_in_a_fresh_home(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    assert onboarding.ensure_onboarded(_env(HOME=str(home))) is True
    path = home / ".claude.json"
    assert json.loads(path.read_text()) == {"hasCompletedOnboarding": True}
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert not (home / ".claude").exists()           # nothing else written


def test_creates_the_file_under_claude_config_dir_making_the_dir(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    cfg = tmp_path / "nested" / "cfg"
    assert onboarding.ensure_onboarded(_env(HOME=str(home), CLAUDE_CONFIG_DIR=str(cfg))) is True
    assert json.loads((cfg / ".claude.json").read_text()) == {"hasCompletedOnboarding": True}
    assert not (home / ".claude.json").exists()       # CLAUDE_CONFIG_DIR wins, HOME untouched


def test_second_call_is_a_no_op(tmp_path):
    env = _env(CLAUDE_CONFIG_DIR=str(tmp_path / "cfg"))
    assert onboarding.ensure_onboarded(env) is True
    before = (tmp_path / "cfg" / ".claude.json").stat()
    assert onboarding.ensure_onboarded(env) is False
    assert (tmp_path / "cfg" / ".claude.json").stat().st_mtime_ns == before.st_mtime_ns


def test_missing_home_dir_is_not_created(tmp_path):
    home = tmp_path / "no-such-home"
    assert onboarding.ensure_onboarded(_env(HOME=str(home))) is False
    assert not home.exists()


def test_unwritable_location_is_logged_not_raised(tmp_path, caplog):
    if os.geteuid() == 0:  # pragma: no cover - root ignores the mode
        pytest.skip("root can write anywhere")
    home = tmp_path / "ro-home"
    home.mkdir()
    home.chmod(0o500)
    try:
        assert onboarding.ensure_onboarded(_env(HOME=str(home))) is False
    finally:
        home.chmod(0o700)
    assert not (home / ".claude.json").exists()
    assert any(r.getMessage() == "claude_onboarding_write_failed" for r in caplog.records)


@pytest.mark.parametrize("fail_after", [0, 1])  # first write fails / a short write, then failure
def test_a_failed_write_removes_the_partial_file_and_is_not_raised(tmp_path, monkeypatch, caplog,
                                                                     fail_after):
    """A write failure after the O_EXCL create (disk full, quota) is logged, never raised, and the
    empty/partial file is removed — otherwise it counts as an existing config forever."""
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    path = cfg / ".claude.json"
    real_write = os.write
    calls = []

    def failing_write(fd, data):
        calls.append(len(data))
        if len(calls) > fail_after:
            raise OSError(28, "No space left on device")
        return real_write(fd, bytes(data[:1]))

    monkeypatch.setattr(onboarding.os, "write", failing_write)
    assert onboarding.ensure_onboarded(_env(CLAUDE_CONFIG_DIR=str(cfg))) is False
    assert not os.path.lexists(path)
    assert any(r.getMessage() == "claude_onboarding_write_failed" for r in caplog.records)
    monkeypatch.setattr(onboarding.os, "write", real_write)
    assert onboarding.ensure_onboarded(_env(CLAUDE_CONFIG_DIR=str(cfg))) is True  # retried next call
    assert json.loads(path.read_text())["hasCompletedOnboarding"] is True


# ---- never overwrite --------------------------------------------------------------------------------


@pytest.mark.parametrize("content", [
    b'{"hasCompletedOnboarding":false,"theme":"dark"}',   # has the key, other value
    b'{"numStartups": 42, "projects": {}}\n',              # lacks the key: still left alone
    b"",                                                   # empty
    b"not json at all",                                    # malformed
])
def test_never_overwrites_an_existing_file(tmp_path, content):
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    path = cfg / ".claude.json"
    path.write_bytes(content)
    path.chmod(0o644)
    before = path.stat()
    assert onboarding.ensure_onboarded(_env(CLAUDE_CONFIG_DIR=str(cfg))) is False
    assert path.read_bytes() == content                    # byte-identical
    after = path.stat()
    assert (after.st_mtime_ns, after.st_ino, stat.S_IMODE(after.st_mode)) == \
        (before.st_mtime_ns, before.st_ino, 0o644)


def test_never_follows_or_replaces_a_symlink(tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    target = tmp_path / "elsewhere.json"                   # dangling on purpose
    (home / ".claude.json").symlink_to(target)
    assert onboarding.ensure_onboarded(_env(HOME=str(home))) is False
    assert (home / ".claude.json").is_symlink() and not target.exists()


def test_legacy_config_counts_as_an_existing_config(tmp_path):
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    (cfg / ".config.json").write_text('{"legacy": true}')
    assert onboarding.ensure_onboarded(_env(CLAUDE_CONFIG_DIR=str(cfg))) is False
    assert not (cfg / ".claude.json").exists()
    assert (cfg / ".config.json").read_text() == '{"legacy": true}'


def test_a_file_created_concurrently_is_not_overwritten(tmp_path, monkeypatch):
    """O_EXCL: if another process creates the file between the check and the open, it is kept."""
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    path = cfg / ".claude.json"
    real_open = os.open

    def racing_open(p, flags, mode=0o777):
        if Path(p) == path:
            path.write_bytes(b'{"winner": 1}')
        return real_open(p, flags, mode)

    monkeypatch.setattr(onboarding.os, "open", racing_open)
    assert onboarding.ensure_onboarded(_env(CLAUDE_CONFIG_DIR=str(cfg))) is False
    assert path.read_bytes() == b'{"winner": 1}'


# ---- every CLI invocation path ------------------------------------------------------------------------

PROBE = ("import json, os, sys; p = os.path.join(os.environ['CLAUDE_CONFIG_DIR'], '.claude.json'); "
         "sys.stdin.read(); print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False, "
         "'result': open(p).read() if os.path.exists(p) else 'MISSING'}))")


def test_run_json_creates_the_file_before_the_cli_starts(tmp_path):
    cfg = tmp_path / "cfg"
    env = _env(HOME=str(tmp_path), CLAUDE_CONFIG_DIR=str(cfg))
    res = cli.run_json("hi", argv=[sys.executable, "-c", PROBE], cwd=tmp_path / "cwd", env=env,
                       kind="credential_check", timeout_s=30)
    assert res.ok, res
    assert json.loads(res.result_text) == {"hasCompletedOnboarding": True}   # the child saw it


def test_run_stream_creates_the_file_before_the_cli_starts(tmp_path):
    cfg = tmp_path / "cfg"
    env = _env(HOME=str(tmp_path), CLAUDE_CONFIG_DIR=str(cfg))
    lines = []
    cli.run_stream("hi", argv=[sys.executable, "-c", PROBE], cwd=tmp_path, env=env, kind="build",
                   on_line=lambda raw, parsed: lines.append(parsed))
    assert json.loads(lines[-1]["result"]) == {"hasCompletedOnboarding": True}


def test_run_json_keeps_an_existing_file(tmp_path):
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    (cfg / ".claude.json").write_bytes(b'{"mine": true}')
    env = _env(HOME=str(tmp_path), CLAUDE_CONFIG_DIR=str(cfg))
    res = cli.run_json("hi", argv=[sys.executable, "-c", PROBE], cwd=tmp_path / "cwd", env=env,
                       kind="credential_check", timeout_s=30)
    assert res.result_text == '{"mine": true}'
    assert (cfg / ".claude.json").read_bytes() == b'{"mine": true}'


def _seen_by_run_json(monkeypatch, module):
    """Replace ``module.cli.run_json`` by a recorder of whether the file existed at call time (the
    real ``run_json`` would create it itself — this proves the caller's own explicit call)."""
    seen = {}

    def fake_run_json(prompt, *, argv, cwd, env, kind, **kw):
        seen["kind"] = kind
        seen["existed"] = onboarding.global_config_path(env).is_file()
        return cli.JsonResult(ok=True, envelope={}, result_text="OK", is_error=False, exit_code=0,
                              stderr_tail="", duration_ms=1)

    monkeypatch.setattr(module.cli, "run_json", fake_run_json)
    return seen


def test_test_login_ensures_the_file_before_its_cli_call(monkeypatch, tmp_path):
    from code0.tenants import service

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "fresh-cfg"))
    seen = _seen_by_run_json(monkeypatch, service)
    assert service.check_login("smalltech")["ok"] is True
    assert seen == {"kind": "credential_check", "existed": True}


def test_intake_ensures_the_file_before_its_cli_call(monkeypatch, tmp_path):
    from code0.intake import service

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "fresh-cfg"))
    seen = _seen_by_run_json(monkeypatch, service)
    assert service._call("p", kind="intake", build_id="b_onboard001", tenant="smalltech", pool="owner") == "OK"
    assert seen == {"kind": "intake", "existed": True}


# ---- the worker: after a session-snapshot restore ------------------------------------------------------


def _seams():
    """The in-process worker fakes of ``tests/unit/worker/test_session_api_seams.py`` (importlib mode
    puts no test dir on sys.path, so load it by path)."""
    import importlib.util

    path = Path(__file__).resolve().parents[1] / "worker" / "test_session_api_seams.py"
    spec = importlib.util.spec_from_file_location("_onboarding_seams", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.STREAMS, mod.FakeApi, mod.make_claim, mod.ok_verify


def test_worker_ensures_the_file_after_a_snapshot_restore(fake_claude, settings, monkeypatch):
    """A checkpoint restore may replace ~/.claude / HOME content (here: the restore wipes the whole
    config dir, ``.claude.json`` included). The worker re-creates the file after the restore and
    before the CLI runs, and an existing file is left byte-identical."""
    from code0.storage.local import LocalBucket
    from code0.worker import checkpoint, claude_session, workspace
    from code0.worker import session as wsession
    from code0.worker.checkpoint import Checkpointer
    STREAMS, FakeApi, make_claim, ok_verify = _seams()

    bucket = LocalBucket(settings.data_path / "bucket")
    claim = make_claim(resume_attempts=1)
    ws = workspace.prepare(claim.build, "tok", settings)
    (ws / "README.md").write_text("hi\n")
    workspace.git(ws, "add", "-A")
    workspace.git(ws, "commit", "-q", "-m", "scaffold: first commit")
    assert Checkpointer(ws, claim.build.id, bucket, lambda: {"claude_session_id": None}).snapshot(force=True)
    shutil.rmtree(ws)

    cfg = claude_session.config_dir()
    order: list[str] = []
    real_restore, real_ensure = checkpoint.restore_session, onboarding.ensure_onboarded

    def restore_session(*a, **kw):
        ok = real_restore(*a, **kw)
        shutil.rmtree(cfg, ignore_errors=True)            # the restore replaced HOME content
        order.append("restore")
        return ok

    def ensure(env=None):
        created = real_ensure(env)
        order.append(f"ensure:{created}")
        return created

    real_run_stream = wsession.cli.run_stream

    def run_stream(*a, **kw):
        order.append(f"cli:{(cfg / '.claude.json').is_file()}")
        return real_run_stream(*a, **kw)

    monkeypatch.setattr(wsession.checkpoint, "restore_session", restore_session)
    monkeypatch.setattr(wsession.onboarding, "ensure_onboarded", ensure)
    monkeypatch.setattr(wsession.cli, "run_stream", run_stream)
    fake_claude.use(STREAMS / "build_resume_ok.jsonl")

    assert wsession.BuildWorker(claim, FakeApi(), storage=bucket, verify=ok_verify).run() == "succeeded"
    assert order[0] == "restore"
    assert order[1] == "ensure:True"                      # re-created right after the restore
    assert "cli:True" in order and all(o != "cli:False" for o in order)
    assert order.index("ensure:True") < order.index("cli:True")
    assert json.loads((cfg / ".claude.json").read_text()) == {"hasCompletedOnboarding": True}


def test_worker_leaves_an_existing_file_byte_identical(fake_claude, settings):
    from code0.storage.local import LocalBucket
    from code0.worker import claude_session
    from code0.worker import session as wsession
    STREAMS, FakeApi, make_claim, ok_verify = _seams()

    cfg = claude_session.config_dir()
    cfg.mkdir(parents=True, exist_ok=True)
    content = b'{"numStartups": 3, "oauthAccount": {"x": 1}}'
    (cfg / ".claude.json").write_bytes(content)
    fake_claude.use(STREAMS / "build_resume_ok.jsonl")
    bucket = LocalBucket(settings.data_path / "bucket")
    assert wsession.BuildWorker(make_claim(), FakeApi(), storage=bucket, verify=ok_verify).run() \
        == "succeeded"
    assert (cfg / ".claude.json").read_bytes() == content
