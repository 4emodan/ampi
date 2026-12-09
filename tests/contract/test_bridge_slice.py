"""Bridge contract, the vertical slice (stage 2v, docs/rust/stage2-bridge.md S1, S2, S10): what the owner and claude can observe
of the bridge's own behaviour that the other test_bridge_*.py files do not pin.

    cancel signals        SIGTERM first, SIGKILL after 10 s, then runs.unregister (S2)
    restart message       what the owner is told about messages that waited in a batch when the bridge stopped
    poller supervision    any poller ending stops the whole bridge (and today's exit code)
    commands              the setMyCommands payload; the /start, /help and /cancel texts
    device-quiet notes    the owner's input held after Ampi acted on its phone, beyond the hold cases of test_bridge_approvals.py
    errors that name a Python exception class, reaching claude (the package installer socket)
    --check with a network error
    timers                typing every 4.5 s, the approvals relay every 3 s
    social mode           the --mcp-config of a social run

Cases that pin accidental Python behaviour are named test_quirk_*: a port may change them on purpose.
Not covered here (and why): a stalled package socket (the bridge waits 180 s for it), the 5 s limit on each restart message
(the fake Telegram API cannot hang a call), the protect list resent every 300 s, the transcript wait (60 s), the migrate delay
(20 s) and the watcher engine's timers (virtual-time tests of the Rust port, S10).
"""

from __future__ import annotations

import os
import signal
import socket
import time

import pytest
from contract.bridge_util import (ALLOWED_TOOLS, GROUP, OWNER, TOKEN, bridge_env, claude_signals, golden_args, make_config,
                                  observed_args, owner_says, process_gone, run_check, sends, start_bridge, tap, toml,
                                  value_after, wait_answer, wait_claude, wait_sends, write_script)
from contract.fakes.tools_socket import CLOSE, ToolsSocket

slow = pytest.mark.slow
SECOND_TOKEN = "654321:second-bot-token"

COMMANDS = [
    {"command": "new", "description": "Start a new conversation (new topic)"},
    {"command": "reset", "description": "Forget this conversation's context"},
    {"command": "cancel", "description": "Stop the current task"},
    {"command": "model", "description": "Show or set the model for this conversation"},
    {"command": "persona", "description": "Tone and character of my replies"},
    {"command": "topic", "description": "This topic: its role, its limits, its watchers"},
    {"command": "react", "description": "Emoji reactions on your messages here: on or off"},
    {"command": "protect", "description": "Answer here only when you tag me"},
    {"command": "status", "description": "Show this conversation's status"},
    {"command": "watchers", "description": "List watchers (automations)"},
    {"command": "info", "description": "Personal info (masked) and site permissions"},
    {"command": "dashboard", "description": "A one-time link to your settings page"},
    {"command": "watcher", "description": "One watcher: details, pause, resume, run, delete"},
    {"command": "social", "description": "Social mode here: read Instagram/Threads, no web, until /new"},
    {"command": "help", "description": "How to use this assistant"},
]

HELP_TEXT = (
    "Write to me like in any chat. Each topic is a separate conversation with its own memory of what was said.\n\n"
    "/new [title] – start a new conversation\n"
    "/reset – forget this conversation's context\n"
    "/cancel – stop the current task\n"
    "/model [name|default] – show or change the model here\n"
    "/persona – tone and character of my replies\n"
    "/protect – in this chat or topic I act only when you tag me (/protect chat: with all its topics; /protect off)\n"
    "/topic – this topic: my role here, what I may do here, which watchers write here\n"
    "/react – my emoji reactions on your messages here (/react off, /react on)\n"
    "/status – session info and usage\n"
    "/watchers – your watchers; /watcher NAME – details and buttons\n"
    "/info – your personal info (masked) and which sites may fill it\n"
    "/dashboard – a one-time link to your settings page (/dashboard off: sign out everywhere)\n"
    "/social – social mode for this conversation: I can read Instagram and Threads here, without web access, "
    "until /new\n\n"
    "You can send photos and files; I save them to my workspace and can read them."
)

