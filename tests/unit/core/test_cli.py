"""claude/cli.py: argv builders, env hygiene, run_json/run_stream against the fake CLI."""

import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from code0.claude import cli
from code0.config import Settings


def settings(**kw):
    return Settings(_env_file=None, session_secret="s" * 40, **kw)


# ---- argv --------------------------------------------------------------------------------------


def test_intake_argv_exact():
    s = settings(claude_bin="claude", intake_model="sonnet")
    assert cli.intake_argv(s) == [
        "claude", "-p", "--output-format", "json", "--model", "sonnet", "--effort", "low",
        "--tools", "", "--max-turns", "2", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}']
    no_effort = cli.intake_argv(settings(claude_bin="claude", intake_effort=""))
    assert "--effort" not in no_effort


def test_usage_policy_defaults_are_sonnet_low_everywhere(tmp_path, monkeypatch):
    # Owner policy (2026-12-06): every Claude call on Sonnet 5.5 at low effort to stretch usage limits.
    monkeypatch.setattr(cli, "discover_harness_dir", lambda: None)
    s = settings()
    assert (s.intake_model, s.intake_effort) == ("claude-sonnet-5-5", "low")
    assert (s.build_model, s.build_effort) == ("claude-sonnet-5-5", "low")
    for argv in (cli.intake_argv(s), cli.build_argv("m.json", s)):
        assert argv[argv.index("--model") + 1] == "claude-sonnet-5-5"
        assert argv[argv.index("--effort") + 1] == "low"
    explicit = cli.build_argv("m.json", s, model="opus", effort="high")
    assert explicit[explicit.index("--model") + 1] == "opus"
    assert explicit[explicit.index("--effort") + 1] == "high"


def test_intake_argv_disallowed_fallback():
    argv = cli.intake_argv(settings(), tools_flag=False)
    assert "--tools" not in argv and argv[argv.index("--disallowedTools") + 1].endswith(
        "AskUserQuestion")


def test_build_argv_with_model_harness_dir_and_resume(tmp_path):
    hdir = tmp_path / "harness"
    (hdir / "skills").mkdir(parents=True)
    s = settings(claude_bin="/opt/claude --flag", build_model="opus", harness_dir=str(hdir))
    argv = cli.build_argv(tmp_path / "mcp.json", s, resume_id="sess-1")
    assert argv[:2] == ["/opt/claude", "--flag"]
    for pair in (["--output-format", "stream-json"], ["--permission-mode", "bypassPermissions"],
                 ["--disallowedTools", "AskUserQuestion"], ["--mcp-config", str(tmp_path / "mcp.json")],
                 ["--model", "opus"], ["--plugin-dir", str(hdir)], ["--resume", "sess-1"]):
        i = argv.index(pair[0])
        assert argv[i:i + 2] == pair
    assert "--verbose" in argv and "--strict-mcp-config" in argv


def test_build_argv_empty_model_and_effort_omit_flags(tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "discover_harness_dir", lambda: None)
    argv = cli.build_argv("m.json", settings(build_model="", build_effort=""))
    assert "--model" not in argv and "--effort" not in argv
    assert "--resume" not in argv and "--plugin-dir" not in argv


def test_skillfile_mode_has_no_plugin_dir_and_reads_skill(tmp_path):
    s = settings(harness_mode="skillfile", harness_dir=str(tmp_path))
    assert "--plugin-dir" not in cli.build_argv("m.json", s)
    assert cli.harness_first_line(s) == (
        f"Read {tmp_path}/skills/zero-shot-build/SKILL.md and act as its ROOT SESSION for the "
        "build below.")
    assert cli.harness_first_line(settings()) == "/zero-shot-harness:zero-shot-build"


