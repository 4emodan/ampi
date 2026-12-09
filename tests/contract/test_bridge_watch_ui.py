"""Bridge contract: the watcher commands in Telegram (/watchers, /watcher NAME, the wt: buttons) and the hooks the engine has
in the approvals relay (a decision on a watcher makes the engine look at once; the chats of telegram.new triggers are protected).

Buttons live in the bridge's memory (nonce -> watcher, action, message): they only work on the message they were sent with, and
for their owner in the private chat. (They also expire after an hour: BUTTON_TTL = 3600 s; the bridge has no clock a test can move,
so that is not tested here.)
"""

from __future__ import annotations

import json
import re
import time

import pytest
from contract.bridge_util import (GROUP, OWNER, STRANGER, TOKEN, owner_says, query_db, sends, tap, wait_answer, wait_sends)
from contract.fakes.tools_socket import CLOSE
from contract.watch_common import boot, owner_texts, run_calls
from contract.watch_util import (STEP_MAIL, Approver, fleet, item_row, notify_step, seed_db, tg_reader, toml_of, trigger_state_row,  # noqa: F401
                                 wait_rows, wait_synced)

slow = pytest.mark.slow
EXPIRED = "These buttons expired; send /watcher NAME again."
NONCE = re.compile(r"wt:[0-9a-f]{12}")


def show_w(hash12: str, today: str = "Today: 0 runs, 0 AI calls, 0 actions, 0 failed; 0 queued", status: str = "active") -> str:
    return (f"w\nStatus: {status} · mode: all · risk: low · version {hash12}\nRequest: r\nCreated 2026-01-01, approved 2026-01-02\n"
            "Risk: 🟢 low\nWhen: when you ask\nSteps:\n  mail: gmail.show\n  say: message to you\n"
            "It changes nothing: it only reads and messages you.\nLimits: 200 runs, 50 AI calls, 50 actions a day\n" + today)


def with_buttons(tg, n: int = 1):
    """The bot's messages that carry inline buttons so far."""
    return [c for c in sends(tg) if c.params.get("reply_markup")]


def wait_buttons(bridge, tg, n: int):
    found = bridge.wait_for(lambda: len(with_buttons(tg)) >= n and with_buttons(tg), 15, f"message {n} with buttons")[n - 1]
    time.sleep(0.3)  # (the bridge remembers the buttons only once Telegram has answered with the message's id: nothing shows that)
    return found


def labels(call) -> list[tuple[str, str]]:
    (row,) = call.param("reply_markup")["inline_keyboard"]
    return [(b["text"], b["callback_data"]) for b in row]


def press(bridge, tg, call, data: str, **kw):
    """Taps `data` on the bot's message `call`; returns the answerCallbackQuery call."""
    return wait_answer(bridge, tg, tap(tg, call.result["message_id"], data, text=call.params["text"], **kw))


# --- /watchers and /watcher ------------------------------------------------------------------------------------------------

def test_watchers_lists_them_for_the_owner(ct, tg, tools_sock, fleet, targets):
    fleet.add("w", toml_of("w", triggers='[[triggers]]\ntype = "manual"\n\n[[triggers]]\ntype = "time.every"\nminutes = 90\n'), mode="ask")
    fleet.add("sleepy", status="paused", risk="high")
    fleet.add("gone", status="deleted")
    bridge = boot(ct, tg, targets)
    wait_synced(bridge, tools_sock, "w", "sleepy")
    owner_says(tg, "/watchers")
    (reply,) = wait_sends(bridge, tg, 1)
    assert reply.params["text"] == (
        "Watchers\n\n"
        "🔴 sleepy — paused · when you ask · today 0 runs, 0 failed, 0 queued\n   contract watcher sleepy\n"
        "🟢 w — active (asks each time) · when you ask; every 90 min · today 0 runs, 0 failed, 0 queued\n   contract watcher w\n"
        "\nDetails and buttons: /watcher NAME")
    assert "parse_mode" not in reply.params and "reply_markup" not in reply.params and "message_thread_id" not in reply.params
    # (the same in a topic of the owner's chat: it answers there)
    owner_says(tg, "/watchers", thread=77)
    topic = wait_sends(bridge, tg, 2)[1]
    assert topic.params["text"] == reply.params["text"] and topic.params["message_thread_id"] == 77