RESTARTED = "⏹ I'm being restarted: your last message wasn't handled; please send it again."
HELD = ("⏸ Ignored: it was sent or arrived right after I acted on my own phone, where your Telegram is signed in, so it may not "
        "be from you. If it was you, send it again in {wait} s.")


def echo(mid: int, body: str) -> str:
    return f"echo: [message {mid}]\n{body}"


def group_config(ct, tg, seconds: int, **kw):
    """The group "clip" (chat GROUP) with a batch window of its own: what the owner posts there waits `seconds` for more."""
    block = f'\n[[profiles.groups]]\nchat_id = {GROUP}\nname = "clip"\nbatch_seconds = {seconds}\nfresh_session = true'
    return make_config(ct, tg, profile=block, **kw)


def two_profiles(ct, tg):
    """config.toml with a second profile "second" (its token in $SECOND_BOT_TOKEN, the same owner)."""
    path = make_config(ct, tg)
    path.write_text(path.read_text() + "\n".join([
        "", "[[profiles]]", 'name = "second"', 'bot_token_env = "SECOND_BOT_TOKEN"', f"owner_ids = {toml([OWNER])}",
        f"workspace = {toml(ct.root / 'workspace2')}", ""]))
    return path


# --- cancel signals (S2) ---------------------------------------------------------------------------------------------

def unregister_probe(tools_sock) -> list[bool]:
    """Answers runs.unregister and records, for each, whether the run's process was already gone when it was asked."""
    gone: list[bool] = []

    def unregister(request, seen):
        gone.append(process_gone(request["pid"]))
        return {"ok": True}
    tools_sock.on("runs.unregister", unregister)
    return gone


@pytest.mark.parametrize("how", ["cancel", "timeout", "bridge sigterm"])
def test_every_way_of_stopping_a_run_sends_sigterm_first_and_unregisters_it_after_it_is_gone(ct, tg, tools_sock, targets, how):
    gone = unregister_probe(tools_sock)
    config = make_config(ct, tg, approvals=True, run_timeout=2 if how == "timeout" else None)
    bridge = start_bridge(ct, targets, tg, config, bridge_env(ct, FAKE_CLAUDE_MODE="term"))
    owner_says(tg, "a long task")
    (pid,) = bridge.wait_for(lambda: ct.claude_started(), 15, "claude to start")
    if how == "cancel":
        owner_says(tg, "/cancel")
        assert wait_sends(bridge, tg)[0].params["text"] == "⏹ Stopped."
    elif how == "timeout":
        assert wait_sends(bridge, tg, timeout=20)[0].params["text"] == "⚠️ stopped after 2 s"
    else:
        assert bridge.stop(timeout=20) == 0
    seen = tools_sock.wait_request("runs.unregister", timeout=15)
    assert seen.request == {"cmd": "runs.unregister", "pid": pid} and seen.pid == bridge.pid
    assert claude_signals(ct) == [{"signal": "TERM", "pid": pid}]  # (SIGTERM, and no SIGKILL: it left at once)
    assert process_gone(pid) and gone == [True]  # (unregistered after the process was gone, not before)
    assert how == "bridge sigterm" or bridge.alive()


@slow
def test_a_claude_that_ignores_sigterm_is_killed_after_ten_seconds_and_unregistered_after_that(ct, tg, tools_sock, targets):
    gone = unregister_probe(tools_sock)
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg, approvals=True), bridge_env(ct, FAKE_CLAUDE_MODE="stubborn"))
    owner_says(tg, "stuck")
    (pid,) = bridge.wait_for(lambda: ct.claude_started(), 15, "claude to start")
    wait_claude(ct, bridge)
    began = time.monotonic()
    owner_says(tg, "/cancel")
    bridge.wait_for(lambda: claude_signals(ct), 15, "claude to get SIGTERM")
    assert not process_gone(pid)  # (it ignores SIGTERM; the bridge is giving it time)
    assert tools_sock.seen("runs.unregister") == []  # (and has not unregistered it yet)
    (reply,) = wait_sends(bridge, tg, timeout=40)
    assert reply.params["text"] == "⏹ Stopped."
    assert reply.at - began >= 9.9  # SIGTERM, then 10 s of patience, then SIGKILL (a lower bound only)
    assert process_gone(pid)
    seen = tools_sock.wait_request("runs.unregister", timeout=15)
    assert seen.request == {"cmd": "runs.unregister", "pid": pid} and gone == [True]
    assert claude_signals(ct) == [{"signal": "TERM", "pid": pid}]  # (SIGKILL is not a signal it can see: one line only)


