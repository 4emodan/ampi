"""Stage 2c group B vectors: what the Rust runner (`claude_runner.py`) and the bot's claude setup must reproduce.

Docs: docs/rust/stage2-bridge.md section 9 (B1 to B3, `clean_env`) and S10 (the social `--mcp-config`).

The oracle is today's code, called through its real functions. Files written (all `claude_*.json`):

    claude_argv            B1  claude_runner.build_args over 30+ scenarios (the full argv, as the list of strings)
    claude_scope_tools     B1  claude_runner.scope_tools (edit rules become `Edit(./**)`, dedupe, order)
    claude_mcp_setup       B1  PermissionBroker.mcp_setup: the exact `--mcp-config` text and `MCP_TOOL_TIMEOUT`
    claude_run_turn        B1  ClaudeRunner.run_turn through a fake subprocess: the spawn (argv, cwd, env, pipes, the prompt on
                               stdin), `on_spawn` / `on_exit`, the retry on "no conversation found" / "already in use", the
                               timeout, `_stop` (terminate, then kill) and the result
    claude_parse_output    B1  claude_runner.parse_output (returncode, stdout, stderr -> RunResult)
    claude_clean_env           claude_runner.clean_env
    claude_social          B2  bot.social_setup (+ the whole argv a social run gets, as bot.py composes it)
    claude_browse_rule     B3  bot.is_browse_rule
    claude_without_browse  B3  bot.without_browse
    claude_watcher_tools   B3  bot.watcher_tools
    claude_thread_id       B3  bot.watcher_thread_id (crc32)
    claude_constants       B3  the constants (COMMAND_RUNNERS, DENIED_TOOLS, SOCIAL_DENIED ...)

Case format: {"input": ..., "output": ...} (see decode_vectors.py; a crash of today's code is {"error", "error_type"}).

What is replaced (nothing else is): `asyncio.create_subprocess_exec` (a fake process; claude is never started), `os.environ` and
`sys.executable` for the two cases that read them (social_setup, ClaudeRunner's default environment). The interpreter that runs a
Python MCP server is normalised to the text "<python>" wherever it appears; nothing else in an output varies.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import os
import sys
import zlib
from dataclasses import asdict
from pathlib import Path
from typing import Any, Callable
from unittest import mock

import decode_vectors as dv
from assistant_bridge import bot as bot_mod
from assistant_bridge import claude_runner as cr
from assistant_bridge.config import Profile, Watcher
from assistant_bridge.permissions import INSTALL_TIMEOUT, PermissionBroker
from vectorlib import HERE, PYTHON, jsonable

GENERATOR = "tests/vectors/gen_claude_argv.py"
PY = "<python>"
FAMILIES: list[dv.Family] = []


def family(name: str, function: str, source: str, note: str = "", header: Callable[[], dict] | None = None):
    """Like decode_vectors.family; `header` is computed (the constants a port must carry)."""
    def deco(inputs: Callable[[], list]):
        FAMILIES.append(dv.Family(name, function, source, inputs, None, note, header() if header else None))  # type: ignore[arg-type]
        return inputs
    return deco


def family_doc(fam: dv.Family) -> dict:
    head: dict[str, Any] = {"python": PYTHON, "generator": GENERATOR, "function": fam.function, "source": fam.source}
    if fam.note:
        head["note"] = fam.note
    head.update(fam.header)
    head["cases"] = [dv.compute(fam.run, inp) for inp in fam.inputs]
    return head


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


# ------------------------------------------------------------------------------------------------------ build_args (B1)

RUNNER_SRC = "src/assistant_bridge/claude_runner.py"
BOT_SRC = "src/assistant_bridge/bot.py"
SYSTEM = "You are Ampi.\n\nSecond paragraph with ünïcode and an emoji \U0001F600."


def mcp_text(python: str = PY, socket: str = "/run/ampi/permission-main.sock", token: str = "0123456789abcdef0123456789abcdef",
             timeout: float = 600) -> tuple[list[str], dict[str, str]]:
    broker = object.__new__(PermissionBroker)
    broker.path, broker.timeout = socket, timeout
    return broker.mcp_setup(token, python)


def ba(note: str, **over: Any) -> dict:
    """A build_args input: the six parameters without a default always, the others only when the scenario sets them."""
    base: dict[str, Any] = {"command": ["claude"], "session_id": "11111111-2222-3333-4444-555555555555", "resume": False,
                            "model": None, "allowed_tools": [], "append_system_prompt": None}
    return {"note": note, **base, **over}


def build_inputs() -> list[dict]:
    mcp_args, _ = mcp_text()
    social_args = ["--mcp-config", '{"mcpServers": {"social": {"command": "<python>", "args": ["-I", "-m", "assistant_bridge.social_mcp"], '
                   '"env": {"AMPI_ORIGIN": "forwarded:social", "AMPI_SOCIAL_TOOLS": "instagram"}}}}']
    return [
        ba("minimal: a new session, nothing else"),
        ba("resume instead of session-id", resume=True),
        ba("model", model="sonnet"),
        ba("an empty model is not passed", model=""),
        ba("allowed tools, plain and with arguments", allowed_tools=["Read", "Bash(ls:*)", "WebFetch"]),
        ba("a bare Edit and Write become the workspace rule, once", allowed_tools=["Edit", "Write", "Read", "Edit"]),
        ba("all four edit tools collapse into one rule at the first one's place",
           allowed_tools=["Read", "MultiEdit", "NotebookEdit", "Write", "Edit", "Grep"]),
        ba("Edit(./src/**) and Write(./notes.md) are kept as they are", allowed_tools=["Edit(./src/**)", "Write(./notes.md)"]),
        ba("MultiEdit(./x) and NotebookEdit(./y) are not kept: only Edit(./ and Write(./ prefixes are",
           allowed_tools=["MultiEdit(./x)", "NotebookEdit(./y)"]),
        ba("a path rule outside the workspace and a `..` rule become the workspace rule",
           allowed_tools=["Edit(//**)", "Edit(./a/../../b)", "Write(/etc/x)", "Write(./ok/../../up)"]),
        ba("Edit(./..) contains `..`", allowed_tools=["Edit(./..)", "Edit(./...)"]),
        ba("duplicates are dropped, first occurrence wins", allowed_tools=["Read", "Bash(ls:*)", "Read", "Bash(ls:*)", "Glob"]),
        ba("a rule that only looks like an edit tool is left alone", allowed_tools=["EditX", "Editor(./x)", "mcp__x__Edit"]),
        ba("no allowed tools: no --allowedTools flag", allowed_tools=[]),
        ba("tools is an empty string: --tools '' (no built-in tools)", tools=""),
        ba("tools list", tools="Read,Grep"),
        ba("setting_sources empty string", setting_sources=""),
        ba("setting_sources project", setting_sources="project"),
        ba("system_prompt (watcher pipeline components)", system_prompt="You extract fields.\nAnswer with JSON."),
        ba("an empty system_prompt is still passed", system_prompt=""),
        ba("json_schema", json_schema='{"type": "object", "properties": {"a": {"type": "string"}}, "required": ["a"]}'),
        ba("settings file", settings_file="/etc/claude-assistant/claude-settings.json"),
        ba("an empty settings file is not passed", settings_file=""),
        ba("watchers_edit drops the watchers deny rule", watchers_edit=True),
        ba("extra_denied is appended after the fixed list", extra_denied=["Read(./inbox/mail/**)"]),
        ba("extra_denied with watchers_edit", watchers_edit=True, extra_denied=["Read(./inbox/mail/**)", "Bash"]),
        ba("append_system_prompt with unicode and newlines", append_system_prompt=SYSTEM),
        ba("an empty append_system_prompt is not passed", append_system_prompt=""),
        ba("extra_args go last, in order", extra_args=["--verbose", "--no-session-persistence"]),
        ba("the permission tool: extra_args of mcp_setup", extra_args=mcp_args, allowed_tools=["Read", "mcp__ampi__install_system_packages"]),
        ba("the social server's --mcp-config", extra_args=social_args, tools="", setting_sources="",
           allowed_tools=["mcp__social__instagram"]),
        ba("command with several words", command=["/usr/bin/node", "/opt/claude/cli.js", "--flag"]),
        ba("a private chat run, as bot.py gives it (profile tools, mcp config, resume, model)", resume=True, model="opus",
           allowed_tools=["Read", "Edit", "Bash(ls:*)", "mcp__ampi__install_system_packages"], append_system_prompt=SYSTEM,
           extra_args=["--verbose", *mcp_args], settings_file="/etc/claude-assistant/claude-settings.json",
           extra_denied=["Read(./inbox/mail/**)"]),
        ba("a watcher structured step, as pipeline.py gives it", model="haiku", tools="", system_prompt="Fields: a (string)",
           json_schema='{"type": "object"}', setting_sources="", extra_args=["--no-session-persistence"],
           settings_file="/etc/claude-assistant/claude-settings.json", append_system_prompt=None),
        ba("a watcher agent step, as pipeline.py gives it", model="sonnet", allowed_tools=["Read", "Bash(watch:*)"],
           append_system_prompt="Agent step.", extra_denied=["Read(./inbox/mail/**)"],
           settings_file="/etc/claude-assistant/claude-settings.json"),
        ba("the watcher builder, as engine.py gives it", model="opus", allowed_tools=["Read", "Edit(./watchers/**)", "Bash(watchers:*)"],
           append_system_prompt="Builder guide", watchers_edit=True),
        ba("everything at once", command=["claude"], resume=True, model="sonnet", allowed_tools=["Edit", "Read"], tools="Read",
           setting_sources="user", system_prompt="S", json_schema="{}", settings_file="/s.json", watchers_edit=True,
           extra_denied=["X"], append_system_prompt="A", extra_args=["--e"]),
        ba("a session id that is not a UUID is passed as it is", session_id="not-a-uuid"),
    ]


@family("claude_argv", "claude_runner.build_args(command, session_id=, resume=, model=, allowed_tools=, append_system_prompt=, "
        "extra_args=(), settings_file=None, tools=None, system_prompt=None, json_schema=None, watchers_edit=False, "
        "extra_denied=(), setting_sources=None) -> list[str]", f"{RUNNER_SRC}:build_args, scope_tools",
        note="input is build_args' keyword arguments (note is a label only); the six without a default are always present, the "
             "others default as in the signature when absent. output.argv is the whole argv, one string per item, in order. "
             "Keys that are None/absent: --tools/--setting-sources/--system-prompt/--json-schema are passed iff not None "
             "(an empty string is passed); --settings, --model and --append-system-prompt iff truthy; --allowedTools iff the "
             "list is non-empty.",
        header=lambda: {"denied_tools": list(cr.DENIED_TOOLS), "watchers_deny": cr.WATCHERS_DENY, "workspace_edit": cr.WORKSPACE_EDIT})
def _argv_inputs() -> list:
    return build_inputs()


def run_build_args(inp: dict) -> dict:
    kw = {k: v for k, v in inp.items() if k != "note"}
    command = kw.pop("command")
    return {"argv": cr.build_args(command, **kw)}


FAMILIES[-1].run = run_build_args  # (the decorator registered the inputs; the runner is set here, after its definition)


# --------------------------------------------------------------------------------------------------------- scope_tools

SCOPE_INPUTS: list[list[str]] = [
    [], ["Read"], ["Edit"], ["Write"], ["MultiEdit"], ["NotebookEdit"], ["Edit", "Write", "MultiEdit", "NotebookEdit"],
    ["Edit(./**)"], ["Edit(./a/**)", "Edit(./a/**)"], ["Write(./a.txt)"], ["MultiEdit(./a)"], ["NotebookEdit(./a.ipynb)"],
    ["Edit(//**)"], ["Edit(/etc/passwd)"], ["Edit(~/x)"], ["Edit(./../x)"], ["Edit(./a..b)"], ["Write(./a/../b)"],
    ["Edit(.)"], ["Edit(.//x)"], ["Edit("], ["Edit()"], ["Write(./)"],
    ["Edit(./x)", "Edit"], ["Edit", "Edit(./x)"], ["Read", "Edit", "Read"], ["Bash(ls:*)", "Bash(ls:*)", "Bash(cat:*)"],
    ["edit"], ["EDIT"], ["Editor"], ["Edit ./x"], [" Edit"], ["Edit(./x) "], ["Edit(./\u00e9/**)"], ["Edit(./\U0001F600/**)"],
    ["mcp__ampi__approve", "WebFetch", "WebSearch", "Grep", "Glob", "Task", "Edit"],
]


@family("claude_scope_tools", "claude_runner.scope_tools(allowed) -> list[str]", f"{RUNNER_SRC}:scope_tools",
        note="an edit rule (base name Edit, Write, MultiEdit or NotebookEdit) that does not start with `Edit(./` or `Write(./`, or that "
             "contains `..` anywhere, becomes `Edit(./**)`; the base name is the text before the first `(`; duplicates are dropped "
             "after the rewrite, first occurrence wins",
        header=lambda: {"workspace_edit": cr.WORKSPACE_EDIT})
def _scope_inputs() -> list:
    return [{"allowed": a} for a in SCOPE_INPUTS]


def run_scope(inp: dict) -> dict:
    return {"scoped": cr.scope_tools(inp["allowed"])}


FAMILIES[-1].run = run_scope


# --------------------------------------------------------------------------------------------------------- mcp_setup

@family("claude_mcp_setup", "PermissionBroker.mcp_setup(token, python) -> (args, env)",
        "src/assistant_bridge/permissions.py:PermissionBroker.mcp_setup",
        note="`args` are the two flags; the `--mcp-config` value is compared as TEXT (key order, `, ` and `: ` separators, escaping: "
             "json.dumps defaults). env.MCP_TOOL_TIMEOUT = str(int((timeout + INSTALL_TIMEOUT + 120) * 1000)), INSTALL_TIMEOUT 1200",
        header=lambda: {"install_timeout": INSTALL_TIMEOUT})
def _mcp_inputs() -> list:
    base = {"python": "/usr/bin/python3", "socket": "/run/ampi/permission-main.sock", "token": "0123456789abcdef0123456789abcdef",
            "timeout": 600}
    return [
        {"note": "the default timeout", **base},
        {"note": "a venv interpreter", **base, "python": "/home/assistant/app/.venv/bin/python"},
        {"note": "a short timeout", **base, "timeout": 1},
        {"note": "a fractional timeout is truncated after the sum: int((0.5 + 1320) * 1000)", **base, "timeout": 0.5},
        {"note": "a timeout whose sum has a fraction of a millisecond", **base, "timeout": 0.0004},
        {"note": "zero", **base, "timeout": 0},
        {"note": "a day", **base, "timeout": 86400},
        {"note": "a path with a space and unicode", **base, "socket": "/run/ampi dir/permission-é.sock"},
        {"note": "an interpreter path with a quote and a backslash (JSON escaping)", **base, "python": 'C:\\py "x"\\python.exe'},
        {"note": "a non-ASCII token is escaped as \\uXXXX", **base, "token": "t\u00e9\U0001F600"},
        {"note": "an empty token", **base, "token": ""},
        {"note": "an empty socket path", **base, "socket": ""},
    ]


def run_mcp_setup(inp: dict) -> dict:
    args, env = mcp_text(inp["python"], inp["socket"], inp["token"], inp["timeout"])
    return {"args": args, "env": env}


FAMILIES[-1].run = run_mcp_setup


# ------------------------------------------------------------------------------------------------------- parse_output

def _res(**o: Any) -> str:
    import json
    return json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "hello", "total_cost_usd": 0.0123,
                       "duration_ms": 4567, **o})


def parse_inputs() -> list[dict]:
    import json
    ok = _res()
    return [
        {"note": "a normal result", "returncode": 0, "stdout": ok + "\n", "stderr": ""},
        {"note": "cost and duration copied", "returncode": 0, "stdout": _res(total_cost_usd=1, duration_ms=7), "stderr": ""},
        {"note": "no cost, no duration", "returncode": 0, "stdout": json.dumps({"result": "x"}), "stderr": ""},
        {"note": "empty result, no structured output", "returncode": 0, "stdout": _res(result=""), "stderr": ""},
        {"note": "result null", "returncode": 0, "stdout": _res(result=None), "stderr": ""},
        {"note": "structured_output dict when the result is empty (ensure_ascii False)", "returncode": 0,
         "stdout": _res(result="", structured_output={"a": "caf\u00e9", "b": [1, 2]}), "stderr": ""},
        {"note": "structured_output list", "returncode": 0, "stdout": _res(result="", structured_output=[1, "\u00e9"]), "stderr": ""},
        {"note": "structured_output is ignored when result has text", "returncode": 0,
         "stdout": _res(result="t", structured_output={"a": 1}), "stderr": ""},
        {"note": "structured_output that is a string is ignored", "returncode": 0, "stdout": _res(result="", structured_output="s"),
         "stderr": ""},
        {"note": "is_error true", "returncode": 0, "stdout": _res(is_error=True, result="boom"), "stderr": ""},
        {"note": "is_error with an empty result falls back to the subtype", "returncode": 0,
         "stdout": _res(is_error=True, result="", subtype="error_max_turns"), "stderr": "ignored"},
        {"note": "an error subtype without is_error", "returncode": 0, "stdout": _res(subtype="error_during_execution", result=""),
         "stderr": "stderr text"},
        {"note": "error subtype with text", "returncode": 0, "stdout": _res(subtype="error_max_turns", result="partial"), "stderr": ""},
        {"note": "a missing subtype counts as success", "returncode": 0,
         "stdout": json.dumps({"result": "r", "is_error": False}), "stderr": ""},
        {"note": "subtype null is not success", "returncode": 0, "stdout": json.dumps({"result": "", "subtype": None}), "stderr": "se"},
        {"note": "a non-zero exit code with a good payload", "returncode": 1, "stdout": ok, "stderr": "warn"},
        {"note": "quirk: a non-zero exit code, an empty result and subtype success: the detail is the subtype 'success', not stderr",
         "returncode": 2, "stdout": _res(result=""), "stderr": "  the stderr  \n"},
        {"note": "a non-zero exit code with an empty result and no subtype: stderr (stripped) is the detail", "returncode": 2,
         "stdout": json.dumps({"result": ""}), "stderr": "  the stderr  \n"},
        {"note": "a non-zero exit code, empty result, no subtype, no stderr: exit code text", "returncode": 3,
         "stdout": json.dumps({"result": ""}), "stderr": ""},
        {"note": "stderr detail is cut to its last 1500 characters (after the strip)", "returncode": 1,
         "stdout": json.dumps({"result": ""}), "stderr": "x" * 1600 + "END\n"},
        {"note": "is_error with an empty result and no subtype: stderr is the detail", "returncode": 0,
         "stdout": json.dumps({"is_error": True}), "stderr": "why"},
        {"note": "no JSON line: stderr is the detail", "returncode": 1, "stdout": "garbage\n", "stderr": "bad thing\n"},
        {"note": "no JSON line, no stderr: stdout", "returncode": 1, "stdout": "  only stdout  ", "stderr": ""},
        {"note": "nothing at all: exit code", "returncode": 137, "stdout": "", "stderr": ""},
        {"note": "no JSON line, a long stdout is cut to its tail", "returncode": 0, "stdout": "y" * 1600 + "TAIL", "stderr": ""},
        {"note": "the last JSON object line wins", "returncode": 0,
         "stdout": _res(result="first") + "\n" + _res(result="second") + "\ntrailing text\n", "stderr": ""},
        {"note": "an invalid JSON line is skipped for an earlier valid one", "returncode": 0,
         "stdout": ok + "\n{not json\n", "stderr": ""},
        {"note": "a JSON line that is not an object is skipped (it does not start with {)", "returncode": 0,
         "stdout": ok + "\n[1, 2]\n", "stderr": ""},
        {"note": "indented JSON line is stripped first", "returncode": 0, "stdout": "  " + ok + "  \n", "stderr": ""},
        {"note": "a pretty-printed object is not one line: nothing parses", "returncode": 0, "stdout": "{\n \"result\": \"x\"\n}\n",
         "stderr": "se"},
        {"note": "CRLF line ends", "returncode": 0, "stdout": ok + "\r\n", "stderr": ""},
        {"note": "unicode in the result", "returncode": 0, "stdout": _res(result="gr\u00fc\u00dfe \U0001F600"), "stderr": ""},
        {"note": "a result that is not text is kept as it is", "returncode": 0, "stdout": _res(result=5), "stderr": ""},
        {"note": "is_error is any truthy value", "returncode": 0, "stdout": _res(is_error="yes", result="t"), "stderr": ""},
        {"note": "cost as a string", "returncode": 0, "stdout": _res(total_cost_usd="0.5"), "stderr": ""},
        {"note": "stderr is stripped before the tail (a run that failed with no payload text)", "returncode": 1, "stdout": "{}",
         "stderr": " e "},
        {"note": "empty object, exit 0", "returncode": 0, "stdout": "{}", "stderr": ""},
        {"note": "an error subtype and a non-zero exit code", "returncode": 1, "stdout": _res(subtype="error_x", result=""), "stderr": ""},
    ]


@family("claude_parse_output", "claude_runner.parse_output(returncode, stdout, stderr) -> RunResult", f"{RUNNER_SRC}:parse_output",
        note="output is the RunResult as a dict (ok, text, error, cost_usd, duration_ms, timed_out, cancelled). A value of another "
             "JSON type in `result` is carried as it is (text: 5): not a shape claude sends")
def _parse_inputs() -> list:
    return parse_inputs()


def run_parse(inp: dict) -> dict:
    return asdict(cr.parse_output(inp["returncode"], inp["stdout"], inp["stderr"]))


FAMILIES[-1].run = run_parse


# --------------------------------------------------------------------------------------------------------- clean_env

@family("claude_clean_env", "claude_runner.clean_env(environ, secret_names) -> dict", f"{RUNNER_SRC}:clean_env",
        note="drops ANTHROPIC_API_KEY, ANTHROPIC_AUTH_TOKEN and the given names (exact, case-sensitive); everything else, including "
             "AMPI_ORIGIN and empty values, passes through. Key order is not significant",
        header=lambda: {"billing_env_vars": list(cr.BILLING_ENV_VARS)})
def _clean_inputs() -> list:
    return [
        {"environ": {}, "secret_names": []},
        {"environ": {"PATH": "/usr/bin", "HOME": "/h"}, "secret_names": []},
        {"environ": {"ANTHROPIC_API_KEY": "k", "PATH": "/p"}, "secret_names": []},
        {"environ": {"ANTHROPIC_AUTH_TOKEN": "t", "PATH": "/p"}, "secret_names": []},
        {"environ": {"ANTHROPIC_API_KEY": "k", "ANTHROPIC_AUTH_TOKEN": "t", "ANTHROPIC_BASE_URL": "http://x", "PATH": "/p"},
         "secret_names": []},
        {"environ": {"MAIN_BOT_TOKEN": "123:abc", "OTHER_BOT_TOKEN": "456:def", "PATH": "/p"}, "secret_names": ["MAIN_BOT_TOKEN"]},
        {"environ": {"MAIN_BOT_TOKEN": "123:abc", "OTHER_BOT_TOKEN": "456:def"}, "secret_names": ["MAIN_BOT_TOKEN", "OTHER_BOT_TOKEN"]},
        {"environ": {"MAIN_BOT_TOKEN": "1"}, "secret_names": ["NOT_PRESENT", "MAIN_BOT_TOKEN"]},
        {"environ": {"AMPI_ORIGIN": "group:clip", "PATH": "/p"}, "secret_names": []},
        {"environ": {"anthropic_api_key": "lower", "Anthropic_Auth_Token": "mixed"}, "secret_names": []},
        {"environ": {"ANTHROPIC_API_KEY": ""}, "secret_names": []},
        {"environ": {"EMPTY": "", "X": "1"}, "secret_names": ["X"]},
        {"environ": {"A": "1", "B": "2"}, "secret_names": ["A", "A"]},
        {"environ": {"VAR_\u00e9": "\u00fc", "X": "1"}, "secret_names": ["VAR_\u00e9"]},
        {"environ": {"ANTHROPIC_API_KEY": "k"}, "secret_names": ["ANTHROPIC_API_KEY"]},
        {"environ": {"CLAUDE_CODE_OAUTH_TOKEN": "keep", "ANTHROPIC_API_KEY": "k"}, "secret_names": []},
    ]


def run_clean_env(inp: dict) -> dict:
    return {"env": cr.clean_env(inp["environ"], inp["secret_names"])}


FAMILIES[-1].run = run_clean_env


# ------------------------------------------------------------------------------------------------------------- run_turn

class _Proc:
    pid = 4242

    def __init__(self, spec: dict, log: list):
        self.spec, self.log, self.returncode = spec, log, None
        self._waits = 0

    async def communicate(self, data: bytes):
        how = self.spec.get("behavior", "exit")
        if how == "timeout":
            raise asyncio.TimeoutError
        if how == "cancel":
            raise asyncio.CancelledError
        self.log.append(["stdin", data.decode("utf-8")])
        self.returncode = self.spec.get("returncode", 0)
        out = base64.b64decode(self.spec["stdout_b64"]) if "stdout_b64" in self.spec else self.spec.get("stdout", "").encode()
        err = base64.b64decode(self.spec["stderr_b64"]) if "stderr_b64" in self.spec else self.spec.get("stderr", "").encode()
        return out, err

    def terminate(self):
        self.log.append(["terminate"])
        if self.spec.get("terminate_raises"):
            raise ProcessLookupError

    def kill(self):
        self.log.append(["kill"])

    async def wait(self):
        self._waits += 1
        if self.spec.get("stubborn") and self._waits == 1:
            raise asyncio.TimeoutError
        self.returncode = -9 if self.spec.get("stubborn") else -15
        return self.returncode


def result_json(text: str = "ok", **o: Any) -> dict:
    return {"stdout": _res(result=text, **o)}


def _turn(note: str, procs: list[dict], **over: Any) -> dict:
    base: dict[str, Any] = {"note": note, "command": ["claude"], "timeout_seconds": 900, "env": {"PATH": "/usr/bin", "HOME": "/home/a"},
                            "settings_file": None, "prompt": "hello", "cwd": "/work/space",
                            "session_id": "11111111-2222-3333-4444-555555555555", "started": False, "model": None,
                            "allowed_tools": ["Read"], "procs": procs}
    return {**base, **over}


def turn_inputs() -> list[dict]:
    ok = result_json()
    sid = "11111111-2222-3333-4444-555555555555"
    missing = {"stdout": _res(is_error=True, result=f"No conversation found with session ID: {sid}", subtype="error_during_execution")}
    in_use = {"stdout": _res(is_error=True, result=f"Error: Session ID {sid} is already in use.")}
    return [
        _turn("a new conversation: --session-id, one spawn, the prompt on stdin", [ok]),
        _turn("a later turn: --resume", [ok], started=True),
        _turn("a non-ASCII prompt is written as UTF-8", [ok], prompt="gr\u00fc\u00dfe \U0001F600\nzwei"),
        _turn("an empty prompt", [ok], prompt=""),
        _turn("the environment is the runner's own", [ok], env={"A": "1", "B": "2"}),
        _turn("extra_env is merged over the runner's environment", [ok], env={"A": "1", "B": "2"},
              extra_env={"B": "x", "MCP_TOOL_TIMEOUT": "1920000"}),
        _turn("an origin sets AMPI_ORIGIN, after extra_env", [ok], env={"A": "1"}, origin="group:clip",
              extra_env={"AMPI_ORIGIN": "ignored", "Z": "9"}),
        _turn("an empty origin sets nothing", [ok], origin=""),
        _turn("AMPI_ORIGIN in the runner's own environment is passed on when no origin is given (quirk)", [ok],
              env={"AMPI_ORIGIN": "inherited", "A": "1"}),
        _turn("the social run: origin forwarded:social and its extra environment", [ok], origin="forwarded:social",
              extra_env={"CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1", "MCP_CONNECTION_NONBLOCKING": "0"}, tools="", setting_sources="",
              extra_denied=list(bot_mod.SOCIAL_DENIED)),
        _turn("the default environment is os.environ without the billing variables", [ok], env=None,
              os_environ={"PATH": "/p", "ANTHROPIC_API_KEY": "k", "ANTHROPIC_AUTH_TOKEN": "t", "MAIN_BOT_TOKEN": "123:x", "X": "1"}),
        _turn("a settings file is passed to build_args", [ok], settings_file="/etc/claude-assistant/claude-settings.json"),
        _turn("on_spawn and on_exit see the pid, the origin (default 'private') and the tag", [ok], on_spawn="ok", on_exit="ok"),
        _turn("on_spawn with an origin and a tag", [ok], on_spawn="ok", on_exit="ok", origin="forwarded:private",
              tag=["chat", "main", 111, 0, "words"]),
        _turn("on_spawn gets the topic as a fourth argument when there is one", [ok], on_spawn="ok", on_exit="ok",
              tag=["chat", "main", 111, 5, "w"], topic=["role", True, False]),
        _turn("on_spawn raising an ordinary error is logged and the run goes on", [ok], on_spawn="error", on_exit="ok"),
        _turn("on_spawn raising NotRegistered stops the child and nothing runs (the owner-facing text is exact)",
              [{"behavior": "timeout"}], on_spawn="not_registered", on_exit="ok"),
        _turn("on_exit raising is swallowed", [ok], on_spawn="ok", on_exit="error"),
        _turn("a failing run is not retried when its text is something else", [{"stdout": _res(is_error=True, result="rate limited")}]),
        _turn("resume and 'No conversation found': retried once with --session-id, same session id", [missing, ok], started=True),
        _turn("the match ignores case", [{"stdout": _res(is_error=True, result="NO CONVERSATION FOUND")}, ok], started=True),
        _turn("the match is a search, anywhere in the text", [{"stdout": _res(is_error=True, result="x: no conversation found !")}, ok],
              started=True),
        _turn("resume, retried once, the second attempt fails the same way: stops, no third spawn", [missing, missing], started=True),
        _turn("resume and an error that is not 'no conversation found': no retry", [in_use], started=True),
        _turn("new and 'already in use': retried once with --resume", [in_use, ok]),
        _turn("the 'already in use' match ignores case", [{"stdout": _res(is_error=True, result="ALREADY IN USE")}, ok]),
        _turn("new, 'already in use' twice: stops after two spawns", [in_use, in_use]),
        _turn("new and 'no conversation found': no retry", [missing]),
        _turn("the retry reads the error from stderr when there is no payload", [{"returncode": 1, "stderr": "No conversation found"}, ok],
              started=True),
        _turn("an error with no text at all (exit 1, no output) is not retried", [{"returncode": 1}, ok], started=True),
        _turn("a successful run whose text mentions the phrases is not retried", [result_json("no conversation found, already in use")],
              started=True),
        _turn("the retry keeps every other argument and the prompt", [missing, ok], started=True, model="opus",
              allowed_tools=["Edit", "Read"], extra_args=["--verbose"], append_system_prompt="S", origin="group:clip",
              extra_env={"E": "1"}, on_spawn="ok", on_exit="ok", tag=["chat", "main", 1, 0, "w"], tools="", setting_sources="",
              json_schema="{}", system_prompt="P", watchers_edit=True, extra_denied=["X"]),
        _turn("a timeout: terminate, the text is 'stopped after N s' (truncated to whole seconds)", [{"behavior": "timeout"}],
              timeout_seconds=90.7),
        _turn("a timeout with on_exit", [{"behavior": "timeout"}], timeout_seconds=5, on_spawn="ok", on_exit="ok"),
        _turn("a timeout is not retried even when resuming", [{"behavior": "timeout"}, ok], started=True, timeout_seconds=1),
        _turn("a child that ignores SIGTERM is killed after the wait", [{"behavior": "timeout", "stubborn": True}], timeout_seconds=2),
        _turn("terminate finds the child gone", [{"behavior": "timeout", "terminate_raises": True}], timeout_seconds=2),
        _turn("cancellation: the child is stopped and the cancel goes on", [{"behavior": "cancel"}], on_spawn="ok", on_exit="ok"),
        _turn("invalid UTF-8 in stdout is decoded with replacement characters",
              [{"stdout_b64": b64(b'{"result": "a\xffb", "subtype": "success"}\n')}]),
        _turn("invalid UTF-8 in stderr is decoded with replacement characters (no payload: it is the detail)",
              [{"returncode": 1, "stderr_b64": b64(b"bad \xc3( byte")}]),
        _turn("the cost and duration are carried into the result", [result_json("ok", total_cost_usd=0.5, duration_ms=1234)]),
        _turn("a failing child with exit code 1 and an ok payload", [{**ok, "returncode": 1}]),
        _turn("a lone surrogate in the prompt: encode fails after the spawn, the child is left running and on_exit runs (quirk)",
              [ok], prompt="a\ud800b", on_spawn="ok", on_exit="ok"),
        _turn("the spawn itself fails: nothing else runs, on_exit is not called", [{"behavior": "spawn_fails"}], on_spawn="ok", on_exit="ok"),
    ]


@family("claude_run_turn", "ClaudeRunner(command, timeout_seconds=, max_concurrent=, env=, settings_file=).run_turn(prompt, cwd=, "
        "session_id=, started=, model=, allowed_tools=, ...) -> RunResult, with a fake subprocess", f"{RUNNER_SRC}:ClaudeRunner",
        note="`procs` are the children to hand out, one per spawn: {behavior: exit|timeout|cancel|spawn_fails, returncode, stdout, "
             "stdout_b64, stderr, stderr_b64, stubborn, terminate_raises}. output.events is everything that happened, in order: "
             "[spawn, {argv, cwd, env, pipes}], [on_spawn, pid, origin, tag(, topic)], [stdin, prompt], [terminate], [kill], "
             "[on_exit, pid]; `pipes` is true when stdin, stdout and stderr are all pipes. output.result is the RunResult (or "
             "`raised`: the exception class). `env` null: the runner's default (os.environ, as `os_environ`, without the billing "
             "variables). on_spawn / on_exit: absent = not set, ok, error (raises RuntimeError), not_registered (raises "
             "NotRegistered). All other keys of an input are run_turn keywords. Timeouts are simulated (the fake child raises "
             "TimeoutError at once), nothing waits")
def _turn_inputs() -> list:
    return turn_inputs()


def run_turn_case(inp: dict) -> dict:
    inp = dict(inp)
    log: list = []
    procs = list(inp.pop("procs"))
    for k in ("note",):
        inp.pop(k)
    runner_kw = {k: inp.pop(k) for k in ("command", "timeout_seconds", "env", "settings_file")}
    prompt, cwd = inp.pop("prompt"), inp.pop("cwd")
    hooks = {k: inp.pop(k, None) for k in ("on_spawn", "on_exit")}
    os_environ = inp.pop("os_environ", None)
    if inp.get("topic") is not None:
        inp["topic"] = tuple(inp["topic"])
    if inp.get("tag") is not None:
        inp["tag"] = tuple(inp["tag"])

    async def fake_exec(*args, cwd=None, env=None, stdin=None, stdout=None, stderr=None):
        spec = procs.pop(0)
        if spec.get("behavior") == "spawn_fails":
            raise FileNotFoundError(2, "No such file or directory")
        pipe = asyncio.subprocess.PIPE
        log.append(["spawn", {"argv": list(args), "cwd": cwd, "env": dict(env), "pipes": stdin == pipe and stdout == pipe and stderr == pipe}])
        return _Proc(spec, log)

    async def on_spawn(pid, origin, tag, *topic):
        log.append(["on_spawn", pid, origin, list(tag) if isinstance(tag, tuple) else tag, *([list(topic[0])] if topic else [])])
        if hooks["on_spawn"] == "error":
            raise RuntimeError("tools service down")
        if hooks["on_spawn"] == "not_registered":
            raise cr.NotRegistered

    async def on_exit(pid):
        log.append(["on_exit", pid])
        if hooks["on_exit"] == "error":
            raise RuntimeError("x")

    async def go():
        runner = cr.ClaudeRunner(runner_kw["command"], timeout_seconds=runner_kw["timeout_seconds"], max_concurrent=1,
                                 env=runner_kw["env"], settings_file=runner_kw["settings_file"])
        if hooks["on_spawn"]:
            runner.on_spawn = on_spawn
        if hooks["on_exit"]:
            runner.on_exit = on_exit
        return await runner.run_turn(prompt, cwd=Path(cwd), **inp)

    out: dict[str, Any] = {}
    environ = mock.patch.dict(os.environ, os_environ, clear=True) if os_environ is not None else contextlib.nullcontext()
    logging.disable(logging.CRITICAL)  # (the runner logs its retries and a failed registration)
    try:
        with mock.patch("asyncio.create_subprocess_exec", fake_exec), environ:
            try:
                out["result"] = asdict(asyncio.run(go()))
            except BaseException as e:  # noqa: BLE001 (CancelledError too)
                out["raised"] = type(e).__name__
    finally:
        logging.disable(logging.NOTSET)
    out["events"] = log
    out["spawns"] = sum(1 for e in log if e[0] == "spawn")
    return out


FAMILIES[-1].run = run_turn_case


# ----------------------------------------------------------------------------------------------------------- social (B2)

SOCIAL_ENV_KEYS = ("AMPI_TOOLS_SOCKET", "AMPI_WATCHERS_SOCKET")


def social_inputs() -> list[dict]:
    both = {"AMPI_TOOLS_SOCKET": "/run/ampi/tools.sock", "AMPI_WATCHERS_SOCKET": "/run/ampi/watchers.sock"}
    ig, th = "Bash(instagram:*)", "Bash(threads:*)"

    def s(note: str, tools: list[str], environ: dict | None = None) -> dict:
        return {"note": note, "tools": tools, "environ": both if environ is None else environ}
    return [
        s("both commands, both sockets", [ig, th]),
        s("threads first: the order follows the profile's", [th, ig]),
        s("only instagram", [ig]),
        s("only threads", [th]),
        s("no social rule: no tools (the bridge refuses to run then)", ["Read", "Bash(ls:*)"]),
        s("no tools at all", []),
        s("other rules are ignored", ["Read", ig, "Edit", "WebFetch"]),
        s("whitespace around a rule is stripped for the match", ["  " + ig + " ", "\t" + th]),
        s("a duplicated rule gives a duplicated command (quirk: no dedupe)", [ig, ig]),
        s("the rule is exact: lower case does not match", ["bash(instagram:*)", "Bash(Threads:*)"]),
        s("a wildcard variant does not match", ["Bash(instagram:*)x", "Bash(instagram)", "Bash(instagram *)"]),
        s("neither socket in the bridge's environment", [ig, th], {}),
        s("only the tools socket", [ig], {"AMPI_TOOLS_SOCKET": "/run/ampi/tools.sock"}),
        s("only the watchers socket", [ig], {"AMPI_WATCHERS_SOCKET": "/run/ampi/watchers.sock"}),
        s("an empty socket variable is left out", [ig], {"AMPI_TOOLS_SOCKET": "", "AMPI_WATCHERS_SOCKET": "/w.sock"}),
        s("other environment variables are not passed", [ig], {**both, "AMPI_ORIGIN": "x", "PATH": "/p", "AMPI_RUN": "r"}),
        s("a socket path with unicode and a space (JSON escaping)", [th], {"AMPI_TOOLS_SOCKET": "/run/\u00e9 x/t.sock"}),
    ]


@family("claude_social", "bot.social_setup(tools) -> (allowed, extra_args, env); the argv a social run is given", f"{BOT_SRC}:social_setup, "
        "SOCIAL_DENIED; src/assistant_bridge/claude_runner.py:build_args",
        note="input.environ is the bridge's own environment (only AMPI_TOOLS_SOCKET and AMPI_WATCHERS_SOCKET are read). The "
             "interpreter (sys.executable) is replaced by the text <python> everywhere. `argv` is what bot.py gives build_args for a "
             "social run (command [claude], session 11111111-2222-3333-4444-555555555555, resume false, model sonnet, "
             "allowed_tools = the first output, extra_args = the second, tools '', setting_sources '', "
             "extra_denied = SOCIAL_DENIED, append_system_prompt 'S', settings_file /etc/claude-assistant/claude-settings.json); "
             "its --mcp-config is TEXT (byte for byte). `run_env` is the extra environment the run is spawned with, `origin` "
             "its origin",
        header=lambda: {"social_denied": list(bot_mod.SOCIAL_DENIED), "social_commands": bot_mod.SOCIAL_COMMANDS,
                        "social_origin": bot_mod.SOCIAL_ORIGIN})
def _social_inputs() -> list:
    return social_inputs()


def run_social(inp: dict) -> dict:
    with mock.patch.dict(os.environ, inp["environ"], clear=True):
        allowed, extra_args, run_env = bot_mod.social_setup(inp["tools"])
    argv = cr.build_args(["claude"], session_id="11111111-2222-3333-4444-555555555555", resume=False, model="sonnet",
                         allowed_tools=allowed, append_system_prompt="S", extra_args=extra_args,
                         settings_file="/etc/claude-assistant/claude-settings.json", tools="", setting_sources="",
                         extra_denied=bot_mod.SOCIAL_DENIED)
    swap = json.dumps(sys.executable)
    assert sum(swap in a for a in extra_args) == 1
    norm = lambda t: t.replace(swap, '"<python>"')  # noqa: E731
    return {"allowed": list(allowed), "extra_args": [norm(a) for a in extra_args], "run_env": run_env, "origin": bot_mod.SOCIAL_ORIGIN,
            "argv": [norm(a) for a in argv]}


FAMILIES[-1].run = run_social


# ------------------------------------------------------------------------------------------------------- browse rules (B3)

BROWSE_RULES: list[str] = [
    # a bare Bash
    "Bash", " Bash", "Bash ", "\tBash\n", "Bash\u00a0", "Bash\u2003", "BASH", "bash", "Bash()", "Bash( )", "Bash(  )",
    # prefix rules of harmless commands
    "Bash(ls:*)", "Bash(ls)", "Bash(ls -la)", "Bash(cat:*)", "Bash(git status)", "Bash(git:*)", "Bash(grep -r foo)", "Bash(npm test)",
    "Bash(tool:*)", "Bash(instagram:*)", "Bash(threads:*)", "Bash(watchers:*)", "Bash(ampi-tools list)",
    # the browse command, in all its spellings
    "Bash(browse:*)", "Bash(browse)", "Bash(browse *)", "Bash(browse https://example.com)", "Bash(./browse)", "Bash(/usr/local/bin/browse:*)",
    "Bash(env browse)", "Bash(foo browse)", "Bash(foo browse bar)", "Bash(x:browse)", "Bash(a/browse b)", "Bash(browser)", "Bash(browse-x)",
    "Bash(browse_x:*)", "Bash(rebrowse)", "Bash(unbrowse:*)", "Bash(browse.py)", "Bash(browse;ls)", "Bash(BROWSE)", "Bash(Browse:*)",
    # the other refused commands
    "Bash(info:*)", "Bash(info)", "Bash(cat info.txt)", "Bash(cat info)", "Bash(a/info)", "Bash(checkout:*)", "Bash(checkout)",
    "Bash(git checkout main)", "Bash(payment:*)", "Bash(payment status)", "Bash(my-payment)", "Bash(payments)", "Bash(echo payment)",
    "Bash(information)", "Bash(info\tx)", "Bash(info\nx)",
    # wildcards in the first word
    "Bash(*)", "Bash(*:*)", "Bash(l*:*)", "Bash(ls*)", "Bash(*ls)", "Bash(ls:*)*", "Bash(? )", "Bash(ls *)", "Bash(ls -*)",
    "Bash(git *)", "Bash(**)", "Bash(a* b)",
    # command runners
    "Bash(env:*)", "Bash(env)", "Bash(env FOO=1 ls)", "Bash(timeout 5 ls)", "Bash(xargs:*)", "Bash(nice)", "Bash(nohup:*)", "Bash(setsid)",
    "Bash(stdbuf -o0 ls)", "Bash(sudo:*)", "Bash(exec)", "Bash(command -v ls)", "Bash(eval:*)", "Bash(time ls)", "Bash(watch ls)",
    "Bash(script)", "Bash(flock x y)", "Bash(sh:*)", "Bash(bash:*)", "Bash(bash -c ls)", "Bash(dash)", "Bash(zsh)", "Bash(fish)",
    "Bash(python:*)", "Bash(python3 x.py)", "Bash(python3.12:*)", "Bash(uv run x)", "Bash(uvx:*)", "Bash(pipx run x)", "Bash(node:*)",
    "Bash(npx foo)", "Bash(deno run x)", "Bash(bun x)", "Bash(perl -e 1)", "Bash(ruby x)", "Bash(php x)", "Bash(make)", "Bash(find . -exec ls)",
    "Bash(awk 1)", "Bash(busybox ls)", "Bash(/usr/bin/env:*)", "Bash(/bin/bash -c x)", "Bash(./python)", "Bash(../x/env)", "Bash(a/b/c/sh)",
    "Bash(ENV)", "Bash(Python3)", "Bash(envx)", "Bash(xenv)", "Bash(makefile)", "Bash(sh.exe)", "Bash(watching)",
    # paths and spacing
    "Bash(/usr/bin/ls:*)", "Bash(  ls  )", "Bash( ls:*)", "Bash(ls :*)", "Bash(:*)", "Bash(: )", "Bash(:ls)", "Bash(:browse)", "Bash(\tls)",
    "Bash(\u00a0ls)", "Bash(ls\u00a0browse)", "Bash(ls\u2003browse)", "Bash(ls\u001cbrowse)", "Bash(ls\u200bbrowse)", "Bash(ls\u0085browse)",
    "Bash(ls\nbrowse)", "Bash(ls\r\nbrowse)", "  Bash(ls)  ", "Bash(ls)\n", "\nBash(browse)\n", "Bash(ls)\u2028", "Bash(ls\n)",
    # not a Bash rule at all
    "Read", "Read(browse)", "Edit(./**)", "WebFetch", "WebSearch", "mcp__ampi__approve", "mcp__social__instagram", "Bash:ls", "BashOutput",
    "Bash (ls)", "Bash(ls", "Bash)", "Bash(ls))", "Bash((ls))", "Bash(ls) extra", "xBash(ls)", "", " ", "Bash\n(ls)", "Task(Bash)", "Skill",
    "Bash(\u00e9)", "Bash(\u00e9 browse)", "Bash(\U0001F600)", "Bash(ls \U0001F600 browse)",
]


@family("claude_browse_rule", "bot.is_browse_rule(rule) -> bool", f"{BOT_SRC}:is_browse_rule, COMMAND_RUNNERS",
        note="True for the bare rule `Bash` (after Python str.strip) and for `Bash(<x>)` (the whole rule, leading and trailing Python "
             "\\s allowed, `.` matches newlines) when <x> contains browse|info|checkout|payment as a word (preceded by start, \\s or `/`, "
             "followed by \\s, `:` or the end), or the first word (split at the first \\s or `:`, after strip) is empty, contains `*`, "
             "or its last `/` component is in COMMAND_RUNNERS. \\s and strip are Python's (Unicode: U+001C..U+001F, U+0085, U+00A0, "
             "U+2003, U+2028 count)",
        header=lambda: {"command_runners": sorted(bot_mod.COMMAND_RUNNERS)})
def _browse_inputs() -> list:
    return [{"rule": r} for r in BROWSE_RULES]


def run_browse_rule(inp: dict) -> dict:
    return {"is_browse_rule": bot_mod.is_browse_rule(inp["rule"])}


FAMILIES[-1].run = run_browse_rule


@family("claude_without_browse", "bot.without_browse(tools) -> tuple", f"{BOT_SRC}:without_browse",
        note="drops every rule for which is_browse_rule is true, keeps order and duplicates")
def _without_inputs() -> list:
    return [{"tools": t} for t in [
        [], ["Read"], ["Bash"], ["Read", "Bash", "Edit"], ["Bash(ls:*)", "Bash(browse:*)", "Bash(ls:*)"],
        ["Read", "Read", "Bash(info:*)", "Read"], ["Bash(env:*)", "Bash(git status)", "Bash(*)", "Bash(cat:*)"],
        ["WebFetch", "WebSearch", "Bash(checkout:*)", "Bash(payment:*)", "mcp__ampi__approve"],
        ["Edit(./**)", "Bash(instagram:*)", "Bash(threads:*)", "Bash(python3:*)", "Bash(tool:*)"],
        ["Bash()", "Bash(ls)", " Bash "], ["", "Bash(ls", "Read"],
    ]]


def run_without(inp: dict) -> dict:
    return {"tools": list(bot_mod.without_browse(inp["tools"]))}


FAMILIES[-1].run = run_without


def _watcher(allowed: list[str] | None) -> Watcher:
    return Watcher(name="w", kind="gmail", query="in:inbox", every_minutes=5.0, allowed_tools=None if allowed is None else tuple(allowed))


@family("claude_watcher_tools", "bot.watcher_tools(watcher, profile) -> tuple", f"{BOT_SRC}:watcher_tools",
        note="the watcher's own `allowed_tools` (null = the profile's) without browse rules; the profile's own list also loses "
             "rules whose base name (text before the first `(`) is WebFetch or WebSearch, the watcher's own list does not")
def _watcher_inputs() -> list:
    return [{"watcher": w, "profile": p} for w, p in [
        (None, []), (None, ["Read"]), (None, ["Read", "WebFetch", "WebSearch", "Grep"]), (None, ["WebFetch(domain:x.com)", "Read"]),
        (None, ["Bash", "Read"]), (None, ["Bash(ls:*)", "Bash(browse:*)", "WebFetch"]), (None, ["WebFetchX", "Web", "mcp__x__WebFetch"]),
        ([], ["Read", "WebFetch"]), (["Read"], ["Bash"]), (["WebFetch", "WebSearch", "Read"], ["Read"]),
        (["Bash(ls:*)", "Bash(browse)", "Bash(info:*)"], []), (["Bash"], ["Read"]), (["Read", "Read"], []),
        (None, ["Edit", "Bash(env:*)", "Bash(git status)", "Bash(instagram:*)", "WebSearch"]),
        (["Edit", "WebFetch(domain:a)"], ["Read"]),
    ]]


def run_watcher_tools(inp: dict) -> dict:
    profile = Profile(name="main", bot_token_env="MAIN_BOT_TOKEN", bot_token="123456:x", owner_ids=frozenset({111}),
                      workspace=Path("/nonexistent/workspace"), model="sonnet", allowed_tools=tuple(inp["profile"]), extra_args=())
    return {"tools": list(bot_mod.watcher_tools(_watcher(inp["watcher"]), profile))}


FAMILIES[-1].run = run_watcher_tools


THREAD_NAMES = ["", "a", "gmail-inbox", "Gmail-Inbox", "daily", "weekly-report", "w", "x" * 64, "name with spaces", "tab\there", "line\nbreak",
                "gr\u00fc\u00dfe", "\u65e5\u672c\u8a9e", "\U0001F600", "e\u0301", "\u00e9", "\u200b", "RTL \u202e mark", "NUL\x00char",
                "a\ud800b", "0", "1", "-1", "mail", "mail2", "mail 2", "todoist-today", "youtube", "telegram-news", "ampi"]


@family("claude_thread_id", "bot.watcher_thread_id(name) -> int", f"{BOT_SRC}:watcher_thread_id",
        note="-1 - crc32(name.encode('utf-8')) % 1_000_000_000: a negative pseudo-topic id; the modulo applies to the crc, then the "
             "minus. A name with a lone surrogate crashes Python (UnicodeEncodeError)")
def _thread_inputs() -> list:
    return [{"name": n} for n in THREAD_NAMES]


def run_thread_id(inp: dict) -> dict:
    got = bot_mod.watcher_thread_id(inp["name"])
    assert got == -1 - (zlib.crc32(inp["name"].encode()) % 1_000_000_000)
    return {"id": got}


FAMILIES[-1].run = run_thread_id


@family("claude_constants", "the constants of claude_runner.py and bot.py a port must carry", f"{RUNNER_SRC}; {BOT_SRC}",
        note="one case: every constant, its name and value; lists keep their order (DENIED_TOOLS and SOCIAL_DENIED order is the argv "
             "order); COMMAND_RUNNERS is a set, sorted here")
def _const_inputs() -> list:
    return [{}]


def run_constants(_inp: dict) -> dict:
    return {"BILLING_ENV_VARS": list(cr.BILLING_ENV_VARS), "DENIED_TOOLS": list(cr.DENIED_TOOLS), "WATCHERS_DENY": cr.WATCHERS_DENY,
            "WORKSPACE_EDIT": cr.WORKSPACE_EDIT, "EDIT_TOOLS_SCOPED": sorted(cr._EDIT_TOOLS), "EDIT_TOOLS": list(bot_mod.EDIT_TOOLS),
            "SOCIAL_DENIED": list(bot_mod.SOCIAL_DENIED), "SOCIAL_COMMANDS": bot_mod.SOCIAL_COMMANDS,
            "SOCIAL_ORIGIN": bot_mod.SOCIAL_ORIGIN, "COMMAND_RUNNERS": sorted(bot_mod.COMMAND_RUNNERS),
            "MISSING_SESSION_PATTERN": [cr._MISSING_SESSION.pattern, cr._MISSING_SESSION.flags & 2 == 2],
            "SESSION_IN_USE_PATTERN": [cr._SESSION_IN_USE.pattern, cr._SESSION_IN_USE.flags & 2 == 2],
            "STOP_TERM_WAIT_SECONDS": 10, "INSTALL_TIMEOUT": INSTALL_TIMEOUT}


FAMILIES[-1].run = run_constants
