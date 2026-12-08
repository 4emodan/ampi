"""Helpers of the bridge contract tests (test_bridge_*.py): config, environment, starting the bridge, reading the fakes.

Everything here talks to the bridge the way an operator does: a config file, environment variables, argv. Nothing imports
the bridge's modules.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from contract.fakes.telegram_api import Call, TelegramFake
from contract.harness import ContractEnv, Proc

TOKEN = "123456:contract-bot-token"
TOKEN_ENV = "MAIN_BOT_TOKEN"  # (ends in _TOKEN: fake_claude's env_names would list it if it leaked)
OWNER = 111
STRANGER = 222
GROUP = -100123
PROFILE = "main"
UUID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")

ALLOWED_TOOLS = ["Read", "Edit", "Bash(ls:*)"]
FAKE_API_KEY = "sk-ant-contract-fake-key"
FAKE_AUTH_TOKEN = "contract-fake-auth-token"

# What every run is told it may never use, in the order build_args passes it (claude_runner.DENIED_TOOLS + WATCHERS_DENY).
DENIED = [
    "Read(//proc/**)", "Read(//etc/claude-assistant/**)", "Read(~/.config/**)", "Read(~/.claude/**)", "Read(~/.claude.json)",
    "Read(~/config.toml)", "Read(~/config.toml.*)", "Read(~/.ssh/**)", "Read(~/data/**)",
    "Edit(./.claude/**)", "Edit(./.mcp.json)", "Edit(./CLAUDE.md)", "Edit(./CLAUDE.local.md)", "Edit(./**/CLAUDE.md)",
    "Edit(./**/CLAUDE.local.md)", "Edit(./watchers/INDEX.md)", "Edit(./watchers/*/STATUS.md)", "mcp__ampi__approve",
    "Edit(./watchers/**)",
]

COMMAND_NAMES = ["new", "reset", "cancel", "model", "persona", "topic", "react", "protect", "status", "watchers", "info",
                 "dashboard", "watcher", "social", "help"]


# --- configuration --------------------------------------------------------------------------------------------

def toml(value: Any) -> str:
    """A TOML value for strings, numbers, booleans and lists of them."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(toml(v) for v in value) + "]"
    return json.dumps(str(value))


def workspace(ct: ContractEnv) -> Path:
    return ct.root / "workspace"


def db_path(ct: ContractEnv) -> Path:
    return ct.root / "data" / "bridge.sqlite3"


def tools_socket_path(ct: ContractEnv) -> Path:
    return ct.root / "tools.sock"


def make_config(ct: ContractEnv, tg: TelegramFake, *, approvals: bool = False, ask_permissions: bool = False,
                run_timeout: int | None = None, telegram_api: str | None = None, claude_command: list[str] | None = None,
                top: str = "", profile: str = "", groups: bool = False, name: str = "config.toml") -> Path:
    """config.toml with one profile (owner 111, bot token in $MAIN_BOT_TOKEN), the fake Bot API, fake claude and the
    tools socket at ct.root/tools.sock. `top` and `profile` are extra TOML lines (top-level / in the profile)."""
    settings = ct.root / "claude-settings.json"
    settings.write_text("{}")
    lines = [
        f"claude_command = {toml(claude_command or ct.fake_claude)}",
        f"db_path = {toml(db_path(ct))}",
        f"telegram_api = {toml(telegram_api or tg.url)}",
        f"claude_settings = {toml(settings)}",
        *([f"run_timeout_seconds = {run_timeout}"] if run_timeout else []),
        top,
        "",
        "[tools]",
        f"socket = {toml(tools_socket_path(ct))}",
        f"tg_reader_socket = {toml(ct.root / 'tg-reader.sock')}",
        f"pkg_socket = {toml(ct.root / 'pkg.sock')}",
        f"approvals = {toml(approvals)}",
        "",
        "[[profiles]]",
        f"name = {toml(PROFILE)}",
        f"bot_token_env = {toml(TOKEN_ENV)}",
        f"owner_ids = {toml([OWNER])}",
        f"workspace = {toml(workspace(ct))}",
        'model = "sonnet"',
        f"allowed_tools = {toml(ALLOWED_TOOLS)}",
        'extra_args = ["--verbose"]',
        f"ask_permissions = {toml(ask_permissions)}",
        profile,
    ]
    if groups:
        lines += ["", "[[profiles.groups]]", f"chat_id = {GROUP}", 'name = "clip"', "batch_seconds = 0", "fresh_session = true"]
    path = ct.root / name
    path.write_text("\n".join(lines) + "\n")
    return path


