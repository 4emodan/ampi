"""Bridge contract with [tools] approvals = true: run registration, the approvals relay and the device-quiet hold.

The tools daemon is the fake socket (tests/contract/fakes/tools_socket.py); the bridge is its client.
"""

from __future__ import annotations

import os
import re
import threading
import time

import pytest
from contract.harness import wait_until
from contract.bridge_util import (OWNER, PROFILE, STRANGER, TOKEN, bridge_env, make_config, owner_says, sends, start_bridge,
                                  tap, wait_answer, wait_claude, wait_sends)
from contract.fakes.tools_socket import CLOSE, HANG

slow = pytest.mark.slow
SCOPE = "topic:main/private/0"


# --- runs.register / runs.unregister -----------------------------------------------------------------------------

def test_runs_are_registered_before_claude_reads_its_prompt_and_unregistered_after(ct, tg, tools_sock, targets):
    alive: list[bool] = []
    started_when_asked: list[bool] = []
    held, release = threading.Event(), threading.Event()

    def register(request, seen):
        alive.append(os.path.exists(f"/proc/{request['pid']}"))  # (the registered pid is a live process)
        # claude has started (it logs that before it reads stdin); hold the answer until the test lets it go
        started_when_asked.append(wait_until(lambda: request["pid"] in ct.claude_started(), 10, "claude to start") is True)
        held.set()
        release.wait(15)
        return {"ok": True}
    tools_sock.on("runs.register", register)
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg, approvals=True))
    owner_says(tg, "hello")
    assert held.wait(15), "the bridge never registered the run"
    time.sleep(0.3)  # (a negative check: claude must not have been given its prompt while registration is unanswered)
    assert ct.claude_calls() == [], "claude read its prompt before the registration was answered"
    release.set()
    wait_sends(bridge, tg)
    (run,) = wait_claude(ct, bridge)
    assert run["prompt"].endswith("hello")
    reg = tools_sock.wait_request("runs.register")
    unreg = tools_sock.wait_request("runs.unregister")
    assert reg.request == {"cmd": "runs.register", "pid": run["pid"], "origin": "private", "topic": SCOPE}
    assert unreg.request == {"cmd": "runs.unregister", "pid": run["pid"]}
    assert reg.pid == unreg.pid == bridge.pid  # the bridge itself speaks, not the run
    assert alive == [True]
    assert started_when_asked == [True]
    order = [s.cmd for s in tools_sock.seen() if s.cmd in ("runs.register", "runs.unregister")]
    assert order == ["runs.register", "runs.unregister"]


def test_origin_of_the_run_is_what_is_registered(ct, tg, tools_sock, targets):
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg, approvals=True))
    owner_says(tg, "from elsewhere", forward_origin={"type": "hidden_user", "sender_user_name": "X", "date": 1700000000})
    wait_sends(bridge, tg)
    (run,) = wait_claude(ct, bridge)
    assert tools_sock.wait_request("runs.register").request["origin"] == "forwarded:private" == run["origin"]


def test_no_registration_without_approvals(ct, tg, tools_sock, targets):
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg, approvals=False))
    owner_says(tg, "hello")
    wait_sends(bridge, tg)
    assert not [s for s in tools_sock.seen() if s.cmd and s.cmd.startswith(("runs.", "approvals.", "topic.", "device."))]


def test_a_topic_with_limits_of_its_own_runs_nothing_when_registration_fails(ct, tg, tools_sock, targets):
    tools_sock.on("topic.get", {"ok": True, "restricted": True, "limited": True})
    tools_sock.on("runs.register", {"ok": False, "error": "no"})
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg, approvals=True))
    owner_says(tg, "hello")
    (reply,) = wait_sends(bridge, tg)
    assert reply.params["text"] == ("⚠️ the tools service isn't reachable, and this topic has limits of its own: nothing was "
                                    "run. Try again in a minute.")
    assert "parse_mode" not in reply.params
    assert ct.claude_calls() == []  # claude never got its prompt
    assert tools_sock.wait_request("runs.unregister")