def test_quirk_stopping_the_bridge_while_a_run_works_tells_the_owner_it_was_stopped(ct, tg, targets):
    """The cancellation that ends the run at shutdown is the same one /cancel uses, so the owner gets the same message.
    (A port may say nothing at shutdown, or the restart message.)"""
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg), bridge_env(ct, FAKE_CLAUDE_MODE="term"))
    owner_says(tg, "a long task")
    (pid,) = bridge.wait_for(lambda: ct.claude_started(), 15, "claude to start")
    assert bridge.stop(timeout=20) == 0
    assert process_gone(pid)
    assert [c.params["text"] for c in sends(tg)] == ["⏹ Stopped."]


def test_sigint_ends_the_bridge_like_sigterm(ct, tg, targets):
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg), bridge_env(ct, FAKE_CLAUDE_MODE="term"))
    owner_says(tg, "a long task")
    (pid,) = bridge.wait_for(lambda: ct.claude_started(), 15, "claude to start")
    bridge.popen.send_signal(signal.SIGINT)
    assert bridge.wait_exit(20) == 0
    assert process_gone(pid) and claude_signals(ct) == [{"signal": "TERM", "pid": pid}]


# --- the restart message for batches that wait ----------------------------------------------------------------------------

def test_a_batch_that_waits_when_the_bridge_stops_is_announced_once_per_conversation(ct, tg, targets):
    bridge = start_bridge(ct, targets, tg, group_config(ct, tg, 60))
    tg.push_group(TOKEN, GROUP, OWNER, "first note")
    tg.push_group(TOKEN, GROUP, OWNER, "second note")
    tg.push_group(TOKEN, GROUP, OWNER, "a note in a topic", thread_id=9)
    mid = owner_says(tg, "ping")  # (updates are handled in order: once this is answered, the group's messages were queued)
    assert wait_sends(bridge, tg)[0].params["text"] == echo(mid, "ping")
    assert sends(tg, GROUP) == []  # (nothing is said while they wait)
    assert bridge.stop(timeout=20) == 0
    told = sorted(sends(tg, GROUP), key=lambda c: c.params.get("message_thread_id", 0))
    assert [c.params["text"] for c in told] == [RESTARTED, RESTARTED]  # (one per conversation, not per message)
    assert [c.params.get("message_thread_id") for c in told] == [None, 9]
    assert all("parse_mode" not in c.params for c in told)
    assert len(sends(tg)) == 1 and [r["prompt"] for r in ct.claude_calls()] == [f"[message {mid}]\nping"]  # (the group's notes never ran)


def test_a_protected_chat_batch_for_ampi_is_announced_to_the_owner(ct, tg, targets):
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg))
    owner_says(tg, "/protect")
    assert wait_sends(bridge, tg)[0].params["text"].startswith("Protected: in this chat (not its topics) I act only on messages that tag @fake_bot")
    owner_says(tg, "@fake_bot look at this", entities=[{"type": "mention", "offset": 0, "length": 9}])  # (waits 3 s for more)
    owner_says(tg, "/status")  # (commands are answered at once: after this the tagged message is queued)
    assert wait_sends(bridge, tg, 2)[1].params["text"].startswith("Profile: main\n")
    assert bridge.stop(timeout=20) == 0
    assert [c.params["text"] for c in sends(tg)][2:] == [RESTARTED]
    assert ct.claude_calls() == []