def test_discover_harness_dir(tmp_path, monkeypatch):
    plugin = tmp_path / "cache" / "zsh"
    (plugin / "skills").mkdir(parents=True)
    cfg = tmp_path / ".claude" / "plugins"
    cfg.mkdir(parents=True)
    (cfg / "installed_plugins.json").write_text(json.dumps({"plugins": {
        "zero-shot-harness@zero-shot-harness": [{"installPath": str(plugin)}]}}))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    assert cli.discover_harness_dir() == plugin
    (cfg / "installed_plugins.json").write_text("not json")
    assert cli.discover_harness_dir() is None


def test_mcp_config_document():
    doc = cli.mcp_config("b_x", "tok", settings(port=8001, answer_timeout_min=30), python="/py")
    server = doc["mcpServers"]["code0"]
    assert server["command"] == "/py" and server["args"] == ["-P", "-m", "code0.askbridge"]
    assert server["env"] == {"CODE0_API_URL": "http://127.0.0.1:8001", "CODE0_BUILD_ID": "b_x",
                             "CODE0_BUILD_TOKEN": "tok", "CODE0_ANSWER_TIMEOUT_MIN": "30.0"}


# ---- env hygiene -------------------------------------------------------------------------------


def test_child_env_strips_api_keys_and_sets_timeouts():
    base = {"PATH": "/bin", "ANTHROPIC_API_KEY": "sk-x", "ANTHROPIC_AUTH_TOKEN": "a",
            "CLAUDE_API_KEY": "c", "KEEP": "1"}
    env = cli.child_env("smalltech", settings(answer_timeout_min=30), base=base,
                        extra={"ANTHROPIC_API_KEY": "sneaky"})
    assert not {"ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_API_KEY"} & set(env)
    assert env["KEEP"] == "1" and env["PATH"] == "/bin"
    # Phase 3: (max(480, CODE0_ANSWER_TIMEOUT_MIN) + 10) * 60000 — outlasts any per-build timeout
    assert env["MCP_TOOL_TIMEOUT"] == str((480 + 10) * 60_000)
    assert env["DISABLE_AUTOUPDATER"] == "1"
    assert env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] == "1"
    assert "CLAUDE_CODE_OAUTH_TOKEN" not in env


def test_child_env_passes_owner_oauth_token(monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "oauth-abc")
    env = cli.child_env("smalltech", settings(), base={})
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "oauth-abc"


def test_child_env_scrubs_code0_config_and_secrets_but_keeps_cli_auth():
    """The bypassPermissions session (and everything it runs) never sees code0's own config:
    no session secret, Zer0 client secret or database URLs — not even via ``extra``."""
    base = {"PATH": "/bin", "HOME": "/home/owner", "LANG": "en_US.UTF-8",
            "CODE0_SESSION_SECRET": "s" * 40, "CODE0_ZER0_CLIENT_SECRET": "zer0-client-secret",
            "CODE0_DATABASE_URL": "postgresql+psycopg://code0:db-password@db/code0",
            "CODE0_TEST_DATABASE_URL": "postgresql+psycopg://code0:db-password@db/code0_test",
            "CODE0_PORT": "8001", "CODE0_ENV_FILE": "",
            "CLAUDE_CODE_OAUTH_TOKEN": "oauth-inherited"}
    env = cli.child_env("smalltech", settings(), base=base,
                        extra={"CODE0_SESSION_SECRET": "via-extra", "CODE0_DATABASE_URL": "via-extra"})
    assert [k for k in env if k.startswith("CODE0_")] == []
    assert not any("db-password" in v or "zer0-client-secret" in v for v in env.values())
    assert env["CLAUDE_CODE_OAUTH_TOKEN"] == "oauth-inherited"  # the CLI's own auth stays
    assert (env["PATH"], env["HOME"], env["LANG"]) == ("/bin", "/home/owner", "en_US.UTF-8")


PY_ENV = {"VIRTUAL_ENV": "/srv/code0/.venv", "PYTHONHOME": "/srv/py", "PYTHONPATH": "/srv/code0/src",
          "UV_PROJECT_ENVIRONMENT": "/app/.venv", "UV_ACTIVE": "1", "CONDA_PREFIX": "/opt/conda"}