def test_topic_get_is_asked_for_every_message(ct, tg, tools_sock, targets):
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg, approvals=True))
    owner_says(tg, "hello")
    wait_sends(bridge, tg)
    req = tools_sock.wait_request("topic.get")
    assert req.request["scope"] == SCOPE and req.pid == bridge.pid


# --- the approvals relay -------------------------------------------------------------------------------------------

class Pending:
    """The daemon's queue as the relay sees it: approvals.pending lists items until one is decided."""

    def __init__(self, tools_sock, *items: dict):
        self.items = list(items)
        self.decisions: list[dict] = []
        tools_sock.on("approvals.pending", lambda req, seen: {"ok": True, "items": list(self.items), "notices": []})
        tools_sock.on("approvals.decide", self.decide)
        self.reply = {"ok": True, "status": "done", "text": "Mail sent."}

    def decide(self, request, seen):
        self.decisions.append(request)
        self.items = [i for i in self.items if i["id"] != request["id"]]
        return self.reply


def approval_item(id: int = 7, nonce: str = "n0nce7a1", **extra) -> dict:
    return {"id": id, "nonce": nonce, "summary": "Send a mail to anna@example.com: lunch?", "reason": "the owner asked",
            **extra}


def request_messages(tg):
    return [c for c in tg.calls("sendMessage", TOKEN) if c.params.get("reply_markup")]


def test_a_pending_request_is_shown_with_buttons_and_answered_by_a_tap(ct, tg, tools_sock, targets):
    queue = Pending(tools_sock, approval_item())
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg, approvals=True))
    shown = bridge.wait_for(lambda: request_messages(tg), 10, "the approval request message")[0]
    assert shown.params["chat_id"] == OWNER and "parse_mode" not in shown.params and "message_thread_id" not in shown.params
    text = shown.params["text"]
    assert text == ("🔐 Approve? (request #7)\n\nSend a mail to anna@example.com: lunch?\n\n"
                    "The assistant says why: the owner asked")
    assert shown.param("reply_markup") == {"inline_keyboard": [[
        {"text": "✅ Approve", "callback_data": "ap:7:n0nce7a1:y"}, {"text": "❌ Reject", "callback_data": "ap:7:n0nce7a1:n"}]]}
    assert re.fullmatch(r"ap:\d+:\w+:\w+", shown.param("reply_markup")["inline_keyboard"][0][0]["callback_data"])
    message_id = shown.result["message_id"]
    notified = tools_sock.wait_request("approvals.notified")  # the daemon learns which message holds the buttons
    assert notified.request == {"cmd": "approvals.notified", "id": 7, "message_id": message_id}
    assert notified.pid == bridge.pid

    cq = tap(tg, message_id, "ap:7:n0nce7a1:y", text=text)
    answer = wait_answer(bridge, tg, cq)
    assert answer.params["text"] == "Working on it…"
    decide = tools_sock.wait_request("approvals.decide")
    assert decide.request == {"cmd": "approvals.decide", "id": 7, "approve": True, "nonce": "n0nce7a1",
                              "message_id": message_id, "always": False}
    assert decide.pid == bridge.pid
    edit = tg.wait_call("editMessageText", TOKEN)
    assert edit.params["chat_id"] == OWNER and edit.params["message_id"] == message_id
    assert edit.params["text"] == f"{text}\n\n✅ Done (request #7)\nMail sent."
    assert len(request_messages(tg)) == 1  # (shown once, although the relay asks every 3 s)


CARD = {"who": "you, in the Ampi hub", "what": "Change permissions", "details": "turn <everything> on & more\nsecond line",
        "level": "high", "risks": ["it <changes> things", "Approve only if you asked"]}