def test_a_protected_chat_batch_that_is_not_for_ampi_is_not_announced(ct, tg, targets):
    """A forward alone, with no tag, waits like the rest but is not for Ampi: dropping it says nothing."""
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg))
    owner_says(tg, "/protect")
    wait_sends(bridge, tg)
    owner_says(tg, "someone's words", forward_origin={"type": "hidden_user", "sender_user_name": "Someone", "date": 1700000000})
    owner_says(tg, "/status")
    wait_sends(bridge, tg, 2)
    assert bridge.stop(timeout=20) == 0
    assert len(sends(tg)) == 2 and ct.claude_calls() == []


def test_nothing_is_announced_when_no_batch_waits(ct, tg, targets):
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg, groups=True))  # (batch_seconds = 0)
    tg.push_group(TOKEN, GROUP, OWNER, "note this down")
    wait_sends(bridge, tg, chat=GROUP)
    assert bridge.stop(timeout=20) == 0
    assert len(sends(tg, GROUP)) == 1 and len(sends(tg)) == 0


def test_cancel_drops_the_messages_that_wait_and_says_how_many(ct, tg, targets):
    bridge = start_bridge(ct, targets, tg, group_config(ct, tg, 60))
    tg.push_group(TOKEN, GROUP, OWNER, "one")
    tg.push_group(TOKEN, GROUP, OWNER, "two")
    tg.push_group(TOKEN, GROUP, OWNER, "/cancel")
    (reply,) = wait_sends(bridge, tg, chat=GROUP)
    assert reply.params["text"] == "⏹ Dropped 2 message(s) that were waiting." and "parse_mode" not in reply.params
    assert ct.claude_calls() == []
    assert bridge.stop(timeout=20) == 0
    assert len(sends(tg, GROUP)) == 1  # (nothing waits any more: no restart message)


# --- poller supervision ---------------------------------------------------------------------------------------------

def test_quirk_a_poller_that_ends_stops_the_bridge_and_the_exit_code_is_0(ct, tg, targets):
    """main.py: the bridge runs until any poller ends, then shuts down. A getMe that Telegram refuses ends that profile's
    poller at start. The exit code is 0, so systemd's Restart=on-failure does not restart it: a bug, decided (stage 2, Q3) to be
    fixed in both languages after the switch, not before. When it is fixed, this test changes to expect a non-zero code."""
    tg.fail_400("getMe", "Unauthorized", token=TOKEN)
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg), wait=False)
    assert bridge.wait_exit(20) == 0
    assert tg.calls("getUpdates", TOKEN) == [] and tg.calls("setMyCommands", TOKEN) == []
    assert ct.claude_calls() == []


def test_a_poller_that_ends_stops_the_other_profiles_too(ct, tg, targets):
    tg.fail_400("getMe", "Unauthorized", token=SECOND_TOKEN)
    bridge = start_bridge(ct, targets, tg, two_profiles(ct, tg), bridge_env(ct, SECOND_BOT_TOKEN=SECOND_TOKEN), wait=False)
    bridge.wait_exit(20)  # (the first profile's bot was fine; the process still ends)
    assert not bridge.alive() and tg.calls("getMe", SECOND_TOKEN)


# --- the command list and the owner's commands -----------------------------------------------------------------------------

def test_set_my_commands_sends_exactly_this_list_and_nothing_else(ct, tg, targets):
    start_bridge(ct, targets, tg, make_config(ct, tg))
    (call,) = tg.calls("setMyCommands", TOKEN)
    assert call.params.keys() == {"commands"} and call.param("commands") == COMMANDS


def test_a_setmycommands_that_telegram_refuses_does_not_stop_the_bridge(ct, tg, targets):
    tg.fail_400("setMyCommands", "Bad Request: wrong commands", token=TOKEN)
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg))
    mid = owner_says(tg, "still here")
    assert wait_sends(bridge, tg)[0].params["text"] == echo(mid, "still here")