def test_child_env_drops_code0s_python_environment_even_via_extra():
    """The build session's ``uv run`` must target the MVP's own ``.venv``: code0's VIRTUAL_ENV made uv
    warn (and the agent work around it with ``env -u VIRTUAL_ENV``); UV_PROJECT_ENVIRONMENT would
    sync the MVP into code0's venv."""
    base = {"PATH": "/usr/bin:/bin", "HOME": "/home/owner", "UV_CACHE_DIR": "/cache/uv", **PY_ENV}
    env = cli.child_env("smalltech", settings(), base=base, extra={"VIRTUAL_ENV": "/via/extra"})
    assert not set(cli.PYTHON_ENV_VARS) & set(env)
    assert env["UV_CACHE_DIR"] == "/cache/uv" and env["HOME"] == "/home/owner"


@pytest.mark.parametrize("path, expected", [
    ("/srv/code0/.venv/bin:/opt/homebrew/bin:/usr/bin:/bin", "/opt/homebrew/bin:/usr/bin:/bin"),
    ("/srv/code0/.venv/bin/:/usr/bin:/app/.venv/bin:/bin", "/usr/bin:/bin"),
    ("/usr/bin:/srv/code0/.venv/bin", "/usr/bin"),
    ("/home/x/.local/bin:/usr/bin:/bin", "/home/x/.local/bin:/usr/bin:/bin"),
    ("/srv/code0/.venv/bin", cli.DEFAULT_PATH),  # never an empty PATH
])
def test_child_env_takes_code0s_venv_off_path(path, expected):
    env = cli.child_env("smalltech", settings(), base={"PATH": path, **PY_ENV})
    assert env["PATH"] == expected


def test_child_env_takes_this_processs_venv_off_path_without_virtual_env(monkeypatch, tmp_path):
    """The image puts /app/.venv/bin first on PATH without exporting VIRTUAL_ENV — the running
    interpreter's own venv (``sys.prefix``) is dropped all the same; a relative entry is kept."""
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    monkeypatch.setattr(cli.sys, "prefix", str(venv))
    monkeypatch.setattr(cli.sys, "base_prefix", "/usr/local")
    env = cli.child_env("smalltech", settings(),
                        base={"PATH": f"{venv}/bin:.venv/bin:/usr/local/bin:/usr/bin"})
    assert env["PATH"] == ".venv/bin:/usr/local/bin:/usr/bin"


def test_child_env_keeps_path_when_not_in_a_venv(monkeypatch):
    monkeypatch.setattr(cli.sys, "base_prefix", cli.sys.prefix)
    env = cli.child_env("smalltech", settings(), base={"PATH": "/opt/py/bin:/usr/bin"})
    assert env["PATH"] == "/opt/py/bin:/usr/bin"


