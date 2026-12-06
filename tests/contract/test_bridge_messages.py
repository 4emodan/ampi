"""Bridge contract: the owner's messages become claude runs, and the runs' answers come back as Telegram messages."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
from contract.bridge_util import (ALLOWED_TOOLS, COMMAND_NAMES, DENIED, GROUP, OWNER, STRANGER, TOKEN, TOKEN_ENV, UUID_RE,
                                  bridge_env, golden_args, make_config, normalize_argv, observed_args, owner_says, session_of,
                                  start_bridge, value_after, wait_claude, wait_sends, workspace, sends)

VECTORS = Path(__file__).resolve().parents[1] / "vectors"


def test_startup_calls_to_telegram(ct, tg, targets):
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg))
    methods = [c.method for c in tg.calls(token=TOKEN)]
    assert methods[:3] == ["getMe", "setMyCommands", "getUpdates"]
    commands = tg.calls("setMyCommands", TOKEN)[0].param("commands")
    assert [c["command"] for c in commands] == COMMAND_NAMES and all(c["description"] for c in commands)
    first = tg.calls("getUpdates", TOKEN)[0].params  # nothing saved yet: no offset; long poll for 50 s
    assert "offset" not in first and first["timeout"] == 50 and first["allowed_updates"] == ["message", "callback_query"]
    assert bridge.alive()


def test_owner_private_message_starts_one_claude_run(ct, tg, targets):
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg))
    mid = owner_says(tg, "hello **world**")
    (reply,) = wait_sends(bridge, tg)
    (run,) = wait_claude(ct, bridge)

    expected = ["-p", "--output-format", "json", "--strict-mcp-config", "--settings", str(ct.root / "claude-settings.json"),
                "--session-id", "<uuid>", "--model", "sonnet", "--allowedTools", "Read,Edit(./**),Bash(ls:*)",
                "--disallowedTools", ",".join(DENIED), "--append-system-prompt", "<system prompt>", "--verbose"]
    got = normalize_argv(run["args"])
    got[got.index("--append-system-prompt") + 1] = "<system prompt>"
    assert got == expected
    # the exact text, from tests/vectors/bridge_claude_args.json (generated from today's Python; nothing in it is dynamic)
    assert observed_args(ct, run["args"]) == golden_args("private")

    assert run["prompt"] == f"[message {mid}]\nhello **world**"  # on stdin, with the message's id
    assert Path(run["cwd"]).resolve() == workspace(ct).resolve()
    assert run["origin"] is None and "AMPI_ORIGIN" not in run["env_names"]  # private chat: no origin

    assert reply.params["chat_id"] == OWNER and reply.params["parse_mode"] == "HTML"
    assert reply.params["text"] == f"echo: [message {mid}]\nhello <b>world</b>"
    assert reply.params["link_preview_options"] == {"is_disabled": True}
    assert "message_thread_id" not in reply.params and "reply_markup" not in reply.params


def test_environment_of_the_run(ct, tg, targets):
    """R14: what must reach claude does, and neither the API-billing variables nor the bot token do."""
    env = bridge_env(ct)
    assert env["ANTHROPIC_API_KEY"] and env["ANTHROPIC_AUTH_TOKEN"] and env[TOKEN_ENV]  # (all set in the bridge's own)
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg), env)
    owner_says(tg, "env")
    wait_sends(bridge, tg)
    (run,) = wait_claude(ct, bridge)
    names = set(run["env_names"])
    assert not names & {"ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", TOKEN_ENV}
    assert {"AMPI_WATCHERS_SOCKET", "AMPI_TOOLS_SOCKET"} <= names
    assert run["home"] == env["HOME"] and run["path"] == env["PATH"]
    # (the watchers command finds the bridge through RUNTIME_DIRECTORY/watchers.sock: see test_bridge_watchers.py)


def test_the_bridge_passes_its_environment_to_claude_except_the_denied_names(ct, tg, targets):
    """The contract the harness itself relies on: claude gets the bridge's whole environment (HOME, PATH, any other name)
    minus the API-billing variables and the profiles' bot-token variables. That is how FAKE_CLAUDE_* (the fake's settings:
    mode, log, script) reach the fake claude in every bridge test.

    If a port allowlists the environment instead, this test fails on purpose, and the harness must then deliver the fake's
    settings another way: a per-test wrapper script named in `claude_command` (make_config(claude_command=[wrapper, ...])),
    which exports them itself. Then pin the allowlist here.
    """
    probe = "CONTRACT_PROBE_KEY"  # (ends in _KEY: fake claude lists such names in env_names, never their values)
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg), bridge_env(ct, FAKE_CLAUDE_MODE="error", **{probe: "x"}))
    owner_says(tg, "passthrough")
    reply = wait_sends(bridge, tg)[0]
    (run,) = wait_claude(ct, bridge)
    assert probe in run["env_names"]  # a name nobody asked for went through
    assert "API Error: overloaded" in reply.params["text"]  # FAKE_CLAUDE_MODE reached the fake claude
    assert not set(run["env_names"]) & {"ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", TOKEN_ENV}  # and the denied ones did not


def test_reactions_and_typing_while_the_run_works(ct, tg, targets):
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg))
    mid = owner_says(tg, "hi")
    wait_sends(bridge, tg)

    def reactions():
        return [c.param("reaction") for c in tg.calls("setMessageReaction", TOKEN) if c.params["message_id"] == mid]
    bridge.wait_for(lambda: len(reactions()) >= 2, 10, "the seen and done reactions")
    assert reactions() == [[{"type": "emoji", "emoji": "👀"}], [{"type": "emoji", "emoji": "👌"}]]
    typing = tg.calls("sendChatAction", TOKEN)
    assert typing and typing[0].params["chat_id"] == OWNER and typing[0].params["action"] == "typing"


def test_same_topic_resumes_its_session_and_a_new_topic_starts_another(ct, tg, targets):
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg))
    sequence = [("first", 0), ("second", 0), ("topic one", 777), ("topic two", 777), ("main again", 0)]
    for n, (text, thread) in enumerate(sequence, 1):
        mid = owner_says(tg, text, thread)
        wait_sends(bridge, tg, n)
        run = wait_claude(ct, bridge, n)[n - 1]
        assert run["prompt"].startswith(f"[message {mid}]\n{text}")
    flags = [session_of(r["args"]) for r in ct.claude_calls()]
    main, topic = flags[0][1], flags[2][1]
    assert main != topic
    assert flags == [("--session-id", main), ("--resume", main), ("--session-id", topic), ("--resume", topic),
                     ("--resume", main)]
    assert all(UUID_RE.fullmatch(s) for _, s in flags)
    replies = sends(tg)
    assert [r.params.get("message_thread_id") for r in replies] == [None, None, 777, 777, None]


@pytest.mark.parametrize("mode", ["missing"])
def test_no_conversation_found_retries_once_with_a_fresh_session(ct, tg, targets, mode):
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg), bridge_env(ct, FAKE_CLAUDE_MODE=mode))
    owner_says(tg, "one")
    wait_sends(bridge, tg, 1)
    mid = owner_says(tg, "two")
    replies = wait_sends(bridge, tg, 2)
    calls = wait_claude(ct, bridge, 3)
    assert len(ct.claude_calls()) == 3  # (one retry, not more)
    flags = [session_of(c["args"]) for c in calls]
    session = flags[0][1]
    assert flags == [("--session-id", session), ("--resume", session), ("--session-id", session)]
    assert replies[1].params["text"] == f"echo: [message {mid}]\ntwo"
    assert len(sends(tg)) == 2  # (the failed attempt is not shown)


def test_non_owner_and_unknown_group_get_no_answer_and_no_run(ct, tg, targets):
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg))
    tg.push_private(TOKEN, STRANGER, "let me in")
    tg.push_group(TOKEN, GROUP, STRANGER, "hello group")
    tg.push_group(TOKEN, GROUP, OWNER, "owner in a group that is not configured")
    mid = owner_says(tg, "real one")  # (the updates are handled in order: once this is answered, the others were seen)
    replies = wait_sends(bridge, tg)
    assert replies[0].params["text"] == f"echo: [message {mid}]\nreal one"
    assert [r["prompt"] for r in ct.claude_calls()] == [f"[message {mid}]\nreal one"]
    assert [c.params["chat_id"] for c in tg.calls("sendMessage", TOKEN)] == [OWNER]


def test_forwarded_message_runs_with_the_outside_origin(ct, tg, targets):
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg))
    mid = owner_says(tg, "look at this", forward_origin={"type": "hidden_user", "sender_user_name": "Someone", "date": 1700000000})
    wait_sends(bridge, tg)
    (run,) = wait_claude(ct, bridge)
    assert run["origin"] == "forwarded:private"
    assert run["prompt"] == (f"[message {mid}]\n[Forwarded from Someone, originally posted 2023-11-14 22:13 UTC]\n\n"
                             "look at this")
    assert value_after(run["args"], "--disallowedTools").split(",")[-1] == "Read(./inbox/mail/**)"


def test_group_message_runs_with_the_group_origin(ct, tg, targets):
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg, groups=True))
    tg.push_group(TOKEN, GROUP, OWNER, "note this down")
    (reply,) = wait_sends(bridge, tg, chat=GROUP)
    (run,) = wait_claude(ct, bridge)
    assert run["origin"] == "group:clip" and "AMPI_ORIGIN" in run["env_names"]
    assert session_of(run["args"])[0] == "--session-id"
    assert observed_args(ct, run["args"]) == golden_args("group")  # (the chat's title in the fake is "Group")
    assert reply.params["parse_mode"] == "HTML" and reply.params["text"].endswith("note this down")


# --- the shape of replies ---------------------------------------------------------------------------------------

def reference_split(text: str, budget: int = 3760) -> list[str]:
    """text.py's split for text whose lines are all shorter than the budget: whole lines, filled up to the budget."""
    chunks: list[list[str]] = [[]]
    size = 0
    for line in text.strip().split("\n"):
        extra = len(line) + (1 if chunks[-1] else 0)
        if chunks[-1] and size + extra > budget:
            chunks.append([])
            size, extra = 0, len(line)
        chunks[-1].append(line)
        size += extra
    return ["\n".join(c) for c in chunks]