@pytest.mark.parametrize("text", ["/start", "/help", "/HELP", "/help@fake_bot", "/start more words"])
@pytest.mark.parametrize("thread", [0, 777])
def test_start_and_help_answer_with_the_help_text(ct, tg, targets, text, thread):
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg))
    owner_says(tg, text, thread)
    (reply,) = wait_sends(bridge, tg)
    assert reply.params["text"] == HELP_TEXT and "parse_mode" not in reply.params
    assert reply.params.get("message_thread_id") == (thread or None)
    assert ct.claude_calls() == []


def test_a_command_for_another_bot_is_ignored_and_an_unknown_one_goes_to_claude(ct, tg, targets):
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg))
    owner_says(tg, "/help@some_other_bot")
    mid = owner_says(tg, "/nosuchcommand now")
    (reply,) = wait_sends(bridge, tg)
    (run,) = wait_claude(ct, bridge)
    assert run["prompt"] == f"/nosuchcommand now\n[message {mid}]"  # (quirk: the id follows a slash text, it does not lead)
    assert reply.params["text"] == f"echo: /nosuchcommand now\n[message {mid}]"  # (so no help text was sent for the first)


@pytest.mark.parametrize("thread", [0, 777])
def test_cancel_with_nothing_running_says_so(ct, tg, targets, thread):
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg))
    owner_says(tg, "/cancel", thread)
    (reply,) = wait_sends(bridge, tg)
    assert reply.params["text"] == "Nothing is running here." and "parse_mode" not in reply.params
    assert reply.params.get("message_thread_id") == (thread or None)


# --- device-quiet: the owner's input held after Ampi acted on its own phone ----------------------------------------------

def quiet(since, last_ago=None, configured=True) -> dict:
    return {"ok": True, "configured": configured, "since": since, "last": None if last_ago is None else time.time() - last_ago}


@pytest.mark.parametrize("since, last_ago, configured, extra, wait", [
    (5.0, 5, True, {}, 16),  # an action five seconds ago: sixteen to go
    (19.5, None, True, {}, 1),  # (the rest of the twenty seconds, rounded down, plus one)
    (20.0, None, True, {}, None),  # twenty seconds is enough
    (100.0, 10, True, {}, 1),  # written within 20 s after the last action (by its date, not its arrival): held
    (100.0, 60, True, {}, None),  # written long after it
    (100.0, 0, True, {"date": "old"}, None),  # written more than 5 s before it (a backlog): let through
    (100.0, None, True, {"is_from_offline": True}, 1),  # queued while offline, a phone is set up
    (100.0, None, False, {"is_from_offline": True}, None),  # ... and none is
], ids=["5 s ago", "19.5 s ago", "20 s ago", "written near the action", "written long after", "written before it",
        "offline with a phone", "offline without one"])
def test_owner_message_is_held_or_let_through_by_what_device_quiet_says(ct, tg, tools_sock, targets, since, last_ago, configured,
                                                                          extra, wait):
    tools_sock.on("device.quiet", quiet(since, last_ago, configured))
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg, approvals=True))
    extra = {k: (int(time.time()) - 100 if v == "old" else v) for k, v in extra.items()}
    mid = owner_says(tg, "hello", **extra)
    (reply,) = wait_sends(bridge, tg)
    if wait is None:
        assert reply.params["text"] == echo(mid, "hello")
    else:
        assert reply.params["text"] == HELD.format(wait=wait) and "parse_mode" not in reply.params
        assert ct.claude_calls() == []


def test_without_an_answer_and_without_a_known_phone_the_owner_is_not_held(ct, tg, tools_sock, targets):
    tools_sock.on("device.quiet", CLOSE)  # (the daemon was never able to say that a phone is set up)
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg, approvals=True))
    mid = owner_says(tg, "hello")
    assert wait_sends(bridge, tg)[0].params["text"] == echo(mid, "hello")