def test_watchers_without_any_says_so_and_the_daemon_being_away_is_said_too(ct, tg, tools_sock, fleet, targets):
    bridge = boot(ct, tg, targets)
    wait_synced(bridge, tools_sock)
    owner_says(tg, "/watchers")
    assert wait_sends(bridge, tg, 1)[0].params["text"] == "Watchers\n\nNo watchers yet.\n\nDetails and buttons: /watcher NAME"
    tools_sock.on("watch.list", {"ok": False, "error": "the keeper is asleep"})
    owner_says(tg, "/watchers")
    assert wait_sends(bridge, tg, 2)[1].params["text"] == (
        "Watchers\n\nCan't list watchers: the keeper is asleep\n\nDetails and buttons: /watcher NAME")
    tools_sock.on("watch.list", CLOSE)  # (no answer at all)
    owner_says(tg, "/watchers")
    third = wait_sends(bridge, tg, 3)[2].params["text"]
    assert third.startswith("Watchers\n\nCan't list watchers: ") and third.endswith("\n\nDetails and buttons: /watcher NAME")


def test_a_watcher_is_shown_with_its_buttons(ct, tg, tools_sock, fleet, targets):
    snap = fleet.add("w")
    fleet.add("sleepy", status="paused")
    bridge = boot(ct, tg, targets)
    wait_synced(bridge, tools_sock, "w", "sleepy")
    owner_says(tg, "/watcher w")
    msg = wait_buttons(bridge, tg, 1)
    assert msg.params["text"] == show_w(snap.hash12) and "parse_mode" not in msg.params
    assert [t for t, _ in labels(msg)] == ["⏸ Pause", "⚡ Run now", "🗑 Delete"]
    assert all(NONCE.fullmatch(d) for _, d in labels(msg)) and len({d for _, d in labels(msg)}) == 3
    owner_says(tg, "/watcher  sleepy ")  # (the name is trimmed)
    msg2 = wait_buttons(bridge, tg, 2)
    assert [t for t, _ in labels(msg2)] == ["▶️ Resume", "⚡ Run now", "🗑 Delete"]
    assert msg2.params["text"].startswith("sleepy\nStatus: paused · mode: all · risk: low")
    # every message has buttons of its own
    assert not {d for _, d in labels(msg)} & {d for _, d in labels(msg2)}


def test_a_watcher_the_engine_does_not_run_is_shown_without_buttons_and_a_bad_name_is_asked_again(ct, tg, tools_sock, fleet, targets):
    fleet.add("w")
    bridge = boot(ct, tg, targets)
    wait_synced(bridge, tools_sock, "w")
    for text in ("/watcher nx", "/watcher", "/watcher Not A Name", "/watcher " + "x" * 41):
        owner_says(tg, text)
    got = [c.params for c in wait_sends(bridge, tg, 4)]
    # (the answer that needs the daemon comes after the ones that don't, so the order is not fixed)
    assert sorted(g["text"] for g in got) == sorted([
        "nx\nNot approved yet (or unknown).\nToday: 0 runs, 0 AI calls, 0 actions, 0 failed; 0 queued",
        *["Which one? /watcher NAME (see /watchers)"] * 3])
    assert all("reply_markup" not in g and "parse_mode" not in g for g in got)


def test_the_watcher_commands_are_for_the_owners_private_chat(ct, tg, tools_sock, fleet, targets):
    fleet.add("w")
    bridge = boot(ct, tg, targets, groups=True)
    wait_synced(bridge, tools_sock, "w")
    tg.push_group(TOKEN, GROUP, OWNER, "/watchers")
    tg.push_group(TOKEN, GROUP, OWNER, "/watcher w")
    got = bridge.wait_for(lambda: len(sends(tg, GROUP)) >= 2 and sends(tg, GROUP), 15, "the answers in the group")
    assert [c.params["text"] for c in got] == ["Watchers are managed in the private chat."] * 2
    assert with_buttons(tg) == [] and "watch.status" not in [s.cmd for s in tools_sock.seen()]


