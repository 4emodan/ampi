"""Section 4.4 of docs/rust/stage3-tools-front.md: which reply is masked, and how. One check per row of the table, each with
a personal value stored in the owner's directory (an email address, a card number). What is stored in the databases is
never masked. The same tests run in one process and over the link (AMPI_TEST_LINK=1)."""
import asyncio
import json
import os

import httpx
import pytest
from pause_util import executor_of
from test_payment import CARD, PROFILE, make

from ampi_tools import hub_data
from ampi_tools.keeper import Keeper
from ampi_tools.meta import register_secret
from ampi_tools.ops_social_session import MAX_SOCIAL_TEXT
from ampi_tools.todoist import Todoist

EMAIL = PROFILE["email"]
BRIDGE = 4242


def go(coro):
    return asyncio.run(coro)


@pytest.fixture
def d(tmp_path):
    def tasks(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/projects"):
            return httpx.Response(200, json={"results": [{"id": "p", "name": "Inbox"}], "next_cursor": None})
        if request.url.path.endswith("/sections"):
            return httpx.Response(200, json={"results": [], "next_cursor": None})
        item = {"id": "1", "content": f"pay {CARD} for {EMAIL}", "project_id": "p", "section_id": None, "priority": 4,
                "labels": [], "due": None, "description": ""}
        return httpx.Response(200, json={"results": [item], "next_cursor": None})

    daemon, side, _ = make(tmp_path)
    daemon.services.todoist_client = Todoist("tok", httpx.AsyncClient(transport=httpx.MockTransport(tasks)))
    daemon.keeper = Keeper(tmp_path / "w.sqlite3")

    async def trusted(pid):
        return pid == BRIDGE

    daemon.trusted = trusted
    daemon.runs.origin_of = lambda pid: "private" if pid == 1 else "unknown"
    return daemon


# --- run, watch.run: by the level of the ops; a social run's text is clipped after masking ------------------------------

def test_run_replies_are_masked_by_the_level_of_the_ops(d):
    out = go(d.handle({"cmd": "run", "ops": [{"op": "todoist.tasks", "args": {}}]}, 1))
    assert out["ok"] and CARD not in out["text"] and EMAIL in out["text"]  # light: the stored card numbers only
    mask = d.x.mask_reply
    reply = {"ok": True, "text": f"near {EMAIL}, card {CARD}"}
    assert EMAIL in go(mask(dict(reply), ["gmail.read"]))["reply"]["text"]  # her own emails stay readable
    for ops in (["maps.search"], ["checkout.status"], ["signin.status"]):
        masked = go(mask(dict(reply), ops))["reply"]["text"]
        assert EMAIL not in masked and CARD not in masked, ops
    assert EMAIL in go(mask(dict(reply), ["info.collect"]))["reply"]["text"]  # the approved reveal


def test_a_social_runs_text_is_clipped_after_it_is_masked(d):
    text = "a" * (MAX_SOCIAL_TEXT - 8) + CARD  # (cut first, 8 digits of the card would be left)
    out = go(d.x.mask_reply({"ok": True, "text": text}, ["igweb.feed"], True))["reply"]["text"]
    assert CARD[:8] not in out and "[cut here" not in out


# --- every ToolError text: redacted, then "all"; any other error: redacted only --------------------------------------------

def test_a_tool_error_is_masked_to_the_strictest_level(d):
    out = go(d.handle({"cmd": "run", "ops": [{"op": "gmail.read", "args": {"id": EMAIL}}]}, 1))
    assert not out["ok"] and "bad id" in out["error"] and EMAIL not in out["error"]


def test_any_other_error_is_only_redacted(d):
    register_secret("SECRET-TOKEN-1234567")

    async def boom(*args, **kw):
        raise RuntimeError(f"boom {EMAIL} SECRET-TOKEN-1234567")

    executor_of(d).execute = boom
    out = go(d.handle({"cmd": "run", "ops": [{"op": "maps.link", "args": {"query": "x"}}]}, 1))
    assert not out["ok"] and "RuntimeError: boom" in out["error"]
    assert "SECRET-TOKEN-1234567" not in out["error"] and EMAIL in out["error"]  # (not the strictest level)


# --- approvals.list, approvals.status: the texts, "all" -----------------------------------------------------------------------

def test_approvals_list_and_status_are_masked_to_the_strictest_level(d):
    aid = d.approvals.add([{"op": "todoist.add", "args": {"content": "x"}}], f"Send a note to {EMAIL}", None)
    d.approvals.claim(aid, "approved")
    d.approvals.finish(aid, "done", f"Sent to {EMAIL}")
    listed = go(d.handle({"cmd": "approvals.list"}, 1))["text"]
    status = go(d.handle({"cmd": "approvals.status", "id": aid}, 1))["text"]
    assert "#%d done" % aid in listed and EMAIL not in listed and EMAIL not in status and status
    assert d.approvals.get(aid)["result"] == f"Sent to {EMAIL}"  # what is stored is never masked


# --- hub: pending requests, activity (arguments, result, details), chat requests: "all", cut to length first ------------------

def test_the_hub_masks_pending_requests_activity_and_chat_requests(d):
    pending_id = d.approvals.add([{"op": "todoist.add", "args": {"content": "x"}}], f"Add a task for {EMAIL}\n" + "y" * 600, None)
    done_id = d.approvals.add([{"op": "todoist.add", "args": {"content": "x"}}], f"Mail to {EMAIL}", None)
    d.approvals.claim(done_id, "approved")
    d.approvals.finish(done_id, "done", f"Sent to {EMAIL}")
    d.keeper.audit_add("personal", "sorter", "a" * 64, None, "step", "todoist.add", f"add a task for {EMAIL}", None, "done")
    d.keeper.audit_update(1, "done", f"added for {EMAIL}")
    page = go(hub_data.answer(d, "hub.activity", {}))
    shown = json.dumps(page, ensure_ascii=False)
    assert EMAIL not in shown and page["pending"] and page["chat"] and page["watchers"]
    assert all(len(p["summary"]) <= 430 for p in page["pending"])  # (cut first, then masked)
    home = go(hub_data.answer(d, "hub.home", {}))
    assert EMAIL not in json.dumps(home, ensure_ascii=False) and home["pending"] and home["recent"]
    assert d.approvals.get(pending_id)["summary"].count(EMAIL) == 1  # (stored as it was)


# --- approvals.pending, approvals.decide, everything else: not masked, on purpose (the owner's own chat) --------------------

def test_the_owners_own_chat_is_not_masked(d):
    d.approvals.add([{"op": "todoist.add", "args": {"content": "x"}}], f"Send a note to {EMAIL}", None)
    items = go(d.handle({"cmd": "approvals.pending"}, BRIDGE))["items"]
    assert EMAIL in items[0]["summary"]


# --- hub.request (a request in full) and hub.decide (its answer): "all" (the rows new with docs/adr/0001) ------------------------

def test_the_dashboards_request_and_answer_are_masked_to_the_strictest_level(d):
    aid = d.approvals.add([{"op": "todoist.add", "args": {"content": "x"}}], f"Add a task for {EMAIL}", None)
    d.approvals.db.execute("UPDATE approvals SET reason=? WHERE id=?", (f"because of {EMAIL}", aid))
    d.approvals.db.commit()
    page = go(hub_data.answer(d, "hub.request", {"id": aid}))
    assert page["ok"] and page["status"] == "pending" and page["buttons"]
    assert EMAIL not in json.dumps(page, ensure_ascii=False) and page["summary"] and page["reason"]
    assert d.approvals.get(aid)["summary"].count(EMAIL) == 1  # (stored as it was)

    async def decided(*args, **kw):
        return {"ok": True, "status": "done", "text": f"Added for {EMAIL}"}

    d.decide = decided
    out = go(d.hub_cmd("hub.decide", {"id": aid, "choice": "approve"}))
    assert out["status"] == "done" and out["text"] and EMAIL not in json.dumps(out, ensure_ascii=False)