@pytest.mark.skipif(shutil.which("uv") is None, reason="uv not on PATH")
def test_uv_run_in_a_workspace_uses_the_workspace_venv_without_warning(tmp_path):
    """What the build session's ``uv run pytest`` sees: with code0's own venv active in the parent
    (VIRTUAL_ENV + its bin first on PATH), ``uv run`` in the MVP workspace still resolves uv, creates
    and uses the workspace ``.venv``, and prints no VIRTUAL_ENV mismatch warning."""
    own_venv = str(Path(sys.prefix))
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "pyproject.toml").write_text(
        '[project]\nname = "mvp"\nversion = "0.1.0"\nrequires-python = ">=3.9"\ndependencies = []\n')
    base = dict(os.environ)
    base.update({"VIRTUAL_ENV": own_venv, "UV_ACTIVE": "1",
                 "PATH": os.pathsep.join([f"{own_venv}/bin", base.get("PATH", "")])})
    env = cli.child_env("smalltech", settings(), base=base)
    assert f"{own_venv}/bin" not in env["PATH"].split(os.pathsep)
    uv = shutil.which("uv", path=env["PATH"])
    assert uv, "uv must stay reachable on the child PATH"
    r = subprocess.run([uv, "run", "--offline", "python", "-c", "import sys; print(sys.prefix)"],
                       cwd=ws, env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stderr
    assert Path(r.stdout.strip()).resolve() == (ws / ".venv").resolve()
    assert "does not match the project environment" not in r.stderr
    assert "VIRTUAL_ENV" not in r.stderr


def test_bridge_gets_its_settings_only_from_the_mcp_config():
    """What the ask bridge needs travels explicitly in mcp.json, so it never relies on the
    (scrubbed) CLI env: internal URL, build id, per-build token, answer timeout."""
    s = settings(internal_url="http://code0.internal:9000", answer_timeout_min=12)
    server = cli.mcp_config("b_abc", "per-build-token", s, python="/py")["mcpServers"]["code0"]
    assert server["env"] == {"CODE0_API_URL": "http://code0.internal:9000", "CODE0_BUILD_ID": "b_abc",
                             "CODE0_BUILD_TOKEN": "per-build-token", "CODE0_ANSWER_TIMEOUT_MIN": "12.0"}


def test_claude_available(tmp_path):
    assert cli.claude_available(settings(claude_bin=f"{sys.executable} {tmp_path}/missing.py")) is False
    assert cli.claude_available(settings(claude_bin="/definitely/not/here")) is False
    assert cli.claude_available(settings(claude_bin="")) is False
    assert cli.claude_available(settings(claude_bin=sys.executable)) is True


# ---- run_json ----------------------------------------------------------------------------------


def _env():
    return cli.child_env("smalltech", settings())


def test_run_json_happy_records_stdin_and_argv(fake_claude, tmp_path, capsys):
    reply = tmp_path / "reply.json"
    reply.write_text(json.dumps({"kind": "brief", "title": "T"}))
    fake_claude.use(reply)
    from code0.config import get_settings
    from code0.logging import setup_logging

    setup_logging("INFO")
    res = cli.run_json("THE PROMPT", argv=cli.intake_argv(get_settings()), cwd=tmp_path / "cwd",
                       env=cli.child_env("smalltech"), kind="intake", build_id="b_1")
    assert res.ok and not res.is_error and json.loads(res.result_text)["title"] == "T"
    assert res.session_id == "fake-session-0001"
    call = fake_claude.calls()[0]
    assert call["stdin"] == "THE PROMPT" and call["argv"][:3] == ["-p", "--output-format", "json"]
    out = capsys.readouterr().out
    assert '"event": "claude_call"' in out and '"kind": "intake"' in out
    assert "THE PROMPT" not in out


def test_run_json_error_envelope_and_exit(fake_claude, tmp_path):
    from code0.config import get_settings

    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"_envelope": {"type": "result", "is_error": True,
                                             "result": "Please run /login"}}))
    fake_claude.use(bad)
    res = cli.run_json("p", argv=cli.intake_argv(get_settings()), cwd=tmp_path, env=_env(),
                       kind="intake")
    assert not res.ok and res.error == "is_error" and res.result_text == "Please run /login"

    crash = tmp_path / "crash.json"
    crash.write_text(json.dumps({"_exit": 2, "_stderr": "boom"}))
    fake_claude.use(crash)
    res = cli.run_json("p", argv=cli.intake_argv(get_settings()), cwd=tmp_path, env=_env(),
                       kind="intake")
    assert not res.ok and res.error == "exit" and res.exit_code == 2 and "boom" in res.stderr_tail


def test_run_json_cli_missing(tmp_path):
    res = cli.run_json("p", argv=["/no/such/claude", "-p"], cwd=tmp_path, env=_env(), kind="intake")
    assert res.error == "cli_missing" and not res.ok


