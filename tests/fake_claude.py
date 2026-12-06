"""Stand-in for the `claude` CLI used by the tests.

Behaviour is chosen with FAKE_CLAUDE_MODE:
  echo     reply with the prompt and the arguments (default)
  missing  fail with "No conversation found" when --resume is used, else echo
  inuse    fail with "already in use" when --session-id is used, else echo
  error    return an is_error result
  garbage  print non-JSON output and exit 1
  sleep    sleep for a long time
  stubborn like sleep, but ignores SIGTERM (only SIGKILL stops it)
Every invocation appends its arguments to FAKE_CLAUDE_LOG (one JSON line) if set. The line also holds its `pid`, `home`
and `path` (the HOME and PATH it was given), and `env_names`: the
sorted names (never the values) of environment variables that look like secrets or Ampi's own (ANTHROPIC_*, CLAUDE_*,
*_TOKEN, *_KEY, *_SECRET, AMPI_*).

Before it reads its prompt a run appends {"started": pid} to FAKE_CLAUDE_LOG + ".started" (a separate file, so the main
log keeps one line per finished read of a prompt).

`--version` prints a version and exits. Standard input is read only when it is a pipe or file (nothing is waited for on a
terminal or a closed descriptor).

Script mode: FAKE_CLAUDE_SCRIPT names a JSON file with a list of actions, run in order before the reply:
  {"socket": PATH_OR_ENVNAME, "send": OBJECT_OR_STRING}  connect to a Unix socket, send one line, read until it closes
  {"run": [ARGV...]}                                     run a command, capture its output and exit code
Paths and arguments may use $NAME (an environment variable), and "socket" may be just the name of one, like
"AMPI_TOOLS_SOCKET". Strings inside "send" may use $NAME too. In script mode the environment of the MCP servers named by
--mcp-config is added to the script's own (as Claude Code would give it to them), but not to the logged `env_names`.
Each answer goes into the log line under "script" (a list, one entry per action).
"""

import fnmatch
import json
import os
import socket
import subprocess
import sys
import time

args = sys.argv[1:]
SECRET_PATTERNS = ("ANTHROPIC_*", "CLAUDE_*", "*_TOKEN", "*_KEY", "*_SECRET", "AMPI_*")


def read_stdin() -> str:
    try:
        if sys.stdin is None or sys.stdin.isatty():
            return ""
        return sys.stdin.read()
    except (OSError, ValueError):
        return ""


def env_names() -> list[str]:
    return sorted(n for n in os.environ if any(fnmatch.fnmatchcase(n, p) for p in SECRET_PATTERNS))


REAL_ENV_NAMES = env_names()  # (before any MCP environment is added)


def add_mcp_env() -> None:
    """The variables a --mcp-config gives its servers: the script uses them (an MCP server would have them)."""
    if "--mcp-config" not in args:
        return
    try:
        servers = json.loads(args[args.index("--mcp-config") + 1]).get("mcpServers", {})
        for server in servers.values():
            for name, value in (server.get("env") or {}).items():
                os.environ.setdefault(name, str(value))
    except (ValueError, IndexError, AttributeError):
        pass


def socket_path(value: str) -> str:
    path = os.path.expandvars(value)
    if "/" not in value and value in os.environ:
        path = os.environ[value]
    return path


def expand(value):
    if isinstance(value, str):
        return os.path.expandvars(value) if "$" in value else value
    if isinstance(value, list):
        return [expand(v) for v in value]
    if isinstance(value, dict):
        return {k: expand(v) for k, v in value.items()}
    return value


def run_socket(action: dict) -> dict:
    path = socket_path(str(action["socket"]))
    sent = expand(action.get("send"))
    out = {"socket": path, "send": sent}
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(float(action.get("timeout", 60)))
            s.connect(path)
            s.sendall((sent if isinstance(sent, str) else json.dumps(sent)).encode() + b"\n")
            raw = b""
            while True:
                part = s.recv(65536)
                if not part:
                    break
                raw += part
        text = raw.decode("utf-8", "replace")
        try:
            out["reply"] = json.loads(text)
        except ValueError:
            out["reply"] = text
    except OSError as e:
        out["error"] = f"{type(e).__name__}: {e}"
    return out


def run_command(action: dict) -> dict:
    argv = [os.path.expandvars(str(a)) for a in action["run"]]
    out = {"run": argv}
    try:
        done = subprocess.run(argv, capture_output=True, text=True, stdin=subprocess.DEVNULL,
                              timeout=float(action.get("timeout", 60)))
        out.update(rc=done.returncode, stdout=done.stdout, stderr=done.stderr)
    except (OSError, subprocess.TimeoutExpired) as e:
        out["error"] = f"{type(e).__name__}: {e}"
    return out


def run_script(path: str) -> list[dict]:
    add_mcp_env()
    results = []
    try:
        with open(path, encoding="utf-8") as f:
            actions = json.load(f)
        for action in actions:
            if "socket" in action:
                results.append(run_socket(action))
            elif "run" in action:
                results.append(run_command(action))
            else:
                results.append({"error": f"unknown action {sorted(action)}"})
    except (OSError, ValueError, TypeError, KeyError) as e:
        results.append({"error": f"script: {type(e).__name__}: {e}"})
    return results


def result(text, is_error=False, subtype="success"):
    print(json.dumps({
        "type": "result",
        "subtype": subtype,
        "is_error": is_error,
        "result": text,
        "session_id": "x",
        "total_cost_usd": 0.0123,
        "duration_ms": 42,
    }))


def log_call(prompt, script=None):
    log_path = os.environ.get("FAKE_CLAUDE_LOG")
    if not log_path:
        return
    line = {"args": args, "prompt": prompt, "cwd": os.getcwd(), "env_has_api_key": "ANTHROPIC_API_KEY" in os.environ,
            "origin": os.environ.get("AMPI_ORIGIN"), "env_names": REAL_ENV_NAMES, "pid": os.getpid(),
            "home": os.environ.get("HOME"), "path": os.environ.get("PATH")}
    if script is not None:
        line["script"] = script
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(line) + "\n")


if "--version" in args:
    log_call("")
    print("0.0.0 (fake claude)")
    sys.exit(0)

if os.environ.get("FAKE_CLAUDE_LOG"):  # "started" (its pid), before it reads its prompt: tests wait on it, not on a sleep
    with open(os.environ["FAKE_CLAUDE_LOG"] + ".started", "a", encoding="utf-8") as f:
        f.write(json.dumps({"started": os.getpid()}) + "\n")

prompt = read_stdin()
mode = os.environ.get("FAKE_CLAUDE_MODE", "echo")
script_file = os.environ.get("FAKE_CLAUDE_SCRIPT")
log_call(prompt, run_script(script_file) if script_file else None)

if mode == "sleep":
    time.sleep(60)
elif mode == "stubborn":
    import signal
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    time.sleep(60)
elif mode == "garbage":
    print("something went wrong", file=sys.stderr)
    sys.exit(1)
elif mode == "error":
    result("API Error: overloaded", is_error=True)
    sys.exit(1)
elif mode == "missing" and "--resume" in args:
    print("No conversation found with session ID: abc", file=sys.stderr)
    sys.exit(1)
elif mode == "inuse" and "--session-id" in args:
    print("Error: Session ID abc is already in use.", file=sys.stderr)
    sys.exit(1)
else:
    result(f"echo: {prompt}")
