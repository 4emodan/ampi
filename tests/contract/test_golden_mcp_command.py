"""The golden normalisation of the MCP server command (B4): the Python command and the Rust one, strictly, nothing else.

No process is started: these check `bridge_util.normalize_mcp_server` and `observed_args` on hand-written --mcp-config values, so
that the day the Rust bridge writes `command = <permission-mcp binary>, args = []` the same golden
(tests/vectors/bridge_claude_args.json) accepts it, and a wrong command is still refused.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from contract.bridge_util import (PERMISSION_MCP_ENV, golden_args, mcp_command_form, normalize_mcp_server, observed_args)

RUNTIME = "/run/ct"
TOKEN = "0123456789abcdef0123456789abcdef"
PY_ARGS = ["-I", "-m", "assistant_bridge.permission_mcp"]
RUST = "/usr/local/lib/ampi-bridge/permission-mcp"
CT = SimpleNamespace(runtime_dir=Path(RUNTIME), root=Path("/r"))


@pytest.fixture(autouse=True)
def _no_binary_under_test(monkeypatch):
    """These cases check the normaliser on hand-written commands, so the binary a run is told to test must not leak in."""
    monkeypatch.delenv(PERMISSION_MCP_ENV, raising=False)


def argv_with(command: str, args: list[str], name: str = "ampi") -> list[str]:
    env = {"AMPI_PERMISSION_SOCKET": f"{RUNTIME}/permission-main.sock", "AMPI_RUN": TOKEN}
    config = {"mcpServers": {name: {"command": command, "args": args, "env": env}}}
    return ["--mcp-config", json.dumps(config), "--permission-prompt-tool", "mcp__ampi__approve"]


def golden_for_permissions() -> dict:
    golden = golden_args("private_permissions")
    return {"append_system_prompt": None, "mcp_config": golden["mcp_config"], "permission_prompt_tool": golden["permission_prompt_tool"]}


def test_the_python_command_matches_the_golden():
    got = observed_args(CT, argv_with("/home/u/.venv/bin/python", PY_ARGS))
    assert got["mcp_config"] == golden_for_permissions()["mcp_config"]
    assert got["permission_prompt_tool"] == "mcp__ampi__approve"


def test_the_rust_command_matches_the_same_golden():
    got = observed_args(CT, argv_with(RUST, []))
    assert got["mcp_config"] == golden_for_permissions()["mcp_config"]  # (the env part is the golden's: socket, run token)


def test_the_rust_command_with_the_pinned_path(monkeypatch):
    monkeypatch.setenv(PERMISSION_MCP_ENV, "/opt/build/target/release/permission-mcp")
    assert mcp_command_form(argv_with("/opt/build/target/release/permission-mcp", [])) == "rust"
    with pytest.raises(AssertionError, match="Rust command is not"):
        mcp_command_form(argv_with(RUST, []))  # (a different binary than the one the test was told to run)


def test_the_form_is_reported():
    assert mcp_command_form(argv_with("/usr/bin/python3", PY_ARGS)) == "python"
    assert mcp_command_form(argv_with(RUST, [])) == "rust"


@pytest.mark.parametrize("command,args,why", [
    ("python3", PY_ARGS, "relative command"),
    ("", PY_ARGS, "empty command"),
    ("/usr/bin/python3", [], "the Python command without its module"),
    ("/usr/bin/python3", ["-m", "assistant_bridge.permission_mcp"], "no -I"),
    ("/usr/bin/python3", [*PY_ARGS, "--extra"], "an extra argument"),
    ("/usr/bin/python3", ["-I", "-m", "assistant_bridge.social_mcp"], "the social module on the permission server"),
    (RUST, ["--stdio"], "the Rust binary with arguments"),
    (RUST, [*PY_ARGS], "the Rust binary with the Python arguments"),
    ("/usr/bin/other-mcp", [], "another binary with no args"),
    ("/usr/local/lib/ampi-bridge/permission-mcp2", [], "a binary whose name only starts like it"),
    ("/usr/local/lib/ampi-bridge/xpermission-mcp", [], "a binary whose name only ends like it"),
    ("/usr/local/lib/ampi-bridge/permission-mcp/", [], "a trailing slash"),
    ("permission-mcp", [], "the binary name without a path"),
])
def test_anything_else_is_refused(command, args, why):
    with pytest.raises(AssertionError):
        normalize_mcp_server("ampi", {"command": command, "args": args, "env": {}})


def test_a_social_server_stays_python():
    server = {"command": "/usr/bin/python3", "args": ["-I", "-m", "assistant_bridge.social_mcp"], "env": {}}
    assert normalize_mcp_server("social", server) == "python" and server["command"] == "<python>"
    with pytest.raises(AssertionError):
        normalize_mcp_server("social", {"command": "/usr/local/lib/ampi-bridge/social-mcp", "args": [], "env": {}})
    with pytest.raises(AssertionError):
        normalize_mcp_server("social", {"command": RUST, "args": [], "env": {}})


def test_an_unknown_server_name_is_refused():
    with pytest.raises(KeyError):
        normalize_mcp_server("other", {"command": "/usr/bin/python3", "args": PY_ARGS, "env": {}})


def test_the_env_is_not_relaxed():
    """Only the command changes between the two forms: a different socket or a missing token still fails the comparison."""
    argv = argv_with(RUST, [])
    config = json.loads(argv[1])
    config["mcpServers"]["ampi"]["env"]["AMPI_PERMISSION_SOCKET"] = "/elsewhere/permission-main.sock"
    argv[1] = json.dumps(config)
    assert observed_args(CT, argv)["mcp_config"] != golden_for_permissions()["mcp_config"]
    config["mcpServers"]["ampi"]["env"] = {"AMPI_RUN": TOKEN}
    argv[1] = json.dumps(config)
    assert observed_args(CT, argv)["mcp_config"] != golden_for_permissions()["mcp_config"]