def bridge_env(ct: ContractEnv, script: bool = False, **extra: str | None) -> dict[str, str]:
    """The bridge's environment: the minimal one plus the bot token, the API-billing variables it must not pass on, the
    tools socket path. With script=True claude runs read their script from script_path(ct) (FAKE_CLAUDE_SCRIPT)."""
    env: dict[str, str | None] = {
        TOKEN_ENV: TOKEN, "ANTHROPIC_API_KEY": FAKE_API_KEY, "ANTHROPIC_AUTH_TOKEN": FAKE_AUTH_TOKEN,
        "AMPI_TOOLS_SOCKET": str(tools_socket_path(ct)),
        # what runs the social MCP server in the Rust bridge (a deployment input; the Python bridge uses sys.executable)
        "AMPI_PYTHON": sys.executable,
    }
    if script:
        env["FAKE_CLAUDE_SCRIPT"] = str(script_path(ct))
    env.update(extra)
    return ct.env(**env)


def script_path(ct: ContractEnv) -> Path:
    return ct.root / "claude-script.json"


def write_script(ct: ContractEnv, actions: list[dict]) -> None:
    """The actions fake claude runs (script mode) in every run that starts after this call."""
    tmp = script_path(ct).with_suffix(".tmp")
    tmp.write_text(json.dumps(actions))
    tmp.replace(script_path(ct))


# --- starting ---------------------------------------------------------------------------------------------------

def start_bridge(ct: ContractEnv, targets, tg: TelegramFake, config: Path, env: dict[str, str] | None = None,
                 name: str = "bridge", wait: bool = True) -> Proc:
    """Starts the bridge; with wait=True returns once it is long-polling getUpdates."""
    before = len(tg.calls("getUpdates", TOKEN))
    proc = ct.start([*targets.bridge, "--config", str(config)], name, env=env if env is not None else bridge_env(ct))
    if wait:
        proc.wait_for(lambda: len(tg.calls("getUpdates", TOKEN)) > before, 20, "the bridge to poll getUpdates")
    return proc


def run_check(ct: ContractEnv, targets, config: Path, env: dict[str, str] | None = None) -> Proc:
    return ct.start([*targets.bridge, "--config", str(config), "--check"], "bridge-check",
                    env=env if env is not None else bridge_env(ct))


# --- reading what happened --------------------------------------------------------------------------------------

def sends(tg: TelegramFake, chat: int = OWNER, where: Callable[[Call], bool] | None = None) -> list[Call]:
    """sendMessage calls to a chat, in order."""
    return [c for c in tg.calls("sendMessage", TOKEN)
            if int(c.params.get("chat_id", 0)) == chat and (where is None or where(c))]


def wait_sends(proc: Proc, tg: TelegramFake, n: int = 1, chat: int = OWNER, where: Callable[[Call], bool] | None = None,
               timeout: float = 15.0) -> list[Call]:
    """Until at least n sendMessage calls to the chat (matching `where`) have arrived; returns all of them."""
    def got():
        found = sends(tg, chat, where)
        return found if len(found) >= n else None
    return proc.wait_for(got, timeout, f"{n} sendMessage call(s) to chat {chat}")


def wait_claude(ct: ContractEnv, proc: Proc, n: int = 1, timeout: float = 15.0) -> list[dict]:
    """Until fake claude has logged n runs; returns the log."""
    def got():
        calls = ct.claude_calls()
        return calls if len(calls) >= n else None
    return proc.wait_for(got, timeout, f"{n} claude run(s)")


def owner_says(tg: TelegramFake, text: str, thread: int = 0, **extra: Any) -> int:
    """The owner writes (in a topic if thread is given); returns the message id."""
    if thread:
        update = tg.push_topic(TOKEN, OWNER, thread, text, **extra)
    else:
        update = tg.push_private(TOKEN, OWNER, text, **extra)
    return update["message"]["message_id"]