def test_a_watcher_shown_in_a_topic_comes_with_its_buttons_in_the_main_chat(ct, tg, tools_sock, fleet, targets):
    fleet.add("w")
    bridge = boot(ct, tg, targets)
    wait_synced(bridge, tools_sock, "w")
    owner_says(tg, "/watcher w", thread=77)
    msg = wait_buttons(bridge, tg, 1)
    # PYTHON-BUG?: the buttons are sent without the topic (send_buttons gets no thread_id), unlike the plain answers of the same
    # commands; /watchers and an unknown name answer in the topic.
    assert "message_thread_id" not in msg.params


# --- the buttons -----------------------------------------------------------------------------------------------------------

def test_pause_resume_run_and_delete_buttons(ct, tg, tools_sock, fleet, targets):
    snap = fleet.add("w")
    tools_sock.on("watch.run", {"ok": True, "text": "MAILTEXT"})
    bridge = boot(ct, tg, targets)
    wait_synced(bridge, tools_sock, "w")

    def lists() -> int:
        return len(tools_sock.seen("watch.list"))

    # Pause
    owner_says(tg, "/watcher w")
    first = wait_buttons(bridge, tg, 1)
    pause, run, delete = [d for _, d in labels(first)]
    before = lists()
    answer = press(bridge, tg, first, pause)
    assert answer.params == {"callback_query_id": answer.params["callback_query_id"], "text": "Paused"}
    assert tools_sock.seen("watch.status")[-1].request == {"cmd": "watch.status", "name": "w", "status": "paused", "profile": "main"}
    edit = tg.wait_call("editMessageText", TOKEN, where=lambda c: c.params["message_id"] == first.result["message_id"])
    assert edit.params["chat_id"] == OWNER and edit.params["text"] == first.params["text"] + "\n\n→ Paused"
    assert "reply_markup" not in edit.params  # (so Telegram takes the buttons away)
    bridge.wait_for(lambda: lists() > before, 10, "the engine looking at the list after the tap")
    # the buttons of that message are used up, all of them
    for data in (pause, run, delete):
        assert press(bridge, tg, first, data).params["text"] == EXPIRED
    assert len(tools_sock.seen("watch.status")) == 1

    # Resume (the engine knows by now that it is paused)
    owner_says(tg, "/watcher w")
    second = wait_buttons(bridge, tg, 2)
    assert second.params["text"] == show_w(snap.hash12, status="paused")
    assert [t for t, _ in labels(second)] == ["▶️ Resume", "⚡ Run now", "🗑 Delete"]
    answer = press(bridge, tg, second, labels(second)[0][1])
    assert answer.params["text"] == "Resumed"
    assert tools_sock.seen("watch.status")[-1].request == {"cmd": "watch.status", "name": "w", "status": "active", "profile": "main"}
    assert tg.wait_call("editMessageText", TOKEN, where=lambda c: c.params["message_id"] == second.result["message_id"]).params["text"] \
        == second.params["text"] + "\n\n→ Resumed"

    # Run now: queued as the owner's own tap
    owner_says(tg, "/watcher w")
    third = wait_buttons(bridge, tg, 3)
    assert [t for t, _ in labels(third)] == ["⏸ Pause", "⚡ Run now", "🗑 Delete"]
    assert press(bridge, tg, third, labels(third)[1][1]).params["text"] == "Queued a run of w."
    wait_rows(bridge, ct, "SELECT status FROM wt_runs", [("ok",)])
    (item,) = [json.loads(r[0]) for r in query_db(ct, "SELECT item FROM wt_items")]
    assert item["manual"] is True and item["owner"] is True and item["by"] == "the owner (button)"
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00", item["time"])
    assert "🔔 w\n\ndone: MAILTEXT" in owner_texts(tg)

    # Delete asks first, in a new message with its own button
    owner_says(tg, "/watcher w")
    fourth = wait_buttons(bridge, tg, 4)
    answer = press(bridge, tg, fourth, labels(fourth)[2][1])
    assert answer.params["text"] == "Confirm below"
    confirm = wait_buttons(bridge, tg, 5)
    assert confirm.params["text"] == "Delete the watcher w? Its grants end; its history is kept."
    assert confirm.param("reply_markup") == {"inline_keyboard": [[{"text": "🗑 Yes, delete", "callback_data": labels(confirm)[0][1]}]]}
    assert NONCE.fullmatch(labels(confirm)[0][1]) and "parse_mode" not in confirm.params
    assert not tools_sock.seen("watch.delete")  # (nothing yet)
    # the confirmation works only on its own message
    stray = wait_answer(bridge, tg, tap(tg, fourth.result["message_id"], labels(confirm)[0][1], text="x"))
    assert stray.params["text"] == EXPIRED and not tools_sock.seen("watch.delete")
    answer = press(bridge, tg, confirm, labels(confirm)[0][1])
    assert answer.params["text"] == "Deleted"
    assert tools_sock.seen("watch.delete")[0].request == {"cmd": "watch.delete", "name": "w", "profile": "main"}
    assert tg.wait_call("editMessageText", TOKEN, where=lambda c: c.params["message_id"] == confirm.result["message_id"]).params["text"] \
        == "Delete the watcher w? Its grants end; its history is kept.\n\n→ Deleted"
    assert press(bridge, tg, confirm, labels(confirm)[0][1]).params["text"] == EXPIRED  # (once)
    assert len(tools_sock.seen("watch.delete")) == 1