def test_run_json_timeout_kills(fake_claude, tmp_path):
    from code0.config import get_settings

    slow = tmp_path / "slow.jsonl"
    slow.write_text('{"_sleep": 30}\n')
    fake_claude.use(slow)
    t = time.monotonic()
    res = cli.run_json("p", argv=cli.intake_argv(get_settings()), cwd=tmp_path, env=_env(),
                       kind="intake", timeout_s=1)
    assert res.error == "timeout" and time.monotonic() - t < 15


# ---- run_stream --------------------------------------------------------------------------------


def test_run_stream_lines_init_result(fake_claude, tmp_path):
    from code0.config import get_settings

    stream = tmp_path / "s.jsonl"
    stream.write_text("\n".join([
        '{"type":"system","subtype":"init","session_id":"{{session_id}}","model":"m"}',
        'not json at all',
        '{"type":"assistant","message":{"content":[{"type":"text","text":"hi"}]}}',
        '{"type":"result","subtype":"success","is_error":false,"result":"CODE0_DONE phase=1","num_turns":3}',
    ]) + "\n")
    fake_claude.use(stream)
    seen = []
    res = cli.run_stream("BUILD", argv=cli.build_argv("m.json", get_settings()), cwd=tmp_path,
                         env=_env(), kind="build", on_line=lambda raw, ev: seen.append((raw, ev)))
    assert res.exit_code == 0 and res.lines == 4 and not res.cancelled
    assert res.init_event["model"] == "m" and res.session_id == "fake-session-0001"
    assert res.result_event["result"] == "CODE0_DONE phase=1"
    assert seen[1] == ("not json at all", None)
    assert fake_claude.calls()[0]["stdin"] == "BUILD"


def test_run_stream_cancel_kills_process_group(fake_claude, tmp_path):
    from code0.config import get_settings

    stream = tmp_path / "long.jsonl"
    stream.write_text('{"type":"system","subtype":"init","session_id":"s"}\n{"_sleep": 60}\n')
    fake_claude.use(stream)
    t = time.monotonic()
    res = cli.run_stream("p", argv=cli.build_argv("m.json", get_settings()), cwd=tmp_path,
                         env=_env(), kind="build", should_cancel=lambda: time.monotonic() - t > 1)
    assert res.cancelled and res.result_event is None and time.monotonic() - t < 15


def test_run_stream_crash_without_result(fake_claude, tmp_path):
    from code0.config import get_settings

    stream = tmp_path / "crash.jsonl"
    stream.write_text('{"_stderr": "segfault-ish"}\n{"_exit": 7}\n')
    fake_claude.use(stream)
    res = cli.run_stream("p", argv=cli.build_argv("m.json", get_settings()), cwd=tmp_path,
                         env=_env(), kind="build")
    assert res.exit_code == 7 and res.result_event is None and "segfault-ish" in res.stderr_tail


def test_run_stream_cli_missing(tmp_path):
    res = cli.run_stream("p", argv=["/no/such/claude"], cwd=tmp_path, env=_env(), kind="build")
    assert res.cli_missing and res.exit_code is None


# ---- process-group hygiene (QA B2) -------------------------------------------------------------


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except (ProcessLookupError, PermissionError):  # macOS answers EPERM for a zombie-only group
        return False
    return True


def _wait_gone(pgid: int, timeout_s: float) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if not _group_alive(pgid):
            return True
        time.sleep(0.05)
    return not _group_alive(pgid)


def _kill_leftovers(pgids):
    for pgid in pgids:
        if _group_alive(pgid):
            os.killpg(pgid, signal.SIGKILL)


def _in_thread(fn, timeout_s: float):
    """Run ``fn`` in a daemon thread; returns (finished, {"result"|"error": …}) — a hang fails the
    test instead of wedging the suite."""
    box: dict = {}

    def target():
        try:
            box["result"] = fn()
        except BaseException as e:  # noqa: BLE001 — handed to the test
            box["error"] = e

    t = threading.Thread(target=target, daemon=True)
    t.start()
    t.join(timeout_s)
    return not t.is_alive(), box