CARD_HTML = ("🔐 <b>Approval needed</b> · #7\n\n<b>Who:</b> you, in the Ampi hub\n<b>Wants:</b> Change permissions\n"
             "<blockquote>turn &lt;everything&gt; on &amp; more\nsecond line</blockquote>\n<b>Risk:</b> 🔴 high\n"
             "• it &lt;changes&gt; things\n• Approve only if you asked\n\n<b>Reason given by the AI:</b> the owner asked")
PLAIN_TEXT = ("🔐 Approve? (request #7)\n\nSend a mail to anna@example.com: lunch?\n\n"
              "The assistant says why: the owner asked")
BUTTONS = {"inline_keyboard": [[{"text": "✅ Approve", "callback_data": "ap:7:n0nce7a1:y"},
                                {"text": "❌ Reject", "callback_data": "ap:7:n0nce7a1:n"}]]}


def test_a_request_with_a_card_is_shown_as_html_in_its_topic(ct, tg, tools_sock, targets):
    Pending(tools_sock, approval_item(card=CARD, where=[PROFILE, 77]))
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg, approvals=True))
    shown = bridge.wait_for(lambda: request_messages(tg), 10, "the approval request message")[0]
    assert shown.params["parse_mode"] == "HTML"
    assert shown.params["text"] == CARD_HTML
    assert shown.params["message_thread_id"] == 77 and shown.params["chat_id"] == OWNER
    assert shown.param("reply_markup") == BUTTONS
    notified = tools_sock.wait_request("approvals.notified")
    assert notified.request == {"cmd": "approvals.notified", "id": 7, "message_id": shown.result["message_id"]}
    assert len(request_messages(tg)) == 1


def test_a_request_for_another_profiles_topic_goes_to_the_main_chat(ct, tg, tools_sock, targets):
    Pending(tools_sock, approval_item(card=CARD, where=["someone-else", 77]))
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg, approvals=True))
    shown = bridge.wait_for(lambda: request_messages(tg), 10, "the approval request message")[0]
    assert "message_thread_id" not in shown.params and shown.params["parse_mode"] == "HTML"


def test_a_card_refused_by_telegram_is_sent_again_as_plain_text_in_the_same_topic(ct, tg, tools_sock, targets):
    Pending(tools_sock, approval_item(card=CARD, where=[PROFILE, 77]))
    tg.fail_400("sendMessage", "Bad Request: can't parse entities", token=TOKEN,
                when=lambda c: c.params.get("parse_mode") == "HTML")
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg, approvals=True))
    first, second = bridge.wait_for(lambda: len(request_messages(tg)) >= 2 and request_messages(tg)[:2], 10,
                                    "the plain-text resend")
    assert first.status == 400 and first.params["parse_mode"] == "HTML" and first.params["text"] == CARD_HTML
    assert second.status == 200 and "parse_mode" not in second.params
    assert second.params["text"] == PLAIN_TEXT and second.params["message_thread_id"] == 77
    assert second.param("reply_markup") == BUTTONS
    assert tools_sock.wait_request("approvals.notified").request["message_id"] == second.result["message_id"]
    assert not tools_sock.seen("approvals.decide")


def test_quirk_a_topic_telegram_refuses_is_first_taken_for_a_formatting_error(ct, tg, tools_sock, targets):
    """Accidental order of fallbacks: a 400 on the styled card in a topic sends the plain text to the same topic; only when
    that is refused too does the request go to the main chat, styled again. (A port may go to the main chat at once.)"""
    Pending(tools_sock, approval_item(card=CARD, where=[PROFILE, 77]))
    tg.fail_400("sendMessage", "Bad Request: message thread not found", times=2, token=TOKEN,
                when=lambda c: "message_thread_id" in c.params)
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg, approvals=True))
    first, second, third = bridge.wait_for(lambda: len(request_messages(tg)) >= 3 and request_messages(tg)[:3], 10, "the resends")
    assert (first.status, first.params["message_thread_id"], first.params["parse_mode"]) == (400, 77, "HTML")
    assert (second.status, second.params["message_thread_id"], "parse_mode" in second.params) == (400, 77, False)
    assert third.status == 200 and "message_thread_id" not in third.params
    assert third.params["parse_mode"] == "HTML" and third.params["text"] == CARD_HTML
    assert tools_sock.wait_request("approvals.notified").request["message_id"] == third.result["message_id"]


