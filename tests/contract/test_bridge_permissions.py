"""Bridge contract: the permission socket ([[profiles]] ask_permissions = true): run tokens, pm: buttons, withdrawal."""

from __future__ import annotations

import json
import re
import socket

from contract.bridge_util import (OWNER, STRANGER, TOKEN, bridge_env, golden_args, make_config, observed_args, owner_says,
                                  socket_mode, start_bridge, tap, value_after, wait_answer, wait_claude, wait_sends,
                                  write_script)

PERMISSION = {"cmd": "permission", "run": "$AMPI_RUN", "tool": "Bash", "input": {"command": "ls -la", "description": "list"}}


def ask_script(extra: dict | None = None) -> list[dict]:
    return [{"socket": "AMPI_PERMISSION_SOCKET", "send": PERMISSION, **(extra or {})}]


def buttons_of(call):
    return [b for row in call.param("reply_markup")["inline_keyboard"] for b in row]


def request_messages(tg):
    return [c for c in tg.calls("sendMessage", TOKEN) if c.params.get("reply_markup")]


def tap_accepted(bridge, tg, mid, data, text=""):
    """A tap on a request that is open. The bridge notes a request as open only after Telegram has answered its send, so a
    tap that comes at once may find it not yet there: ask again until it is not "closed"."""
    for _ in range(20):
        answer = wait_answer(bridge, tg, tap(tg, mid, data, text=text))
        if answer.params.get("text") != "This request is closed.":
            return answer
    raise AssertionError("the request stayed closed")


def setup(ct, tg, targets, actions, **config):
    write_script(ct, actions)
    return start_bridge(ct, targets, tg, make_config(ct, tg, ask_permissions=True, **config), bridge_env(ct, script=True))


def test_a_run_gets_the_permission_tool_and_its_token(ct, tg, targets):
    write_script(ct, [])
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg, ask_permissions=True), bridge_env(ct, script=True))
    owner_says(tg, "hi")
    wait_sends(bridge, tg)
    (run,) = wait_claude(ct, bridge)
    args = run["args"]
    assert value_after(args, "--permission-prompt-tool") == "mcp__ampi__approve"
    assert "mcp__ampi__install_system_packages" in value_after(args, "--allowedTools").split(",")
    assert "mcp__ampi__approve" in value_after(args, "--disallowedTools").split(",")  # (only Claude Code may call it)
    # the exact system prompt, MCP config (interpreter, runtime folder and run token normalised) and permission tool
    assert observed_args(ct, args) == golden_args("private_permissions")
    server = json.loads(value_after(args, "--mcp-config"))["mcpServers"]["ampi"]
    sock = str(ct.runtime_dir / "permission-main.sock")
    assert server["env"].keys() == {"AMPI_PERMISSION_SOCKET", "AMPI_RUN"} and server["env"]["AMPI_PERMISSION_SOCKET"] == sock
    assert not {"AMPI_PERMISSION_SOCKET", "AMPI_RUN"} & set(run["env_names"])  # (only the MCP server's own environment)
    assert socket_mode(sock) == 0o700  # (umask 077: only the assistant user can connect)
    # the token is only good while its run goes on
    token = server["env"]["AMPI_RUN"]
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(10)
        s.connect(sock)
        s.sendall(json.dumps({"cmd": "permission", "run": token, "tool": "Bash", "input": {"command": "ls"}}).encode() + b"\n")
        reply = json.loads(s.makefile().readline())
    assert reply == {"allow": False, "error": "This request doesn't come from a running task; ignored."}