# A CLI-like leader that starts a long-lived helper (think: a dev server the harness launched)
# in its own process group, then reports a result and exits.
LEAVES_A_SERVER = (
    "import json, subprocess\n"
    "subprocess.Popen(['sleep', '60'], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,"
    " stderr=subprocess.DEVNULL)\n"
    "print(json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False,"
    " 'result': 'done'}), flush=True)\n"
)

INIT_LINE = '{"type":"system","subtype":"init","session_id":"{{session_id}}","model":"fake"}'
RESULT_LINE = '{"type":"result","subtype":"success","is_error":false,"result":"done"}'


def _raise_in_callback(raw, ev):
    raise RuntimeError("highlight handler failed (e.g. the DB is down)")


@pytest.mark.parametrize("scenario", ["slow", "big_output"])
def test_run_stream_callback_error_kills_the_cli_promptly(fake_claude, tmp_path, scenario):
    """Regression (QA B2): a raising on_line used to wait for the whole session (slow) or
    deadlock with the CLI blocked on its full stdout pipe (big output)."""
    from code0.config import get_settings

    if scenario == "slow":
        lines = [INIT_LINE, '{"_sleep": 60}', RESULT_LINE]
    else:  # ~1.5 MB of output: far more than a pipe buffer holds
        chatter = json.dumps({"type": "assistant", "message": {"content": [
            {"type": "text", "text": "x" * 500}]}})
        lines = [INIT_LINE] + [chatter] * 3000 + [RESULT_LINE]
    stream = tmp_path / f"{scenario}.jsonl"
    stream.write_text("\n".join(lines) + "\n")
    fake_claude.use(stream)
    pgids: list[int] = []
    started = time.monotonic()

    finished, box = _in_thread(lambda: cli.run_stream(
        "p", argv=cli.build_argv("m.json", get_settings()), cwd=tmp_path, env=_env(), kind="build",
        on_line=_raise_in_callback, on_start=lambda p: pgids.append(p.pid)), timeout_s=20)
    try:
        assert finished, "run_stream hung after its on_line callback raised"
        assert isinstance(box.get("error"), RuntimeError)
        assert time.monotonic() - started < 15
        assert not _group_alive(pgids[0]), "the CLI's process group outlived run_stream"
    finally:
        _kill_leftovers(pgids)


def test_run_stream_on_start_error_kills_the_cli(fake_claude, tmp_path):
    from code0.config import get_settings

    stream = tmp_path / "slow.jsonl"
    stream.write_text("\n".join([INIT_LINE, '{"_sleep": 60}', RESULT_LINE]) + "\n")
    fake_claude.use(stream)
    pgids: list[int] = []

    def on_start(proc):
        pgids.append(proc.pid)
        raise RuntimeError("could not record the runner ref")

    finished, box = _in_thread(lambda: cli.run_stream(
        "p", argv=cli.build_argv("m.json", get_settings()), cwd=tmp_path, env=_env(), kind="build",
        on_start=on_start), timeout_s=20)
    try:
        assert finished and isinstance(box.get("error"), RuntimeError)
        assert _wait_gone(pgids[0], 5), "the CLI kept running after on_start failed"
    finally:
        _kill_leftovers(pgids)


def test_kill_process_group_reaps_what_an_exited_cli_left_behind():
    """Regression (QA B2): kill_process_group returned early once the leader had exited, so the
    helper it started (same process group) was never reaped."""
    proc = subprocess.Popen([sys.executable, "-c", LEAVES_A_SERVER], stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, text=True, start_new_session=True)
    try:
        proc.communicate(timeout=20)  # the leader exits; its helper stays in the group
        assert proc.returncode == 0 and _group_alive(proc.pid)

        cli.kill_process_group(proc, grace_s=2)

        assert not _group_alive(proc.pid)
    finally:
        _kill_leftovers([proc.pid])


