"""Real spike stream shapes replay through code0's parsers; the fake CLI drives the real bridge."""

import json
import sys
from pathlib import Path

from code0.claude import cli, limits

FIX = Path(__file__).resolve().parents[2] / "fixtures"


def _events():
    return [json.loads(line) for line in (FIX / "streams" / "spike_ask_user.jsonl").read_text().splitlines()]


def test_spike_stream_has_redacted_init_tool_use_and_result():
    evs = _events()
    init = evs[0]
    assert (init["type"], init["subtype"]) == ("system", "init")
    assert init["session_id"] == "REDACTED" and init["cwd"] == "<redacted>"
    assert {"slash_commands", "plugins", "mcp_servers", "model", "tools"} <= set(init)
    uses = [b for e in evs if e["type"] == "assistant" for b in e["message"]["content"]
            if b.get("type") == "tool_use" and b["name"] == "mcp__code0__ask_user"]
    assert len(uses) == 1
    results = [b for e in evs if e["type"] == "user" for b in e["message"]["content"]
               if b.get("tool_use_id") == uses[0]["id"]]
    assert results and "blue" in json.dumps(results[0]["content"])
    assert evs[-1]["type"] == "result" and evs[-1]["result"].strip() == "blue"
    assert not any("/Users/" in json.dumps(e) for e in evs)


def test_spike_rate_limit_events_are_not_limits():
    rl = [e for e in _events() if e["type"] == "rate_limit_event"]
    assert rl and all(limits.detect(e) is None for e in rl)


def test_fake_cli_ask_user_round_trips_through_real_bridge(fake_claude, tmp_path):
    from code0.config import get_settings

    stream = tmp_path / "ask.jsonl"
    ask = {"context": "c", "questions": [{"question": "Pick a colour", "options": [
        {"label": "red", "description": ""}, {"label": "blue", "description": ""}],
        "multi_select": False, "default": ["red"]}]}
    stream.write_text("\n".join([
        '{"type":"system","subtype":"init","session_id":"{{session_id}}"}',
        json.dumps({"_ask_user": ask}),
        '{"type":"result","subtype":"success","is_error":false,"result":"blue"}']) + "\n")
    fake_claude.use(stream)
    mcp_path = tmp_path / "mcp.json"
    mcp_path.write_text(json.dumps(cli.mcp_config(
        "b_t", "tok", get_settings(), python=sys.executable,
        extra_env={"CODE0_ASKBRIDGE_SPIKE_ANSWER": "blue"})))
    seen = []
    res = cli.run_stream("p", argv=cli.build_argv(mcp_path, get_settings()), cwd=tmp_path,
                         env=cli.child_env("smalltech"), kind="build",
                         on_line=lambda raw, ev: seen.append(ev))
    assert res.exit_code == 0
    use = seen[1]["message"]["content"][0]
    result = seen[2]["message"]["content"][0]
    assert use["name"] == "mcp__code0__ask_user" and result["tool_use_id"] == use["id"]
    assert result["is_error"] is False
    assert json.loads(result["content"][0]["text"])["answers"][0]["selected"] == ["blue"]