def tap(tg: TelegramFake, message_id: int, data: str, user: int = OWNER, text: str = "", chat: int = OWNER,
        edit_date: int | None = None, with_message: bool = True) -> str:
    """A tap on an inline button of the bot's message `message_id` (with its text); returns the callback query's id.
    `edit_date` marks the message as edited (a tampered request); `with_message=False` is a press Telegram delivers without
    `message` (an inaccessible or inline message): the update has no `message` key at all."""
    message = {"message_id": message_id, "date": int(time.time()), "chat": {"id": chat, "type": "private"},
               "from": {"id": 123456, "is_bot": True, "first_name": "Fake", "username": "fake_bot"}, "text": text}
    if edit_date is not None:
        message["edit_date"] = edit_date
    cq_id = "cb-" + uuid.uuid4().hex[:8]
    query = {"id": cq_id, "from": {"id": user, "is_bot": False, "first_name": "Owner"}, "chat_instance": "fake", "data": data}
    if with_message:
        query["message"] = message
    tg.push_update(TOKEN, {"callback_query": query})
    return cq_id


def wait_answer(proc: Proc, tg: TelegramFake, cq_id: str, timeout: float = 15.0) -> Call:
    """The answerCallbackQuery call for one tap."""
    def got():
        hits = [c for c in tg.calls("answerCallbackQuery", TOKEN) if c.params.get("callback_query_id") == cq_id]
        return hits[0] if hits else None
    return proc.wait_for(got, timeout, f"answerCallbackQuery for {cq_id}")


def session_of(argv: list[str]) -> tuple[str, str]:
    """("--session-id" or "--resume", the session's UUID) of a claude argv; asserts the UUID's shape."""
    for flag in ("--session-id", "--resume"):
        if flag in argv:
            value = argv[argv.index(flag) + 1]
            assert UUID_RE.fullmatch(value), f"{flag} is not a UUID: {value!r}"
            return flag, value
    raise AssertionError(f"no session flag in {argv}")


def normalize_argv(argv: list[str]) -> list[Any]:
    """argv with the session UUID replaced by "<uuid>" (its shape checked) and the --mcp-config JSON parsed."""
    out: list[Any] = []
    prev = None
    for arg in argv:
        if prev in ("--session-id", "--resume"):
            assert UUID_RE.fullmatch(arg), f"{prev} is not a UUID: {arg!r}"
            arg = "<uuid>"
        elif prev == "--mcp-config":
            arg = json.loads(arg)
        out.append(arg)
        prev = arg if isinstance(arg, str) else None
    return out


def value_after(argv: list[str], flag: str) -> str:
    return argv[argv.index(flag) + 1]


GOLDEN_ARGS = Path(__file__).resolve().parents[1] / "vectors" / "bridge_claude_args.json"


def golden_args(scenario: str) -> dict:
    """The stored case of tests/vectors/bridge_claude_args.json (generated from today's Python): the exact
    --append-system-prompt, the --mcp-config JSON and the --permission-prompt-tool a run of this scenario is given."""
    for case in json.loads(GOLDEN_ARGS.read_text("utf-8"))["cases"]:
        if case["input"]["scenario"] == scenario:
            return case["output"]
    raise AssertionError(f"no golden case {scenario!r} in {GOLDEN_ARGS}")


PYTHON_MCP_ARGS = {"ampi": ["-I", "-m", "assistant_bridge.permission_mcp"], "social": ["-I", "-m", "assistant_bridge.social_mcp"]}
RUST_PERMISSION_MCP = "permission-mcp"  # the installed binary's name (docs/rust/stage2-bridge.md S8: /usr/local/lib/ampi-bridge/permission-mcp)
PERMISSION_MCP_ENV = "AMPI_CT_PERMISSION_MCP"  # a path to the Rust binary: what the bridge under test writes as the `ampi` command


