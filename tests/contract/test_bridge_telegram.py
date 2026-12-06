"""Bridge contract: how the bridge answers Telegram's faults, and the getUpdates offset (delivery is at most once)."""

from __future__ import annotations

import signal

import pytest
from contract.bridge_util import (OWNER, TOKEN, bridge_env, make_config, owner_says, query_db, sends, start_bridge,
                                  wait_claude, wait_sends)

slow = pytest.mark.slow


def reply_text(mid: int, body: str) -> str:
    return f"echo: [message {mid}]\n{body}"


def test_html_refused_with_400_is_resent_as_plain_text(ct, tg, targets):
    tg.fail_400("sendMessage", "Bad Request: can't parse entities: unsupported start tag",
                when=lambda c: c.params.get("parse_mode") == "HTML")
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg))
    mid = owner_says(tg, "some **bold** words")
    first, second = wait_sends(bridge, tg, 2)
    assert (first.status, second.status) == (400, 200)
    assert first.params["parse_mode"] == "HTML" and first.params["text"] == reply_text(mid, "some <b>bold</b> words")
    assert "parse_mode" not in second.params and second.params["text"] == reply_text(mid, "some **bold** words")
    assert second.params["chat_id"] == OWNER
    assert len(sends(tg)) == 2  # (once each, nothing more)


def test_429_is_retried_after_the_given_delay(ct, tg, targets):
    tg.fail_429("sendMessage", retry_after=1)
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg))
    mid = owner_says(tg, "wait for me")
    first, second = wait_sends(bridge, tg, 2)
    assert (first.status, second.status) == (429, 200)
    assert second.at - first.at >= 0.95  # at least retry_after
    assert first.params == second.params and second.params["parse_mode"] == "HTML"  # the same HTML message, not plain text
    assert second.params["text"] == reply_text(mid, "wait for me")
    assert len(sends(tg)) == 2


@slow
@pytest.mark.parametrize("fault", ["500", "dropped connection"])
def test_server_errors_and_dropped_connections_are_backed_off_and_retried(ct, tg, targets, fault):
    if fault == "500":
        tg.fail_500("sendMessage")
    else:
        tg.drop_connection("sendMessage")
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg))
    mid = owner_says(tg, "try again")
    first, second = wait_sends(bridge, tg, 2, timeout=30)
    assert second.status == 200
    assert second.at - first.at >= 1.9  # first back-off: 2 s
    assert first.params == second.params and second.params["text"] == reply_text(mid, "try again")
    assert len(sends(tg)) == 2


@slow
def test_getupdates_error_is_waited_out_for_five_seconds(ct, tg, targets):
    tg.fail_500("getUpdates")  # the first long poll fails
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg), wait=False)
    bridge.wait_for(lambda: len(tg.calls("getUpdates", TOKEN)) >= 2, 30, "the second getUpdates")
    first, second = tg.calls("getUpdates", TOKEN)[:2]
    assert first.status == 500 and second.status == 200
    assert second.at - first.at >= 4.5  # (the wait is at least five seconds; how much longer a loaded machine takes is not pinned)
    mid = owner_says(tg, "still alive")  # and the bridge works afterwards
    assert wait_sends(bridge, tg)[0].params["text"] == reply_text(mid, "still alive")


# --- the offset: at most once ---------------------------------------------------------------------------------

def since_restart(tg) -> list:
    """The getUpdates calls of the second bridge process (those after its getMe)."""
    me = tg.calls("getMe", TOKEN)
    return [c for c in tg.calls("getUpdates", TOKEN) if c.at >= me[1].at] if len(me) >= 2 else []


def offsets(tg) -> list:
    return [c.params.get("offset") for c in tg.calls("getUpdates", TOKEN)]


def test_each_update_is_confirmed_with_the_next_offset(ct, tg, targets):
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg))
    first = tg.push_private(TOKEN, OWNER, "one")
    wait_sends(bridge, tg, 1)
    second = tg.push_private(TOKEN, OWNER, "two")
    wait_sends(bridge, tg, 2)
    last = second["update_id"]
    assert first["update_id"] + 1 == last
    bridge.wait_for(lambda: offsets(tg)[-1] == last + 1, 10, "the offset after both updates")
    assert offsets(tg)[0] is None and first["update_id"] + 1 in offsets(tg)
    assert query_db(ct, "SELECT profile, next_update_id FROM offsets") == [("main", last + 1)]


def test_a_restart_neither_repeats_nor_loses_updates(ct, tg, targets):
    config = make_config(ct, tg)
    bridge = start_bridge(ct, targets, tg, config)
    a = tg.push_private(TOKEN, OWNER, "before the restart")
    wait_sends(bridge, tg, 1)
    assert bridge.stop() == 0
    b = tg.push_private(TOKEN, OWNER, "while it was down")
    bridge2 = start_bridge(ct, targets, tg, config, name="bridge-again", wait=False)
    wait_sends(bridge2, tg, 2)
    runs = wait_claude(ct, bridge2, 2)
    assert [r["prompt"].split("\n", 1)[1] for r in runs] == ["before the restart", "while it was down"]
    # the restarted bridge asked for everything after update a (a is never fetched again, b is)
    again = bridge2.wait_for(lambda: since_restart(tg), 20, "the restarted bridge's first getUpdates")
    assert again[0].params["offset"] == a["update_id"] + 1
    assert len(ct.claude_calls()) == 2 and len(sends(tg)) == 2
    assert query_db(ct, "SELECT next_update_id FROM offsets") == [(b["update_id"] + 1,)]


def test_a_crash_while_an_update_is_handled_does_not_run_it_again(ct, tg, targets):
    """The offset is saved before the update is handled, so delivery is at most once: a kill in the middle of the
    run loses the run's answer and never repeats it."""
    config = make_config(ct, tg)
    bridge = start_bridge(ct, targets, tg, config, bridge_env(ct, FAKE_CLAUDE_MODE="sleep"))
    a = tg.push_private(TOKEN, OWNER, "this one is lost")
    wait_claude(ct, bridge, 1)  # claude has the prompt: the update is being handled
    assert query_db(ct, "SELECT next_update_id FROM offsets") == [(a["update_id"] + 1,)]  # (saved already)
    bridge.popen.send_signal(signal.SIGKILL)
    bridge.wait_exit()
    tg.push_update(TOKEN, a)  # even if Telegram delivered it again (an unconfirmed offset) ...
    # ... the restarted bridge starts from the saved offset: it is not polled for a again as new, and a's duplicate is
    # below the offset, so the fake drops it as confirmed.
    bridge2 = start_bridge(ct, targets, tg, config, bridge_env(ct), name="bridge-again", wait=False)
    started = bridge2.wait_for(lambda: since_restart(tg), 20, "the restarted bridge's first getUpdates")
    assert started[0].params["offset"] == a["update_id"] + 1
    b = tg.push_private(TOKEN, OWNER, "the next one")
    (reply,) = wait_sends(bridge2, tg)
    assert reply.params["text"] == reply_text(b["message"]["message_id"], "the next one")
    prompts = [r["prompt"].split("\n", 1)[1] for r in ct.claude_calls()]
    assert prompts == ["this one is lost", "the next one"]  # a ran once; it did not run again
