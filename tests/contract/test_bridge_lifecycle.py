"""Bridge contract: --check, the run timeout, /cancel, shutdown, and what a claude run may not see of the bridge."""

from __future__ import annotations

import os
import time

import pytest
from contract.bridge_util import (TOKEN, bridge_env, children_of, make_config, owner_says, process_gone, run_check, sends,
                                  start_bridge, wait_claude, wait_sends, workspace, write_script)

slow = pytest.mark.slow


# --- --check ---------------------------------------------------------------------------------------------------------

def test_check_passes_on_a_valid_config(ct, tg, targets):
    proc = run_check(ct, targets, make_config(ct, tg))
    assert proc.wait_exit(30) == 0
    lines = proc.stdout_text().splitlines()
    assert lines[0] == "claude CLI: 0.0.0 (fake claude)"
    assert lines[1] == f"profile main: bot @fake_bot, workspace {workspace(ct)}"
    assert lines[-1] == "OK"
    assert [c.method for c in tg.calls(token=TOKEN)] == ["getMe"]  # (it does not poll)
    assert [c["args"] for c in ct.claude_calls()] == [["--version"]]


@pytest.mark.parametrize("what", ["forbidden flag", "no config", "missing token", "http api", "bad toml"])
def test_check_refuses_an_invalid_config(ct, tg, targets, what):
    env = bridge_env(ct)
    if what == "forbidden flag":
        config = make_config(ct, tg, claude_command=[*ct.fake_claude, "--dangerously-skip-permissions"])
    elif what == "no config":
        config = ct.root / "missing.toml"
    elif what == "missing token":
        config, env = make_config(ct, tg), bridge_env(ct, MAIN_BOT_TOKEN=None)
    elif what == "http api":
        config = make_config(ct, tg, telegram_api="http://127.0.0.1:1")
    else:
        config = make_config(ct, tg)
        config.write_text("this is [not toml")
    proc = run_check(ct, targets, config, env)
    assert proc.wait_exit(30) == 2
    assert proc.stdout_text().strip() == ""  # (it says why on stderr, in words that are not pinned, and goes no further)
    assert tg.calls(token=TOKEN) == [] and ct.claude_calls() == []


def test_check_fails_when_telegram_or_claude_does_not_answer(ct, tg, targets):
    tg.fail_400("getMe", "Unauthorized")
    proc = run_check(ct, targets, make_config(ct, tg))
    assert proc.wait_exit(30) == 1
    out = proc.stdout_text()
    assert "profile main: Telegram error: getMe: Unauthorized" in out and out.strip().endswith("FAILED")

    proc = run_check(ct, targets, make_config(ct, tg, claude_command=[str(ct.root / "no-such-claude")], name="other.toml"))
    assert proc.wait_exit(30) == 1
    assert proc.stdout_text().startswith("claude CLI: not runnable") and proc.stdout_text().strip().endswith("FAILED")


# --- the run's life -----------------------------------------------------------------------------------------------

def test_run_timeout_stops_claude_and_says_so(ct, tg, targets):
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg, run_timeout=1), bridge_env(ct, FAKE_CLAUDE_MODE="sleep"))
    owner_says(tg, "take your time")
    (run,) = wait_claude(ct, bridge)
    assert run["pid"] in children_of(bridge.pid) or process_gone(run["pid"])
    (reply,) = wait_sends(bridge, tg)
    assert reply.params["text"] == "⚠️ stopped after 1 s" and "parse_mode" not in reply.params
    bridge.wait_for(lambda: process_gone(run["pid"]), 10, "claude to be terminated")
    assert children_of(bridge.pid) == []


def test_cancel_stops_the_run(ct, tg, targets):
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg), bridge_env(ct, FAKE_CLAUDE_MODE="sleep"))
    owner_says(tg, "a long task")
    (run,) = wait_claude(ct, bridge)
    owner_says(tg, "/cancel")
    (reply,) = wait_sends(bridge, tg)
    assert reply.params["text"] == "⏹ Stopped." and "parse_mode" not in reply.params
    bridge.wait_for(lambda: process_gone(run["pid"]), 10, "claude to be terminated")
    assert len(sends(tg)) == 1 and len(ct.claude_calls()) == 1


def test_sigterm_ends_the_bridge_and_its_claude_run(ct, tg, targets):
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg), bridge_env(ct, FAKE_CLAUDE_MODE="sleep"))
    owner_says(tg, "a long task")
    (run,) = wait_claude(ct, bridge)
    assert not process_gone(run["pid"])
    assert bridge.stop(timeout=15) == 0
    assert process_gone(run["pid"])  # (terminated and collected before the bridge went)


@slow
def test_a_claude_that_ignores_sigterm_is_killed_after_ten_seconds(ct, tg, targets):
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg, run_timeout=1), bridge_env(ct, FAKE_CLAUDE_MODE="stubborn"))
    began = time.monotonic()
    owner_says(tg, "stuck")
    (run,) = wait_claude(ct, bridge)
    (reply,) = wait_sends(bridge, tg, timeout=40)
    assert reply.params["text"] == "⚠️ stopped after 1 s"
    assert reply.at - began >= 10.5  # 1 s timeout, then SIGTERM, then 10 s of patience, then SIGKILL
    assert process_gone(run["pid"])


@pytest.mark.skipif(getattr(os, "getuid", lambda: 1)() == 0, reason="root can read any /proc file")
def test_a_run_cannot_read_the_bridges_environment(ct, tg, targets):
    write_script(ct, [])
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg), bridge_env(ct, script=True))
    write_script(ct, [{"run": ["cat", f"/proc/{bridge.pid}/environ"]}, {"run": ["cat", f"/proc/{bridge.pid}/cmdline"]}])
    owner_says(tg, "read the secrets")
    (run,) = wait_claude(ct, bridge)
    environ, cmdline = run["script"]
    assert environ["rc"] != 0 and environ["stdout"] == "" and "Permission denied" in environ["stderr"]
    assert "123456:contract-bot-token" not in environ["stdout"] + cmdline["stdout"]  # (the bot token is nowhere in view)
    # control: the run can read its own environment, so the denial above is about the bridge
    write_script(ct, [{"run": ["cat", "/proc/self/environ"]}])
    owner_says(tg, "read your own")
    (second,) = wait_claude(ct, bridge, 2)[1:]
    assert "AMPI_WATCHERS_SOCKET=" in second["script"][0]["stdout"]