def normalize_mcp_server(name: str, server: dict) -> str:
    """Normalises one server of an observed --mcp-config in place, strictly, and returns which form it was: "python" or "rust".

    The golden file (bridge_claude_args.json) holds the Python form: command "<python>", args `-I -m assistant_bridge.<module>`.
    Accepted, and nothing else:
      - python: an absolute interpreter path (last component starts with `python`) and exactly the args of PYTHON_MCP_ARGS[name] (any server);
      - rust (only the permission server "ampi"): an absolute path to the `permission-mcp` binary (the path in
        $AMPI_CT_PERMISSION_MCP when that is set, else any absolute path whose last component is `permission-mcp`) and `args == []`.
    The Rust form is then written in the golden's form (command "<python>", the Python args), so that one golden serves both: the
    env part of the config is compared as it is, with the same normalisation either way. A social server is always the Python one
    (social stays Python: S7 option B)."""
    command, args = server["command"], server["args"]
    assert isinstance(command, str) and command.startswith("/"), f"MCP server {name}: command is not an absolute path: {command!r}"
    if args == PYTHON_MCP_ARGS[name]:
        assert command.rsplit("/", 1)[-1].startswith("python"), f"MCP server {name}: the interpreter is not a python: {command!r}"
        form = "python"
    else:
        pinned = os.environ.get(PERMISSION_MCP_ENV)
        assert name == "ampi" and args == [], f"MCP server {name}: neither the Python form nor the Rust form: {command!r} {args!r}"
        assert command == pinned if pinned else command.rsplit("/", 1)[-1] == RUST_PERMISSION_MCP, \
            f"MCP server {name}: the Rust command is not {pinned or RUST_PERMISSION_MCP!r}: {command!r}"
        form = "rust"
    server["command"], server["args"] = "<python>", list(PYTHON_MCP_ARGS[name])
    return form


def mcp_command_form(argv: list[str]) -> str:
    """"python" or "rust": the form of the permission server's command in a claude argv (asserts it is one of the two)."""
    config = json.loads(value_after(argv, "--mcp-config"))
    return normalize_mcp_server("ampi", config["mcpServers"]["ampi"])


def observed_args(ct: ContractEnv, argv: list[str]) -> dict:
    """What a claude argv carries of the golden case, normalised the way the golden file says: the MCP server's command becomes
    "<python>" (normalize_mcp_server: the Python form or, for the permission server, the Rust binary), the runtime folder
    "<runtime>", the run token (32 hex digits, random) "<run-token>"."""
    mcp = tool = None
    if "--mcp-config" in argv:
        mcp = json.loads(value_after(argv, "--mcp-config"))
        for name, server in mcp["mcpServers"].items():
            normalize_mcp_server(name, server)
            env = server.get("env", {})
            if "AMPI_RUN" in env:
                assert re.fullmatch(r"[0-9a-f]{32}", env["AMPI_RUN"]), env["AMPI_RUN"]
                env["AMPI_RUN"] = "<run-token>"
            if "AMPI_PERMISSION_SOCKET" in env:
                env["AMPI_PERMISSION_SOCKET"] = env["AMPI_PERMISSION_SOCKET"].replace(str(ct.runtime_dir), "<runtime>")
            if "AMPI_WATCHERS_SOCKET" in env:  # (a social run's server: the bridge's own sockets)
                env["AMPI_WATCHERS_SOCKET"] = env["AMPI_WATCHERS_SOCKET"].replace(str(ct.runtime_dir), "<runtime>")
            if env.get("AMPI_TOOLS_SOCKET") == str(tools_socket_path(ct)):
                env["AMPI_TOOLS_SOCKET"] = "<tools-socket>"
    if "--permission-prompt-tool" in argv:
        tool = value_after(argv, "--permission-prompt-tool")
    system = value_after(argv, "--append-system-prompt") if "--append-system-prompt" in argv else None
    return {"append_system_prompt": system, "mcp_config": mcp, "permission_prompt_tool": tool}


def claude_signals(ct: ContractEnv) -> list[dict]:
    """The signals fake claude (modes "term" and "stubborn") has seen, in order: {"signal": "TERM", "pid": ...}."""
    path = ct.claude_log.with_name(ct.claude_log.name + ".signals")
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines()]


def children_of(pid: int) -> list[int]:
    """The live child processes of a process (Linux /proc)."""
    out = []
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            stat = Path(f"/proc/{entry}/stat").read_text()
            fields = stat[stat.rindex(")") + 2:].split()
        except (OSError, ValueError):
            continue
        if int(fields[1]) == pid and fields[0] != "Z":
            out.append(int(entry))
    return out


def process_gone(pid: int) -> bool:
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return True
    return stat[stat.rindex(")") + 2:].split()[0] in ("Z", "X")


def query_db(ct: ContractEnv, sql: str, args: tuple = ()) -> list[tuple]:
    """Rows of the bridge's SQLite file (read through sqlite3, as a database contract: tables and columns)."""
    con = sqlite3.connect(str(db_path(ct)), timeout=10)
    try:
        return con.execute(sql, args).fetchall()
    finally:
        con.close()


def socket_mode(path: Path | str) -> int:
    return os.stat(path).st_mode & 0o777