def test_cancel_with_a_bot_name_gets_through_the_hold(ct, tg, tools_sock, targets):
    tools_sock.on("device.quiet", quiet(5.0, 5))
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg, approvals=True))
    owner_says(tg, "/cancel@fake_bot")
    assert wait_sends(bridge, tg)[0].params["text"] == "Nothing is running here."


def test_a_held_button_is_answered_with_the_note_and_a_reject_goes_through(ct, tg, tools_sock, targets):
    item = {"id": 7, "nonce": "n0nce7a1", "summary": "Send a mail to anna@example.com: lunch?", "reason": "the owner asked"}
    queue = [item]
    tools_sock.on("approvals.pending", lambda req, seen: {"ok": True, "items": list(queue), "notices": []})
    tools_sock.on("approvals.decide", lambda req, seen: queue.clear() or {"ok": True, "status": "rejected", "text": ""})
    tools_sock.on("device.quiet", quiet(5.0, 5))
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg, approvals=True))
    shown = bridge.wait_for(lambda: [c for c in tg.calls("sendMessage", TOKEN) if c.params.get("reply_markup")], 10, "the request")[0]
    mid = shown.result["message_id"]
    held = wait_answer(bridge, tg, tap(tg, mid, "ap:7:n0nce7a1:y"))
    assert held.params["text"] == HELD.format(wait=16)  # (the same note, in the button's popup)
    assert tools_sock.seen("approvals.decide") == []
    assert wait_answer(bridge, tg, tap(tg, mid, "ap:7:n0nce7a1:n")).params["text"] == "Rejected"  # (it only ever stops something)
    assert tools_sock.wait_request("approvals.decide").request["approve"] is False


def test_quirk_a_held_permission_reject_is_held_too(ct, tg, tools_sock, targets):
    """Only ap: rejects get through the hold; a pm: button (a permission request of a run) is held whatever it says."""
    state = {"reply": quiet(None)}
    tools_sock.on("device.quiet", lambda req, seen: state["reply"])
    write_script(ct, [{"socket": "AMPI_PERMISSION_SOCKET", "send": {"cmd": "permission", "run": "$AMPI_RUN", "tool": "Bash",
                                                                     "input": {"command": "ls -la"}}}])
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg, approvals=True, ask_permissions=True), bridge_env(ct, script=True))
    owner_says(tg, "run something")
    shown = bridge.wait_for(lambda: [c for c in tg.calls("sendMessage", TOKEN) if c.params.get("reply_markup")], 10, "the request")[0]
    reject = shown.param("reply_markup")["inline_keyboard"][0][1]["callback_data"]
    state["reply"] = quiet(5.0, 5)
    mid = shown.result["message_id"]
    assert wait_answer(bridge, tg, tap(tg, mid, reject)).params["text"] == HELD.format(wait=16)
    state["reply"] = quiet(None)
    assert wait_answer(bridge, tg, tap(tg, mid, reject)).params["text"] == "Rejected"  # (the first tap changed nothing)


# --- errors built from Python exception class names, as claude sees them --------------------------------------------------

def package_request(ct, tg, targets, packages=("vim",)):
    """A run asks the permission socket to install packages; returns (bridge, the answer the run got)."""
    write_script(ct, [{"socket": "AMPI_PERMISSION_SOCKET", "send": {"cmd": "packages", "run": "$AMPI_RUN",
                                                                     "packages": list(packages), "reason": "to read a file"}}])
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg, ask_permissions=True), bridge_env(ct, script=True))
    owner_says(tg, "install it")
    (run,) = wait_claude(ct, bridge)
    return bridge, run["script"][0]["reply"]


UNREACHABLE = "The package installer isn't reachable (service at {path} {what}); ask the owner to check ampi-pkg."


def test_a_missing_package_socket_is_reported_with_the_exception_class_name(ct, tg, targets):
    """S10: the Rust client maps io::ErrorKind to the Python class names, so claude is told the same words."""
    _, reply = package_request(ct, tg, targets)
    assert reply == {"ok": False, "text": UNREACHABLE.format(path=ct.root / "pkg.sock", what="is not reachable (FileNotFoundError)")}


