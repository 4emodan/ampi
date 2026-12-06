"""The approvals queue, end to end through the socket, with no network.

`maps.link` is a safe, local op (it builds a Google Maps link and calls nobody); `require_approval = ["maps.link"]` in the
daemon's config makes it ask. `todoist.delete` is always critical, and with no Todoist set up it fails on approval without
any connection, which gives the "failed" outcome. The caller (a claude run) is answered by polling `approvals.status`; the
bridge's side is `approvals.pending` / `approvals.notified` / `approvals.decide` from the trusted pid.

No outbound connection: the processes' proxy variables point at a dead port (R12), the test listens there, and the daemon's
own sockets are read from /proc.
"""

from __future__ import annotations

import socket

import pytest
from contract.tools_util import NOT_ADMIN, inet_connections, run_ops, start_daemon

LINK = {"op": "maps.link", "args": {"query": "Eiffel Tower, Paris"}}
LINK_TEXT = "https://www.google.com/maps/search/?api=1&query=Eiffel+Tower%2C+Paris"
# (the daemon adds `places_allowed` to every op it shows: the places the owner allows, none here)
SUMMARY = "1 action(s): 1× maps.link\n• maps.link\n  query: Eiffel Tower, Paris\n  places_allowed: {}"
DELETE = {"op": "todoist.delete", "args": {"id": "abc123"}}
WAITING = ("⏳ Not done yet: this needs the owner's approval (request #{n}). They get Approve/Reject buttons in Telegram "
           "and the result is reported to them there. Tell the owner briefly what you asked for; don't ask again or try "
           "another way.\n")


@pytest.fixture
def world(ct, targets):
    """A daemon that asks for maps.link, the bridge's stand-in (trusted), a private run, and a watch on the dead proxy port."""
    d = start_daemon(ct, targets, 'require_approval = ["maps.link"]\n')  # (a top-level key, after trusted_unit)
    trusted, run = d.trusted_helper(), d.helper("run")
    assert trusted.call({"cmd": "runs.register", "pid": run.pid, "origin": "private"}) == {"ok": True}
    listener = None
    port = int(ct.base_env["HTTP_PROXY"].rsplit(":", 1)[1])
    try:
        listener = socket.socket()
        listener.bind(("127.0.0.1", port))
        listener.listen(8)
    except OSError:
        listener = None  # (someone took the port meanwhile: only the /proc check remains)
    d.listener = listener
    yield d, trusted, run
    if listener is not None:
        listener.close()


def assert_no_outbound(d) -> None:
    assert inet_connections(d.proc.pid) == []
    if d.listener is not None:
        d.listener.setblocking(False)
        with pytest.raises(BlockingIOError):
            d.listener.accept()  # nothing ever connected to the dead proxy port


def test_a_request_that_needs_approval_waits_and_is_visible(world):
    d, trusted, run = world
    asked = run.call(run_ops(LINK, reason="the owner asked for a map link"))
    assert asked == {"ok": True, "approval": 1, "text": WAITING.format(n=1) + SUMMARY}
    # What the caller sees of it:
    assert run.call({"cmd": "approvals.status", "id": 1}) == {"ok": True, "status": "pending", "text": ""}
    listed = run.call({"cmd": "approvals.list"})
    assert listed == {"ok": True, "text": "#1 pending: 1 action(s): 1× maps.link"}
    # What the bridge sees: the request with its nonce and the structured card.
    items = trusted.call({"cmd": "approvals.pending"})["items"]
    assert len(items) == 1
    item = items[0]
    assert item["id"] == 1 and item["reason"] == "the owner asked for a map link"
    assert item["summary"] == SUMMARY
    assert len(item["nonce"]) == 16 and int(item["nonce"], 16) >= 0
    assert isinstance(item["created"], float)
    assert item["card"]["who"] == "Ampi, in your chat"
    assert set(item) >= {"id", "summary", "reason", "nonce", "created", "card"}
    assert_no_outbound(d)


def test_the_hub_shows_a_pending_request(world):
    d, trusted, run = world
    run.call(run_ops(LINK))
    pending = d.call({"cmd": "hub.home"})["pending"]
    assert [(p["id"], p["kind"]) for p in pending] == [(1, "chat")]
    assert pending[0]["summary"].startswith("1 action(s): 1× maps.link")


def test_approving_runs_the_op_and_answers_the_caller(world):
    d, trusted, run = world
    run.call(run_ops(LINK))
    item = trusted.call({"cmd": "approvals.pending"})["items"][0]
    assert trusted.call({"cmd": "approvals.notified", "id": 1, "message_id": 4242}) == {"ok": True}
    assert trusted.call({"cmd": "approvals.pending"})["items"] == []  # (shown once, not again)
    decided = trusted.call({"cmd": "approvals.decide", "id": 1, "approve": True, "nonce": item["nonce"], "message_id": 4242})
    assert decided == {"ok": True, "status": "done", "text": LINK_TEXT}
    assert run.call({"cmd": "approvals.status", "id": 1}) == {"ok": True, "status": "done", "text": LINK_TEXT}
    assert run.call({"cmd": "approvals.list"}) == {"ok": True, "text": f"#1 done: 1 action(s): 1× maps.link\n   result: {LINK_TEXT}"}
    assert_no_outbound(d)


