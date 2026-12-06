"""Scaffold-gate CLI spike (spec/roadmap.md → Scaffold, gate step 5).

Runs the REAL ``claude`` CLI (owner's Pro login, never an API key) and prints exactly four lines:

    SPIKE auth PASS|FAIL
    SPIKE intake-json PASS|FAIL
    SPIKE ask-user PASS|FAIL
    SPIKE harness PASS|FAIL

Observed facts (init-event keys, timings, flags) go to stderr as JSON and to
``data/tmp/spike_facts.json``. Real streams are saved — redacted of session ids and local paths — to
``tests/fixtures/streams/spike_ask_user.jsonl`` and ``tests/fixtures/intake/spike_round.json``.
Exit 0 only if all four pass.

Usage: ``uv run python scripts/spike_cli.py``  (the ask-user step blocks >= 75 s by design)
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

from code0.claude import cli
from code0.config import get_settings
from code0.intake.schema import (
    MUST_BRIEF_DECIDE,
    TRANSCRIPT_NONE,
    IntakeParseError,
    QuestionsReply,
    parse_intake_reply,
)
from code0.prompts import render

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures"
TENANT = "smalltech"
IDEA = "a shared grocery list for a flat"
ASK_PROMPT = ("Call the mcp__code0__ask_user tool with one question 'Pick a colour' (options red, "
              "blue; default red). Then reply with exactly the label(s) you received, nothing else.")
SPIKE_DELAY_S = 75
ASK_TOOL = "mcp__code0__ask_user"
REDACT_KEYS = {"cwd", "original_cwd", "memory_paths", "messaging_socket_path",
               "additional_directories"}

facts: dict[str, Any] = {}


def info(**kw: Any) -> None:
    facts.update(kw)
    print(json.dumps({"spike_info": kw}, default=str), file=sys.stderr, flush=True)


def line(step: str, ok: bool, why: str = "") -> bool:
    print(f"SPIKE {step} {'PASS' if ok else 'FAIL'}", flush=True)
    if not ok and why:
        print(f"  {step}: {why}", file=sys.stderr, flush=True)
    return ok


# ---- redaction ---------------------------------------------------------------------------------


def redact(obj: Any, session_ids: set[str]) -> Any:
    home = str(Path.home())
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k == "session_id" and isinstance(v, str):
                out[k] = "REDACTED"
            elif k in REDACT_KEYS:
                out[k] = "<redacted>"
            else:
                out[k] = redact(v, session_ids)
        return out
    if isinstance(obj, list):
        return [redact(v, session_ids) for v in obj]
    if isinstance(obj, str):
        for sid in session_ids:
            obj = obj.replace(sid, "REDACTED")
        return obj.replace(home, "~")
    return obj


# ---- steps -------------------------------------------------------------------------------------


def step_auth(settings, env) -> bool:
    argv = cli.claude_cmd(settings) + ["-p", "Reply with exactly: OK", "--output-format", "json"]
    res = cli.run_json("", argv=argv, cwd=ROOT / "data" / "tmp" / "spike-auth", env=env,
                       kind="spike", timeout_s=180)
    version = subprocess.run(cli.claude_cmd(settings) + ["--version"], capture_output=True,
                             text=True, env=env).stdout.strip()
    info(cli_version=version, auth_error=res.error, auth_result=res.result_text.strip()[:40])
    ok = res.envelope is not None and res.envelope.get("is_error") is False \
        and res.result_text.strip() == "OK"
    return line("auth", ok, f"error={res.error} result={res.result_text[:80]!r} "
                            f"stderr={res.stderr_tail[-300:]!r}")


def step_intake(settings, env) -> bool:
    prompt = render("intake", idea=IDEA, transcript=TRANSCRIPT_NONE, round=1,
                    min_rounds=settings.intake_min_rounds, max_rounds=settings.intake_max_rounds,
                    must_brief=MUST_BRIEF_DECIDE)
    cwd = ROOT / "data" / "tmp" / "intake-spike"
    res = cli.run_json(prompt, argv=cli.intake_argv(settings), cwd=cwd, env=env, kind="spike")
    tools_flag_ok = res.envelope is not None
    info(tools_empty_flag_accepted=tools_flag_ok, intake_error=res.error,
         intake_duration_ms=res.duration_ms)
    if not tools_flag_ok:
        res = cli.run_json(prompt, argv=cli.intake_argv(settings, tools_flag=False), cwd=cwd,
                           env=env, kind="spike")
    if res.envelope is None or res.is_error:
        return line("intake-json", False, f"error={res.error} stderr={res.stderr_tail[-300:]!r}")
    sid = {res.session_id} if res.session_id else set()
    out = FIXTURES / "intake" / "spike_round.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(redact(res.envelope, sid), indent=2) + "\n")
    try:
        reply = parse_intake_reply(res.result_text, expected_round=1)
    except IntakeParseError as e:
        return line("intake-json", False, e.message)
    ok = isinstance(reply, QuestionsReply) and len(reply.questions) >= 2 \
        and all(len(q.options) >= 2 for q in reply.questions)
    if isinstance(reply, QuestionsReply):
        info(intake_questions=[q.text for q in reply.questions], intake_model=cli._model_of(res.envelope))
    return line("intake-json", ok, f"reply kind={reply.kind}")


def step_ask_user_and_harness(settings, env) -> tuple[bool, bool]:
    ws = ROOT / "data" / "tmp" / f"spike-ws-{int(time.time())}"
    ws.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=ws, check=True)
    (ws / ".code0").mkdir()
    mcp_path = ws / ".code0" / "mcp.json"
    doc = cli.mcp_config("b_spike00000", "spike-token", settings, python=sys.executable,
                         extra_env={"CODE0_ASKBRIDGE_SPIKE_ANSWER": "blue",
                                    "CODE0_ASKBRIDGE_SPIKE_DELAY_S": str(SPIKE_DELAY_S)})
    mcp_path.write_text(json.dumps(doc))
    argv = cli.build_argv(mcp_path, settings)

    lines: list[str] = []
    tool_ids: dict[str, float] = {}
    tool_result: dict[str, Any] = {}
    parent_keys = {"present": False, "non_null": False}
    event_types: set[str] = set()

    def on_line(raw: str, ev: dict | None) -> None:
        lines.append(raw)
        if not ev:
            return
        event_types.add(f"{ev.get('type')}/{ev.get('subtype') or ''}".rstrip("/"))
        if "parent_tool_use_id" in ev and ev.get("type") in ("assistant", "user"):
            parent_keys["present"] = True
            if ev["parent_tool_use_id"]:  # non-null only inside a sub-agent
                parent_keys["non_null"] = True
        content = (ev.get("message") or {}).get("content") or []
        if ev.get("type") == "assistant":
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_use" \
                        and block.get("name") == ASK_TOOL:
                    tool_ids[block["id"]] = time.monotonic()
        elif ev.get("type") == "user":
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_result" \
                        and block.get("tool_use_id") in tool_ids:
                    c = block.get("content")
                    text = c if isinstance(c, str) else "".join(
                        x.get("text", "") for x in c or [] if isinstance(x, dict))
                    tool_result.update(text=text, is_error=bool(block.get("is_error")),
                                       elapsed=time.monotonic() - tool_ids[block["tool_use_id"]])

    started = time.monotonic()
    res = cli.run_stream(ASK_PROMPT, argv=argv, cwd=ws, env=env, kind="spike", on_line=on_line,
                         should_cancel=lambda: time.monotonic() - started > 900)
    init = res.init_event or {}
    sid = {res.session_id} if res.session_id else set()
    out = FIXTURES / "streams" / "spike_ask_user.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "w", encoding="utf-8") as f:
        for raw in lines:
            try:
                f.write(json.dumps(redact(json.loads(raw), sid)) + "\n")
            except ValueError:
                f.write(redact(raw, sid) + "\n")

    harness_cmds = [c for c in init.get("slash_commands") or [] if c.startswith("zero-shot-harness:")]
    plugins = [p.get("name") if isinstance(p, dict) else p for p in init.get("plugins") or []]
    mcp_servers = init.get("mcp_servers")
    info(init_keys=sorted(init), init_model=init.get("model"), mcp_servers=mcp_servers,
         ask_tool_listed=ASK_TOOL in (init.get("tools") or []),
         harness_slash_commands=harness_cmds, plugins=plugins,
         harness_agents=[a for a in init.get("agents") or [] if "zero-shot" in str(a)],
         plugin_dir_flag="--plugin-dir" in argv,
         mcp_tool_timeout_ms=env.get("MCP_TOOL_TIMEOUT"),
         ask_tool_elapsed_s=round(tool_result.get("elapsed", 0.0), 1),
         ask_tool_result=tool_result.get("text", "")[:300], ask_tool_is_error=tool_result.get("is_error"),
         parent_tool_use_id_key_present=parent_keys["present"],
         parent_tool_use_id_non_null_seen=parent_keys["non_null"],
         final_result=(res.result_event or {}).get("result"), exit_code=res.exit_code,
         stream_lines=res.lines, event_types=sorted(event_types), total_s=round(res.duration_ms / 1000, 1))

    final = str((res.result_event or {}).get("result") or "")
    ask_ok = bool(tool_ids) and bool(tool_result) and "blue" in tool_result.get("text", "") \
        and not tool_result.get("is_error") and "blue" in final.lower() and "red" not in final.lower() \
        and tool_result.get("elapsed", 0) >= SPIKE_DELAY_S
    a = line("ask-user", ask_ok,
             f"tool_use_seen={bool(tool_ids)} result={tool_result} final={final[:120]!r} "
             f"stderr={res.stderr_tail[-400:]!r}")
    h_ok = harness_ok(harness_cmds, plugins)
    h = line("harness", h_ok,
             "zero-shot-harness not in the init event — fallback: set CODE0_HARNESS_MODE=skillfile "
             "and CODE0_HARNESS_DIR=<plugin dir> (spec/agent.md §4.3)")
    shutil.rmtree(ws, ignore_errors=True)
    return a, h


def harness_ok(harness_cmds: list[str], plugins: list[str]) -> bool:
    """spec/roadmap.md scaffold gate 5: the build slash command, or the plugin itself, is loaded."""
    return cli.HARNESS_SLASH.lstrip("/") in harness_cmds or cli.HARNESS_PLUGIN in plugins


def main() -> int:
    settings = get_settings()
    if "ANTHROPIC_API_KEY" in os.environ:
        print("note: ANTHROPIC_API_KEY is set in this shell; it is stripped from the CLI env",
              file=sys.stderr)
    env = cli.child_env(TENANT, settings)
    ok = [step_auth(settings, env), step_intake(settings, env)]
    ok += list(step_ask_user_and_harness(settings, env))
    facts_path = ROOT / "data" / "tmp" / "spike_facts.json"
    facts_path.parent.mkdir(parents=True, exist_ok=True)
    facts_path.write_text(json.dumps(facts, indent=2, default=str))
    return 0 if all(ok) else 1


if __name__ == "__main__":
    sys.exit(main())