def test_a_package_socket_that_refuses_is_reported_with_the_exception_class_name(ct, tg, targets):
    with socket.socket(socket.AF_UNIX) as s:
        s.bind(str(ct.root / "pkg.sock"))  # (a socket file nobody listens at)
        _, reply = package_request(ct, tg, targets)
    assert reply == {"ok": False, "text": UNREACHABLE.format(path=ct.root / "pkg.sock", what="is not reachable (ConnectionRefusedError)")}


@pytest.mark.skipif(getattr(os, "getuid", lambda: 1)() == 0, reason="root can connect to any socket")
def test_a_package_socket_the_bridge_may_not_open_is_reported_with_the_exception_class_name(ct, tg, targets):
    fake = ToolsSocket(ct.root / "pkg.sock").start()
    try:
        os.chmod(fake.path, 0)
        _, reply = package_request(ct, tg, targets)
    finally:
        fake.stop()
    assert reply == {"ok": False, "text": UNREACHABLE.format(path=ct.root / "pkg.sock", what="is not reachable (PermissionError)")}


def test_a_package_socket_that_hangs_up_is_a_broken_reply(ct, tg, targets):
    fake = ToolsSocket(ct.root / "pkg.sock").start()
    try:
        fake.on("plan", CLOSE)
        _, reply = package_request(ct, tg, targets)
    finally:
        fake.stop()
    assert reply == {"ok": False, "text": UNREACHABLE.format(path=ct.root / "pkg.sock", what="sent a broken reply")}


def test_the_plan_request_and_what_apt_says_about_it(ct, tg, targets):
    fake = ToolsSocket(ct.root / "pkg.sock").start()
    try:
        fake.on("plan", {"ok": False, "error": "E: Unable to locate package nosuch"})
        bridge, reply = package_request(ct, tg, targets, ("nosuch", "vim"))
        assert reply == {"ok": False, "text": "apt can't install that: E: Unable to locate package nosuch"}
        plan = fake.wait_request("plan")
        assert plan.request == {"cmd": "plan", "packages": ["nosuch", "vim"]} and plan.pid == bridge.pid
    finally:
        fake.stop()


def test_nothing_new_to_install_needs_no_question(ct, tg, targets):
    fake = ToolsSocket(ct.root / "pkg.sock").start()
    try:
        fake.on("plan", {"ok": True, "new": []})
        _, reply = package_request(ct, tg, targets)
    finally:
        fake.stop()
    assert reply == {"ok": True, "text": "Already installed; nothing to do."}
    assert not [c for c in tg.calls("sendMessage", TOKEN) if c.params.get("reply_markup")]  # (the owner was not asked)


# --- --check with a network error --------------------------------------------------------------------------------------------

@slow
def test_check_with_a_network_error_names_it_and_never_shows_the_token(ct, tg, targets):
    """Only the prefix is pinned: what follows `network error: ` is the HTTP library's own text. The five attempts take about
    30 s (2, 4, 8 and 16 s between them)."""
    tg.drop_connection("getMe", times=5)
    proc = run_check(ct, targets, make_config(ct, tg))
    assert proc.wait_exit(120) == 1
    out = proc.stdout_text()
    assert "profile main: Telegram error: getMe: network error: " in out and out.strip().endswith("FAILED")
    assert len(tg.calls("getMe", TOKEN)) == 5
    assert TOKEN not in out + proc.stderr_text()


# --- timers ----------------------------------------------------------------------------------------------------------------------