def test_run_stream_terminates_processes_the_session_left_running(tmp_path):
    pgids: list[int] = []
    try:
        res = cli.run_stream("p", argv=[sys.executable, "-c", LEAVES_A_SERVER], cwd=tmp_path,
                             env=_env(), kind="build", on_start=lambda p: pgids.append(p.pid))
        assert res.exit_code == 0 and res.result_event["result"] == "done"
        assert not _group_alive(pgids[0]), "a process the session started outlived it"
    finally:
        _kill_leftovers(pgids)


def test_kill_process_group_never_signals_a_foreign_group():
    """A child that is not its own group leader is killed alone — its group (here a stand-in for
    the caller's own) is never signalled."""
    other = subprocess.Popen(["sleep", "30"], process_group=0)
    child = subprocess.Popen(["sleep", "30"], process_group=other.pid)  # joins other's group
    try:
        cli.kill_process_group(child, grace_s=2)
        assert child.poll() is not None
        assert other.poll() is None
    finally:
        for p in (child, other):
            if p.poll() is None:
                p.kill()
            p.wait()


@pytest.mark.real_claude
def test_real_cli_says_ok(real_claude_bin, tmp_path):
    from code0.config import get_settings

    res = cli.run_json("Reply with exactly: OK", argv=cli.intake_argv(get_settings()),
                       cwd=tmp_path, env=cli.child_env("smalltech"), kind="spike")
    assert res.ok and res.result_text.strip() == "OK"


def test_mcp_config_bridge_cannot_be_shadowed_by_workspace_package(tmp_path):
    """The CLI starts the bridge with cwd = the build workspace; a generated ``code0/`` there must not win."""
    fake = tmp_path / "code0" / "askbridge"
    fake.mkdir(parents=True)
    (tmp_path / "code0" / "__init__.py").write_text("")
    (fake / "__init__.py").write_text("")
    (fake / "__main__.py").write_text("print('SHADOWED')\n")
    server = cli.mcp_config("b_x", "tok", settings(port=8001))["mcpServers"]["code0"]
    argv = [server["command"], *server["args"]]
    env = {**os.environ, **server["env"]}
    env.pop("PYTHONPATH", None)

    # negative control: the old `-m` form really is shadowed from this cwd
    unsafe = subprocess.run([sys.executable, "-m", "code0.askbridge"], cwd=tmp_path, env=env,
                            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
    assert "SHADOWED" in unsafe.stdout

    # the configured command resolves the real package and starts the real bridge (exits on stdin EOF)
    flags = server["args"][:server["args"].index("-m")]
    probe = subprocess.run([server["command"], *flags, "-c", "import code0.askbridge.__main__ as m; print(m.__file__)"],
                           cwd=tmp_path, env=env, capture_output=True, text=True, timeout=30)
    assert probe.returncode == 0, probe.stderr
    assert Path(probe.stdout.strip()).resolve() == (Path(cli.__file__).resolve().parents[1] / "askbridge" / "__main__.py")
    real = subprocess.run(argv, cwd=tmp_path, env=env, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, timeout=30)
    assert "SHADOWED" not in real.stdout


def test_claude_call_log_uses_ask_id_for_kind_ask(caplog):
    import logging

    caplog.set_level(logging.INFO)
    cli._log_call("ask", build_id="ask_1", model=None, duration_ms=1, num_turns=1, is_error=False,
                  failure_kind=None, total_cost_usd=None)
    cli._log_call("build", build_id="b_1", model=None, duration_ms=1, num_turns=1, is_error=False,
                  failure_kind=None, total_cost_usd=None)
    ask, build = [r.__dict__ for r in caplog.records if r.getMessage() == "claude_call"]
    assert ask["ask_id"] == "ask_1" and "build_id" not in ask
    assert build["build_id"] == "b_1" and "ask_id" not in build