def test_the_owner_approves_a_request_with_the_pm_button(ct, tg, targets):
    bridge = setup(ct, tg, targets, ask_script())
    owner_says(tg, "run something")
    shown = bridge.wait_for(lambda: request_messages(tg), 10, "the permission request")[0]
    text = shown.params["text"]
    assert text == "🔐 Ampi asks permission (#1, from the private chat)\n\nRun a command:\n\nls -la\n\n(list)"
    assert shown.params["chat_id"] == OWNER and "parse_mode" not in shown.params
    approve, reject = buttons_of(shown)
    assert (approve["text"], reject["text"]) == ("✅ Approve", "❌ Reject")
    assert re.fullmatch(r"pm:1:[0-9a-f]{16}:y", approve["callback_data"])
    assert reject["callback_data"] == approve["callback_data"][:-1] + "n"
    mid, nonce = shown.result["message_id"], approve["callback_data"].split(":")[2]
    # taps that are not accepted: a stranger, a wrong nonce, another message
    assert "text" not in wait_answer(bridge, tg, tap(tg, mid, approve["callback_data"], user=STRANGER)).params
    bad = wait_answer(bridge, tg, tap(tg, mid, f"pm:1:{'0' * 16}:y"))
    assert bad.params["text"] == "This request is closed."
    assert wait_answer(bridge, tg, tap(tg, mid + 50, approve["callback_data"])).params["text"] == "This request is closed."
    assert ct.claude_calls() == []  # (still waiting for the owner)
    ok = tap_accepted(bridge, tg, mid, approve["callback_data"], text)
    assert ok.params["text"] == "Allowed"
    edit = tg.wait_call("editMessageText", TOKEN)
    assert edit.params["message_id"] == mid and edit.params["text"] == f"{text}\n\n✅ Allowed"
    (run,) = wait_claude(ct, bridge)
    (answer,) = run["script"]
    assert answer["reply"] == {"allow": True}
    wait_sends(bridge, tg)  # (the run's own answer still comes back)


def test_the_owner_rejects_a_request(ct, tg, targets):
    bridge = setup(ct, tg, targets, ask_script())
    owner_says(tg, "run something")
    shown = bridge.wait_for(lambda: request_messages(tg), 10, "the permission request")[0]
    reject = buttons_of(shown)[1]
    assert tap_accepted(bridge, tg, shown.result["message_id"], reject["callback_data"]).params["text"] == "Rejected"
    (run,) = wait_claude(ct, bridge)
    reply = run["script"][0]["reply"]
    assert reply["allow"] is False and reply["message"].startswith("The owner rejected this. Don't retry it")
    edit = tg.wait_call("editMessageText", TOKEN)
    assert edit.params["text"].endswith("\n\n❌ Rejected")


def test_a_request_is_withdrawn_when_the_run_goes_away(ct, tg, targets):
    bridge = setup(ct, tg, targets, ask_script({"timeout": 1}))  # the run gives up waiting after a second
    owner_says(tg, "run something")
    shown = bridge.wait_for(lambda: request_messages(tg), 10, "the permission request")[0]
    mid = shown.result["message_id"]
    edit = tg.wait_call("editMessageText", TOKEN, timeout=15)
    assert edit.params["message_id"] == mid and edit.params["text"] == f"{shown.params['text']}\n\n⏹ Withdrawn (the task ended)."
    (run,) = wait_claude(ct, bridge)
    assert "error" in run["script"][0]  # (the run's own side timed out)
    late = wait_answer(bridge, tg, tap(tg, mid, buttons_of(shown)[0]["callback_data"]))
    assert late.params["text"] == "This request is closed."


def test_unknown_tokens_and_requests_are_refused(ct, tg, targets):
    bridge = setup(ct, tg, targets, [
        {"socket": "AMPI_PERMISSION_SOCKET", "send": {**PERMISSION, "run": "not-a-token"}},
        {"socket": "AMPI_PERMISSION_SOCKET", "send": {"cmd": "mystery", "run": "$AMPI_RUN"}},
        {"socket": "AMPI_PERMISSION_SOCKET", "send": {"cmd": "packages", "run": "$AMPI_RUN", "packages": ["Not A Package"]}},
    ])
    owner_says(tg, "go")
    (run,) = wait_claude(ct, bridge)
    first, second, third = (a["reply"] for a in run["script"])
    assert first == {"allow": False, "error": "This request doesn't come from a running task; ignored."}
    assert second == {"allow": False, "error": "unknown request"}
    assert third["ok"] is False and third["text"].startswith("Give 1-10 Ubuntu package names")
    assert not request_messages(tg)  # (nothing was shown to the owner)