@slow
def test_typing_is_repeated_every_four_and_a_half_seconds_while_a_run_works(ct, tg, targets):
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg), bridge_env(ct, FAKE_CLAUDE_MODE="sleep"))
    owner_says(tg, "a long task")
    typing = bridge.wait_for(lambda: (c := tg.calls("sendChatAction", TOKEN)) and len(c) >= 3 and c, 30, "three typing actions")
    assert all(c.params["chat_id"] == OWNER and c.params["action"] == "typing" for c in typing[:3])
    gaps = [b.at - a.at for a, b in zip(typing, typing[1:3])]
    assert all(4.0 <= g <= 6.5 for g in gaps), gaps  # (4.5 s, and how much longer a loaded machine takes is not pinned)
    owner_says(tg, "/cancel")
    wait_sends(bridge, tg)
    count = len(tg.calls("sendChatAction", TOKEN))
    time.sleep(5.5)  # (a negative check: the next one would have been due by now)
    assert len(tg.calls("sendChatAction", TOKEN)) <= count + 1  # (at most one that was already on its way)


@slow
def test_the_approvals_relay_asks_the_tools_every_three_seconds(ct, tg, tools_sock, targets):
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg, approvals=True))
    third = tools_sock.wait_request("approvals.pending", nth=3, timeout=20)
    first, second = tools_sock.seen("approvals.pending")[:2]
    assert all(2.5 <= b.at - a.at <= 5.0 for a, b in ((first, second), (second, third)))
    assert bridge.alive()


# --- social mode ---------------------------------------------------------------------------------------------------------------

SOCIAL_ON = ("Social mode is on for this conversation: I can read Instagram and Threads here (feeds, profiles, posts, comments), "
             "but no web pages, and whatever I ask to do from here comes to you as a ⚠ request. It stays on until /new (or /reset).")


def social_config(ct, tg):
    config = make_config(ct, tg)
    config.write_text(config.read_text().replace(toml(ALLOWED_TOOLS), toml(["Read", "Bash(instagram:*)", "Bash(threads:*)"])))
    return config


def test_a_social_run_gets_only_the_social_mcp_server(ct, tg, targets):
    bridge = start_bridge(ct, targets, tg, social_config(ct, tg))
    owner_says(tg, "/social")
    assert wait_sends(bridge, tg)[0].params["text"] == SOCIAL_ON
    owner_says(tg, "show my feed")
    wait_sends(bridge, tg, 2)
    (run,) = wait_claude(ct, bridge)
    golden = golden_args("social")
    got = observed_args(ct, run["args"])
    assert got == {k: golden[k] for k in got}  # the exact system prompt, the --mcp-config of the `social` server (its interpreter,
    # the bridge's two socket paths normalised) and no permission tool
    assert value_after(run["args"], "--allowedTools") == ",".join(golden["allowed_tools"])
    assert value_after(run["args"], "--disallowedTools").split(",")[-len(golden["disallowed_tools"]):] == golden["disallowed_tools"]
    assert value_after(run["args"], "--tools") == "" and value_after(run["args"], "--setting-sources") == ""
    assert "--verbose" not in run["args"]  # (the profile's extra arguments are not passed on)
    assert run["origin"] == golden["origin"] == "forwarded:social"
    assert set(golden["extra_env"]) <= {"CLAUDE_CODE_DISABLE_AUTO_MEMORY", "MCP_CONNECTION_NONBLOCKING"}
    assert "CLAUDE_CODE_DISABLE_AUTO_MEMORY" in run["env_names"]
    assert run["prompt"] == "show my feed"  # (no message id: reactions are off in social mode)


def test_social_mode_without_a_tool_rule_runs_nothing_and_says_why(ct, tg, targets):
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg))  # (allowed_tools has no Bash(instagram:*) or Bash(threads:*))
    owner_says(tg, "/social")
    wait_sends(bridge, tg)
    owner_says(tg, "show my feed")
    reply = wait_sends(bridge, tg, 2)[1]
    assert reply.params["text"] == ("Social mode has no tools here: allowed_tools in config.toml needs the rule "
                                    "\"Bash(instagram:*)\" and/or \"Bash(threads:*)\", written exactly like that. Nothing was run; "
                                    "/reset leaves social mode.")
    assert "parse_mode" not in reply.params and ct.claude_calls() == []