@pytest.mark.parametrize("index, cmd, label, said", [(0, "watch.status", "Pause", "Failed: not allowed"), (2, "watch.delete", "Delete", "Failed: not allowed")])
def test_a_button_whose_action_the_daemon_refuses_says_so(ct, tg, tools_sock, fleet, targets, index, cmd, label, said):
    fleet.add("w")
    tools_sock.on("watch.status", {"ok": False, "error": "not allowed"})
    tools_sock.on("watch.delete", {"ok": False, "error": "not allowed"})
    bridge = boot(ct, tg, targets)
    wait_synced(bridge, tools_sock, "w")
    owner_says(tg, "/watcher w")
    msg = wait_buttons(bridge, tg, 1)
    if cmd == "watch.delete":  # (the daemon is asked only after the confirmation)
        assert press(bridge, tg, msg, labels(msg)[index][1]).params["text"] == "Confirm below"
        msg = wait_buttons(bridge, tg, 2)
        index = 0
    assert press(bridge, tg, msg, labels(msg)[index][1]).params["text"] == said
    assert tg.wait_call("editMessageText", TOKEN, where=lambda c: c.params["message_id"] == msg.result["message_id"]).params["text"] \
        .endswith(f"\n\n→ {said}")


def test_run_now_says_so_when_the_watcher_is_not_active(ct, tg, tools_sock, fleet, targets):
    fleet.add("w")
    bridge = boot(ct, tg, targets)
    wait_synced(bridge, tools_sock, "w")
    owner_says(tg, "/watcher w")
    msg = wait_buttons(bridge, tg, 1)
    fleet.items["w"]["status"] = "paused"  # (it was paused elsewhere; the engine learns it on its next look, which this tap causes)
    tools_sock.wait_request("watch.list")
    before = len(tools_sock.seen("watch.list"))
    owner_says(tg, "/watcher w")  # nothing changed in the engine yet: it still offers the same buttons
    msg2 = wait_buttons(bridge, tg, 2)
    assert [t for t, _ in labels(msg2)][0] == "⏸ Pause"
    assert press(bridge, tg, msg2, labels(msg2)[0][1]).params["text"] == "Paused"
    bridge.wait_for(lambda: len(tools_sock.seen("watch.list")) > before, 10, "the look after the tap")
    assert press(bridge, tg, msg, labels(msg)[1][1]).params["text"] == "w isn't an active watcher."