def test_reject_always_and_strangers(ct, tg, tools_sock, targets):
    queue = Pending(tools_sock, approval_item(1, "aaaa1111", grant_label="mail to anna"), approval_item(2, "bbbb2222"))
    queue.reply = {"ok": True, "status": "rejected", "text": ""}
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg, approvals=True))
    first, second = bridge.wait_for(lambda: len(request_messages(tg)) >= 2 and request_messages(tg)[:2], 10, "both requests")
    rows = first.param("reply_markup")["inline_keyboard"]
    assert [b["callback_data"] for row in rows for b in row] == ["ap:1:aaaa1111:y", "ap:1:aaaa1111:n", "ap:1:aaaa1111:a"]
    assert rows[1][0]["text"] == "✅ + always here" and "“✅ + always here” also allows: mail to anna." in first.params["text"]

    stranger = tap(tg, second.result["message_id"], "ap:2:bbbb2222:y", user=STRANGER)
    assert "text" not in wait_answer(bridge, tg, stranger).params  # answered quietly
    cq = tap(tg, first.result["message_id"], "ap:1:aaaa1111:a")
    assert wait_answer(bridge, tg, cq).params["text"] == "Working on it…"
    decide = tools_sock.wait_request("approvals.decide")
    assert decide.request["approve"] is True and decide.request["always"] is True and decide.request["id"] == 1
    cq = tap(tg, second.result["message_id"], "ap:2:bbbb2222:n")
    assert wait_answer(bridge, tg, cq).params["text"] == "Rejected"
    decide = tools_sock.wait_request("approvals.decide", nth=2)
    assert decide.request == {"cmd": "approvals.decide", "id": 2, "approve": False, "nonce": "bbbb2222",
                              "message_id": second.result["message_id"], "always": False}
    assert [d["id"] for d in queue.decisions] == [1, 2]  # (the stranger's tap decided nothing)
    edit = tg.wait_call("editMessageText", TOKEN, nth=2)
    assert edit.params["text"].endswith("❌ Rejected (request #2)")


def slow_decide(queue: Pending, seconds: float):
    def decide(request, seen):
        time.sleep(seconds)
        return queue.decide(request, seen)
    return decide


def progress_messages(tg):
    return [c for c in tg.calls("sendMessage", TOKEN) if c.params.get("text", "").startswith("⏳")]


@slow
def test_an_approval_still_running_after_3_s_says_so_and_that_message_goes_when_it_ends(ct, tg, tools_sock, targets):
    queue = Pending(tools_sock, approval_item())
    tools_sock.on("approvals.decide", slow_decide(queue, 5))
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg, approvals=True))
    shown = bridge.wait_for(lambda: request_messages(tg), 10, "the approval request message")[0]
    cq = tap(tg, shown.result["message_id"], "ap:7:n0nce7a1:y", text=shown.params["text"])
    assert wait_answer(bridge, tg, cq).params["text"] == "Working on it…"
    tapped = time.monotonic()
    (progress,) = bridge.wait_for(lambda: progress_messages(tg), 10, "the progress message")
    assert 2.5 <= progress.at - tapped <= 4.5  # (about 3 s after the tap, while the decision is still running)
    assert progress.params == {"chat_id": OWNER, "text": "⏳ Request #7: working on it now. This can take a minute or "
                               "two; the result will come here.", "link_preview_options": {"is_disabled": True}}
    delete = tg.wait_call("deleteMessage", TOKEN)
    assert delete.params == {"chat_id": OWNER, "message_id": progress.result["message_id"]}
    edit = tg.wait_call("editMessageText", TOKEN)
    assert delete.n < edit.n  # (gone before the outcome is shown)
    assert edit.params["text"] == f"{shown.params['text']}\n\n✅ Done (request #7)\nMail sent."
    # The owner was told the result would come: it does, as a message, although the run took less than 10 s.
    outcome = tg.wait_call("sendMessage", TOKEN, where=lambda c: c.params.get("text", "").startswith("✅ Done"))
    assert outcome.params["text"] == "✅ Done (request #7)\nMail sent." and outcome.n > edit.n