def test_rejecting_answers_the_caller_and_runs_nothing(world):
    d, trusted, run = world
    run.call(run_ops(LINK))
    item = trusted.call({"cmd": "approvals.pending"})["items"][0]
    decided = trusted.call({"cmd": "approvals.decide", "id": 1, "approve": False, "nonce": item["nonce"], "message_id": None})
    assert decided == {"ok": True, "status": "rejected", "text": "Rejected; nothing was done."}
    assert run.call({"cmd": "approvals.status", "id": 1}) == {"ok": True, "status": "rejected", "text": ""}
    assert_no_outbound(d)


def test_an_approved_request_that_fails_is_answered_as_failed(world):
    d, trusted, run = world
    asked = run.call(run_ops(DELETE))
    assert asked["ok"] is True and asked["approval"] == 1
    item = trusted.call({"cmd": "approvals.pending"})["items"][0]
    decided = trusted.call({"cmd": "approvals.decide", "id": 1, "approve": True, "nonce": item["nonce"]})
    failed = "✗ todoist.delete: Todoist isn't set up yet (TODOIST_TOKEN in /home/ampitools/env)"
    assert decided == {"ok": True, "status": "failed", "text": failed}
    assert run.call({"cmd": "approvals.status", "id": 1}) == {"ok": True, "status": "failed", "text": failed}
    assert_no_outbound(d)


def test_a_second_answer_changes_nothing(world):
    d, trusted, run = world
    run.call(run_ops(LINK))
    nonce = trusted.call({"cmd": "approvals.pending"})["items"][0]["nonce"]
    decide = {"cmd": "approvals.decide", "id": 1, "nonce": nonce}
    assert trusted.call({**decide, "approve": False})["status"] == "rejected"
    assert trusted.call({**decide, "approve": True}) == {"ok": True, "status": "rejected", "text": "Request #1 is already rejected."}
    assert run.call({"cmd": "approvals.status", "id": 1})["status"] == "rejected"


def test_forged_or_misdirected_answers_are_refused_and_the_request_stays_pending(world):
    d, trusted, run = world
    run.call(run_ops(LINK))
    nonce = trusted.call({"cmd": "approvals.pending"})["items"][0]["nonce"]
    trusted.call({"cmd": "approvals.notified", "id": 1, "message_id": 4242})
    forged = {"ok": False, "error": "unknown or forged approval button"}
    assert trusted.call({"cmd": "approvals.decide", "id": 1, "approve": True, "nonce": "0" * 16, "message_id": 4242}) == forged
    assert trusted.call({"cmd": "approvals.decide", "id": 1, "approve": True, "message_id": 4242}) == forged
    assert trusted.call({"cmd": "approvals.decide", "id": 99, "approve": True, "nonce": nonce}) == forged
    wrong_message = {"ok": False, "error": "this button isn't the approval message that was sent for this request"}
    assert trusted.call({"cmd": "approvals.decide", "id": 1, "approve": True, "nonce": nonce, "message_id": 1}) == wrong_message
    assert trusted.call({"cmd": "approvals.decide", "id": 1, "approve": True, "nonce": nonce}) == wrong_message
    assert trusted.call({"cmd": "approvals.decide", "id": "1", "approve": True, "nonce": nonce}) == {"ok": False, "error": "bad id"}
    assert run.call({"cmd": "approvals.status", "id": 1})["status"] == "pending"
    # approve must be exactly true to approve: anything else is a rejection
    assert trusted.call({"cmd": "approvals.decide", "id": 1, "approve": "yes", "nonce": nonce, "message_id": 4242})["status"] == "rejected"


def test_nobody_but_the_bridge_may_answer_or_list_what_is_pending(world):
    d, trusted, run = world
    run.call(run_ops(LINK))
    nonce = trusted.call({"cmd": "approvals.pending"})["items"][0]["nonce"]
    for who in (d, run):
        assert who.call({"cmd": "approvals.pending"}) == NOT_ADMIN
        assert who.call({"cmd": "approvals.decide", "id": 1, "approve": True, "nonce": nonce}) == NOT_ADMIN
        assert who.call({"cmd": "approvals.notified", "id": 1, "message_id": 1}) == NOT_ADMIN
    assert run.call({"cmd": "approvals.status", "id": 1})["status"] == "pending"


def test_the_pending_cap_is_ten_requests(world):
    d, trusted, run = world
    for n in range(1, 11):
        assert run.call(run_ops(LINK))["approval"] == n
    assert run.call(run_ops(LINK)) == {"ok": False, "error": "10 requests are already waiting for the owner; wait for their answer"}
    nonce = trusted.call({"cmd": "approvals.pending"})["items"][0]["nonce"]
    trusted.call({"cmd": "approvals.decide", "id": 1, "approve": False, "nonce": nonce})
    assert run.call(run_ops(LINK))["approval"] == 11  # a slot is free again


def test_an_unknown_process_asking_is_labelled_for_the_owner(world):
    d, trusted, run = world
    asked = d.call(run_ops(LINK, origin="a script I wrote"))  # from the test process: no registered run
    assert asked["ok"] is True
    item = trusted.call({"cmd": "approvals.pending"})["items"][0]
    assert item["summary"].startswith("⚠ Asked for by a script I wrote while handling outside content, not by you in chat.\n")
    assert item["card"]["who"] == "a script I wrote"
    # ... and from a run the bridge registered as a group: named by it
    trusted.call({"cmd": "runs.register", "pid": run.pid, "origin": "group:family"})
    run.call(run_ops(LINK, origin="private"))  # (what it claims does not matter)
    second = trusted.call({"cmd": "approvals.pending"})["items"][1]
    assert second["card"]["who"] == "group:family"
    assert second["summary"].startswith("⚠ Asked for by group:family while handling outside content")
