"""``cli.ask_argv`` (R4-D, spec/agent.md §4.12): a read-only session — only Read, Grep and Glob, no MCP server,
no permission mode, no plugin, no resume. The pinned CLI's ``--tools`` takes a comma-separated list
(``claude --help``: ``"Bash,Edit,Read"``), so the argv carries ``Read,Grep,Glob`` as ONE value."""

from __future__ import annotations

from code0.claude import cli
from code0.config import Settings


def _settings(**kw) -> Settings:
    return Settings(_env_file=None, claude_bin="claude", **kw)


EXPECTED = ["claude", "-p", "--output-format", "json", "--model", "claude-sonnet-5-5", "--effort", "low",
            "--tools", "Read,Grep,Glob",
            "--disallowedTools", "Bash", "Write", "Edit", "MultiEdit", "NotebookEdit", "WebFetch", "WebSearch",
            "Task", "AskUserQuestion",
            "--max-turns", "40", "--setting-sources", "user", "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}']


def test_the_default_argv_is_exactly_the_spec():
    assert cli.ask_argv(_settings()) == EXPECTED


def test_repo_settings_never_load():
    argv = cli.ask_argv(_settings())
    assert argv[argv.index("--setting-sources") + 1] == "user"


def test_no_permission_mode_plugin_or_resume():
    argv = cli.ask_argv(_settings())
    for flag in ("--permission-mode", "--plugin-dir", "--resume", "--allowedTools", "--dangerously-skip-permissions"):
        assert flag not in argv
    assert "bypassPermissions" not in argv


def test_only_read_grep_glob_are_made_available():
    argv = cli.ask_argv(_settings())
    assert argv[argv.index("--tools") + 1] == "Read,Grep,Glob"
    denied = argv[argv.index("--disallowedTools") + 1:argv.index("--max-turns")]
    assert {"Bash", "Write", "Edit", "WebFetch", "WebSearch", "Task"} <= set(denied)
    assert not {"Read", "Grep", "Glob"} & set(denied)


def test_the_model_comes_from_the_setting():
    argv = cli.ask_argv(_settings(ask_model="opus"))
    assert argv[argv.index("--model") + 1] == "opus"


def test_an_empty_effort_means_no_effort_flag():
    argv = cli.ask_argv(_settings(ask_effort=""))
    assert "--effort" not in argv
    assert argv == [a for i, a in enumerate(EXPECTED) if i not in (6, 7)]


def test_the_settings_default_to_sonnet_5_5_low(monkeypatch):
    monkeypatch.delenv("CODE0_ASK_MODEL", raising=False)
    monkeypatch.delenv("CODE0_ASK_EFFORT", raising=False)
    s = _settings()
    assert (s.ask_model, s.ask_effort) == ("claude-sonnet-5-5", "low")


def test_the_environment_sets_them(monkeypatch):
    monkeypatch.setenv("CODE0_ASK_MODEL", "opus")
    monkeypatch.setenv("CODE0_ASK_EFFORT", "")
    s = _settings()
    assert (s.ask_model, s.ask_effort) == ("opus", "")


def test_ask_is_a_call_kind():
    assert "ask" in cli.CALL_KINDS


def test_the_ask_login_is_decided_like_mcp(make_tenant_settings=None):
    from code0.claude import policy

    for tenant in ("smalltech", "acme"):
        p = policy.OwnerFallbackPolicy(Settings(_env_file=None, claude_code_oauth_token="x" * 20))
        assert p.decide(tenant, "ask") == p.decide(tenant, "mcp")