@slow
def test_a_slow_reject_gets_no_progress_message(ct, tg, tools_sock, targets):
    queue = Pending(tools_sock, approval_item())
    queue.reply = {"ok": True, "status": "rejected", "text": ""}
    tools_sock.on("approvals.decide", slow_decide(queue, 4))
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg, approvals=True))
    shown = bridge.wait_for(lambda: request_messages(tg), 10, "the approval request message")[0]
    cq = tap(tg, shown.result["message_id"], "ap:7:n0nce7a1:n", text=shown.params["text"])
    assert wait_answer(bridge, tg, cq).params["text"] == "Rejected"
    tg.wait_call("editMessageText", TOKEN)
    assert progress_messages(tg) == [] and tg.calls("deleteMessage", TOKEN) == []


@slow
def test_a_quick_approval_gets_no_progress_message(ct, tg, tools_sock, targets):
    Pending(tools_sock, approval_item())
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg, approvals=True))
    shown = bridge.wait_for(lambda: request_messages(tg), 10, "the approval request message")[0]
    cq = tap(tg, shown.result["message_id"], "ap:7:n0nce7a1:y", text=shown.params["text"])
    wait_answer(bridge, tg, cq)
    tg.wait_call("editMessageText", TOKEN)
    time.sleep(3.5)  # (a negative check: the timer must have been stopped)
    assert progress_messages(tg) == [] and tg.calls("deleteMessage", TOKEN) == []


def test_a_button_sent_before_a_restart_is_still_accepted(ct, tg, tools_sock, targets):
    queue = Pending(tools_sock, approval_item())
    config = make_config(ct, tg, approvals=True)
    bridge = start_bridge(ct, targets, tg, config)
    old = bridge.wait_for(lambda: request_messages(tg), 10, "the request")[0]
    assert bridge.stop() == 0
    bridge2 = start_bridge(ct, targets, tg, config, name="bridge-again")
    bridge2.wait_for(lambda: len(request_messages(tg)) >= 2, 10, "the request shown again by the new process")
    new = request_messages(tg)[1]
    assert new.result["message_id"] != old.result["message_id"]
    cq = tap(tg, old.result["message_id"], "ap:7:n0nce7a1:y", text=old.params["text"])
    assert wait_answer(bridge2, tg, cq).params["text"] == "Working on it…"
    decide = tools_sock.wait_request("approvals.decide")
    assert decide.request["id"] == 7 and decide.request["approve"] is True
    assert decide.request["message_id"] == old.result["message_id"] and decide.request["nonce"] == "n0nce7a1"
    assert decide.pid == bridge2.pid


def test_choices_use_the_x_form_and_a_high_risk_choice_needs_a_second_tap(ct, tg, tools_sock, targets):
    item = approval_item(8, "cccc3333", choices=[{"key": "go", "label": "Go ahead"}, {"key": "reject", "label": "Stop"}],
                         confirm_keys=["go"])
    queue = Pending(tools_sock, item)
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg, approvals=True))
    shown = bridge.wait_for(lambda: request_messages(tg), 10, "the request")[0]
    assert shown.params["text"].startswith("🔐 Your decision (request #8)")
    assert shown.param("reply_markup")["inline_keyboard"] == [
        [{"text": "Go ahead", "callback_data": "ap:8:cccc3333:xgo"}], [{"text": "Stop", "callback_data": "ap:8:cccc3333:xreject"}]]
    mid = shown.result["message_id"]
    first = wait_answer(bridge, tg, tap(tg, mid, "ap:8:cccc3333:xgo"))
    assert first.params["text"].startswith("🔴 High risk: tap the same button again within 30 s")
    assert tools_sock.seen("approvals.decide") == []  # nothing was decided by the first tap
    wait_answer(bridge, tg, tap(tg, mid, "ap:8:cccc3333:xgo"))
    decide = tools_sock.wait_request("approvals.decide")
    assert decide.request == {"cmd": "approvals.decide", "id": 8, "approve": True, "nonce": "cccc3333", "message_id": mid,
                              "always": False, "choice": "go", "confirmed": True}