def test_buttons_do_nothing_for_anyone_but_the_owner_in_the_private_chat(ct, tg, tools_sock, fleet, targets):
    fleet.add("w")
    bridge = boot(ct, tg, targets)
    wait_synced(bridge, tools_sock, "w")
    owner_says(tg, "/watcher w")
    msg = wait_buttons(bridge, tg, 1)
    pause = labels(msg)[0][1]
    mid, text = msg.result["message_id"], msg.params["text"]
    # a stranger, the owner from a group, a press without its message: answered (to stop the spinner) but nothing happens
    in_group = {"id": "cb-group", "from": {"id": OWNER, "is_bot": False, "first_name": "Owner"}, "chat_instance": "fake", "data": pause,
                "message": {"message_id": mid, "date": int(time.time()), "chat": {"id": GROUP, "type": "supergroup"},
                            "from": {"id": 123456, "is_bot": True, "first_name": "Fake"}, "text": text}}
    tg.push_update(TOKEN, {"callback_query": in_group})
    quiet = [wait_answer(bridge, tg, tap(tg, mid, pause, user=STRANGER, text=text)),
             wait_answer(bridge, tg, "cb-group"),
             wait_answer(bridge, tg, tap(tg, mid, pause, with_message=False))]
    assert [q.params.get("text") for q in quiet] == [None, None, None]
    assert tools_sock.seen("watch.status") == [] and not tg.calls("editMessageText", TOKEN)
    # the owner, on the right message, still can: the failed tries used nothing up
    assert press(bridge, tg, msg, pause).params["text"] == "Paused"


@pytest.mark.parametrize("data", ["wt:", "wt:zzzz", "wt:000000000000", "wt:0123456789ab:extra"])
def test_a_button_nobody_knows_is_expired(ct, tg, tools_sock, fleet, targets, data):
    fleet.add("w")
    bridge = boot(ct, tg, targets)
    wait_synced(bridge, tools_sock, "w")
    answer = wait_answer(bridge, tg, tap(tg, 4000, data, text="old"))
    assert answer.params["text"] == EXPIRED
    assert tools_sock.seen("watch.status") == [] and not tg.calls("editMessageText", TOKEN)


def test_a_button_pressed_on_another_message_than_its_own_is_expired(ct, tg, tools_sock, fleet, targets):
    fleet.add("w")
    bridge = boot(ct, tg, targets)
    wait_synced(bridge, tools_sock, "w")
    owner_says(tg, "/watcher w")
    msg = wait_buttons(bridge, tg, 1)
    answer = wait_answer(bridge, tg, tap(tg, msg.result["message_id"] + 1000, labels(msg)[0][1], text="a copy"))
    assert answer.params["text"] == EXPIRED and tools_sock.seen("watch.status") == []
    assert press(bridge, tg, msg, labels(msg)[0][1]).params["text"] == "Paused"  # (and its own message still works)


# --- hooks into the approvals relay ------------------------------------------------------------------------------------------

def test_a_decision_on_a_watcher_makes_the_engine_look_at_once(ct, tg, tools_sock, fleet, targets):
    fleet.add("w")
    approver = Approver(tools_sock)
    bridge = boot(ct, tg, targets)
    wait_synced(bridge, tools_sock, "w")
    tools_sock.wait_request("watch.list", nth=2)  # (the status files' list)
    before = len(tools_sock.seen("watch.list"))
    approver.resync(bridge, tg)  # (approvals.decide answers ok with "watcher": "w")
    bridge.wait_for(lambda: len(tools_sock.seen("watch.list")) > before, 10, "an early watch.list")
    assert len(tools_sock.seen("watch.get")) == 1  # (it only looked: the version was the same)


@pytest.mark.parametrize("answer", [{"ok": True, "status": "done", "text": "Mail sent."},
                                    {"ok": True, "status": "done", "text": "x", "watcher": ""},
                                    {"ok": False, "error": "no", "watcher": "w"}], ids=["no watcher", "empty watcher", "not ok"])
def test_other_decisions_do_not_make_the_engine_look(ct, tg, tools_sock, fleet, targets, answer):
    fleet.add("w")
    approver = Approver(tools_sock)
    approver.reply = answer
    bridge = boot(ct, tg, targets)
    wait_synced(bridge, tools_sock, "w")
    tools_sock.wait_request("watch.list", nth=2)  # (after its first look the engine writes the status files, with a list of its own)
    before = len(tools_sock.seen("watch.list"))
    approver.resync(bridge, tg)
    tg.wait_call("editMessageText", TOKEN)  # (the decision was carried out and shown)
    time.sleep(2)  # (a negative check: an early look would have come at once; the engine's own comes only every 60 s)
    assert len(tools_sock.seen("watch.list")) == before