def test_long_reply_is_split_at_line_breaks(ct, tg, targets):
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg))
    body = "\n".join(f"line {i:03d} " + "x" * 60 for i in range(120))
    mid = owner_says(tg, body)
    expected = reference_split(f"echo: [message {mid}]\n{body}")
    assert len(expected) == 3
    got = wait_sends(bridge, tg, len(expected))
    assert [c.params["text"] for c in got] == expected  # (no markup in it: HTML equals the text)
    assert all(c.params["parse_mode"] == "HTML" and len(c.params["text"]) <= 3800 for c in got)
    assert len(sends(tg)) == 3


def test_replies_are_rendered_as_the_vectors_say(ct, tg, targets):
    cases = json.loads((VECTORS / "text_render.json").read_text("utf-8"))["cases"]
    picked = []
    for case in cases:
        inp, out = case["input"], case["output"]
        text = inp.get("text", "")
        if (inp["fn"] == "markdown_to_html" and inp.get("links") is True and text and text == text.strip() and "\n" not in text
                and "\x00" not in text and not text.startswith("/") and not re.search(r"SEND_FILE|REACT|NO_REPLY|#k=", text) and out):
            picked.append((text, out))
    assert len(picked) >= 8, "the vector file has too few single-line markdown cases"
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg))
    for n, (text, html) in enumerate(picked[:12], 1):
        mid = owner_says(tg, text)
        got = wait_sends(bridge, tg, n)[n - 1]
        assert got.params["text"] == f"echo: [message {mid}]\n{html}", f"case {text!r}"
        assert got.params["parse_mode"] == "HTML"


def test_the_run_is_given_the_workspace_and_no_session_flag_twice(ct, tg, targets):
    """A guard on argv hygiene: exactly one of --session-id / --resume, each flag once."""
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg))
    owner_says(tg, "x")
    wait_sends(bridge, tg)
    (run,) = wait_claude(ct, bridge)
    flags = [a for a in run["args"] if a.startswith("--")]
    assert len(flags) == len(set(flags))
    assert ("--session-id" in flags) != ("--resume" in flags)
    assert set(value_after(run["args"], "--allowedTools").split(",")) == {"Read", "Edit(./**)", "Bash(ls:*)"}
    assert ALLOWED_TOOLS  # (the profile's own list, as config.toml gave it)