def test_malformed_buttons_decide_nothing(ct, tg, tools_sock, targets):
    queue = Pending(tools_sock)
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg, approvals=True))
    for data in ("ap:7:n0nce7a1:maybe", "ap:seven:n0nce7a1:y", "ap:7:y", "ap:7:a:b:y"):
        wait_answer(bridge, tg, tap(tg, 4000, data))
    wait_answer(bridge, tg, tap(tg, 4000, "ap:7:n0nce7a1:y", chat=999))  # not the owner's chat: "Not an approval message."
    assert tg.calls("answerCallbackQuery", TOKEN)[-1].params["text"] == "Not an approval message."
    assert tools_sock.seen("approvals.decide") == [] and queue.decisions == []


def test_the_relay_tells_the_daemon_which_chats_the_assistant_reads(ct, tg, tools_sock, targets):
    start_bridge(ct, targets, tg, make_config(ct, tg, approvals=True))
    req = tools_sock.wait_request("telegram.protect")
    assert req.request == {"cmd": "telegram.protect", "ids": [123456], "complete": True, "bots": [123456]}


# --- device.quiet: the owner's input is held ------------------------------------------------------------------------

QUIET_OK = {"ok": True, "configured": True, "since": None, "last": None}


@pytest.mark.parametrize("failure", [CLOSE, pytest.param(HANG, marks=slow)], ids=["fails", "times out"])
def test_owner_input_is_held_when_device_quiet_cannot_be_asked(ct, tg, tools_sock, targets, failure):
    state = {"reply": QUIET_OK}
    tools_sock.on("device.quiet", lambda req, seen: state["reply"])
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg, approvals=True))
    owner_says(tg, "first")  # a phone is set up and quiet: the message runs
    wait_sends(bridge, tg, 1)
    state["reply"] = failure
    owner_says(tg, "second")  # now the daemon cannot say: held
    held = wait_sends(bridge, tg, 2, timeout=20)[1]
    assert held.params["text"].startswith("⏸ Ignored: it was sent or arrived right after I acted on my own phone")
    assert "send it again in 21 s." in held.params["text"] and "parse_mode" not in held.params
    owner_says(tg, "/cancel")  # /cancel always works
    assert wait_sends(bridge, tg, 3, timeout=20)[2].params["text"] == "Nothing is running here."
    state["reply"] = QUIET_OK
    mid = owner_says(tg, "third")
    assert wait_sends(bridge, tg, 4)[3].params["text"] == f"echo: [message {mid}]\nthird"
    assert [r["prompt"].split("\n", 1)[1] for r in ct.claude_calls()] == ["first", "third"]  # "second" never ran


def test_owner_input_right_after_an_action_on_the_phone_is_held(ct, tg, tools_sock, targets):
    tools_sock.on("device.quiet", {"ok": True, "configured": True, "since": 5.0, "last": time.time() - 5})
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg, approvals=True))
    owner_says(tg, "too soon")
    held = wait_sends(bridge, tg, 1)[0]
    assert held.params["text"].endswith("send it again in 16 s.")
    assert ct.claude_calls() == []
    # the phone was last used long ago and none is set up: nothing is held
    tools_sock.on("device.quiet", {"ok": True, "configured": False, "since": 100.0, "last": time.time() - 100})
    mid = owner_says(tg, "later")
    assert wait_sends(bridge, tg, 2)[1].params["text"] == f"echo: [message {mid}]\nlater"