def protect_answer(tools_sock, *wanted: int):
    """telegram.protect is refused (so the bridge says it again at its next tick, every 3 s) until a list holds all of
    `wanted` (the engine loads watchers one by one, so a list may hold some of their chats only)."""
    def answer(request, seen):
        return {"ok": True} if set(wanted) <= set(request["ids"]) else {"ok": False, "error": "try again"}
    tools_sock.on("telegram.protect", answer)


def test_the_chats_of_telegram_triggers_are_protected_with_the_bots_and_groups(ct, tg, tools_sock, tg_reader, fleet, targets):
    def tg_trigger(chat: str) -> str:
        return f'[[triggers]]\ntype = "telegram.new"\nchat = "{chat}"\nevery_minutes = 1\n'
    one = fleet.add("one", toml_of("one", triggers=tg_trigger("@news"), steps=notify_step("x")))
    two = fleet.add("two", toml_of("two", triggers=tg_trigger("Family"), steps=notify_step("x")), status="paused")  # (known, not running)
    three = fleet.add("three", toml_of("three", triggers='[[triggers]]\ntype = "gmail.new"\nquery = "in:inbox"\n', steps=notify_step("x")))
    tg_reader.on("since", {"ok": True, "count": 0, "last_id": 3})  # (no peer_id: the one it knows stays)
    seed_db(ct, trigger_state_row("one", one.spec.triggers[0], {"last_id": 3, "peer_id": -1002}),
            trigger_state_row("two", two.spec.triggers[0], {"last_id": 3, "peer_id": -1001}),
            trigger_state_row("three", three.spec.triggers[0], {"seen": [], "peer_id": -1005}))  # (not a Telegram trigger: ignored)
    protect_answer(tools_sock, -1002, -1001)
    bridge = boot(ct, tg, targets, groups=True)
    final = tools_sock.wait_request("telegram.protect", where=lambda s: {-1002, -1001} <= set(s.request["ids"]), timeout=40)
    assert final.request["cmd"] == "telegram.protect" and final.request["complete"] is True
    assert final.request["ids"] == sorted({-1002, -1001, GROUP, 123456})
    # (the first lists, before the engine knew its watchers, held the bot and the group only)
    first = tools_sock.seen("telegram.protect")[0].request
    # (Python says complete; the Rust bridge says incomplete until its engines have synced, while the database holds a
    # telegram.new trigger: stricter on purpose, docs/rust/stage2-bridge.md section 24)
    python_bridge = "assistant_bridge.main" in targets.bridge
    assert first["ids"] == sorted({GROUP, 123456}) and first["complete"] is python_bridge


@slow
def test_the_list_is_incomplete_until_a_telegram_trigger_has_learned_its_chat(ct, tg, tools_sock, tg_reader, fleet, targets):
    fleet.add("one", toml_of("one", triggers='[[triggers]]\ntype = "telegram.new"\nchat = "Family"\nevery_minutes = 1\n',
                             steps=notify_step("x")))
    tg_reader.on("since", {"ok": False, "error": "Family isn't set up yet"})  # (the reader cannot find the chat yet)
    state = {"complete_seen": False}

    def answer(request, seen):
        if request["complete"] is False:
            return {"ok": True}
        state["complete_seen"] = True
        return {"ok": True} if request["ids"] != [123456] else {"ok": False, "error": "not yet"}
    tools_sock.on("telegram.protect", answer)
    bridge = boot(ct, tg, targets)
    # not complete as soon as the engine knows the watcher, and the bridge asks again a minute later (not in 5)
    incomplete = tools_sock.wait_request("telegram.protect", where=lambda s: s.request["complete"] is False, timeout=40)
    assert incomplete.request["ids"] == [123456] and incomplete.request["complete"] is False
    tg_reader.on("since", {"ok": True, "count": 0, "last_id": 4, "peer_id": -1001234})  # (the reader finds it)
    again = tools_sock.wait_request("telegram.protect", where=lambda s: s.at > incomplete.at, timeout=100)
    assert 50 < again.at - incomplete.at < 80  # (about 60 s on)
    assert again.request["ids"] == [-1001234, 123456] and again.request["complete"] is True
