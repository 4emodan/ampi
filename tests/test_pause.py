"""Pause tests for section 3 of docs/rust/stage3-tools-front.md: one test per row of the table of "where a call splits
something that is atomic today". Each holds one named executor call open (pause_util.Hold), lets a conflicting request or
answer arrive meanwhile, then lets go, and checks that the rule named in the row did its work. The same tests run in one
process and over the link (AMPI_TEST_LINK=1)."""
import asyncio
import base64
import os
from types import SimpleNamespace

import pytest
from pause_util import Calls, Hold, executor_of
from test_attach import att, op as attach_op, staged  # noqa: F401 (att: fixture)
from test_connect import FakeGmail, acme  # noqa: F401 (acme: fixture)
from test_device import SETTINGS, WOLT, phone  # noqa: F401 (phone: fixture)
from test_keeper import AGENT, TASKER, activate, call, keeper_daemon, propose, files  # noqa: F401 (keeper_daemon: fixture)
from test_tg_write import tgd  # noqa: F401 (tgd: fixture)
from test_ampi_tools import BRIDGE_PID, tools, writes  # noqa: F401 (tools: fixture)

from ampi_tools import hub_data, ops_attach
from ampi_tools import ops_connect as oc
from ampi_tools.ops import MAX_PENDING

BRIDGE = BRIDGE_PID


def go(coro):
    return asyncio.run(coro)


def run_req(d, ops, pid=1):
    return d.handle({"cmd": "run", "ops": ops}, pid)


ADD = {"op": "todoist.add", "args": {"content": "Buy milk"}}


# --- 366→391 mode check, then the module checks: a mode gets stricter meanwhile (R4) ---------------------------------

def test_a_mode_made_stricter_while_the_request_is_resolved_still_refuses(tools):
    d, td, _ = tools()

    async def main():
        hold, executed = Hold(d, "resolve_run"), Calls(d, "execute")
        task = asyncio.create_task(run_req(d, [ADD]))
        await hold.held()
        d.permissions.apply("chat", {"todoist.add": ["default", "off"]}, "test")
        hold.let_go()
        return await task, executed

    resp, executed = go(main())
    assert not resp["ok"] and "switched todoist.add off" in resp["error"]
    assert len(executed) == 0 and writes(td) == []


# --- 435-458 "does it ask": a mode changes while the loop runs (the loop changes nothing; R4) -----------------------------

def test_a_mode_made_stricter_while_deciding_whether_to_ask_still_refuses(tools):
    d, td, _ = tools()

    async def main():
        hold, executed = Hold(d, "fact"), Calls(d, "execute")
        task = asyncio.create_task(run_req(d, [ADD]))
        await hold.held()
        d.permissions.apply("chat", {"todoist.add": ["default", "off"]}, "test")
        hold.let_go()
        return await task, executed

    resp, executed = go(main())
    assert not resp["ok"] and "switched todoist.add off" in resp["error"]
    assert len(executed) == 0 and writes(td) == []


# --- 417→509 connect; 460→509 caps: two requests pass the same cap (R2) ------------------------------------------------

def test_two_requests_cant_both_pass_the_cap_of_waiting_requests(tools):
    d, td, _ = tools()
    for n in range(MAX_PENDING - 1):
        d.approvals.add([{"op": "todoist.add", "args": {"content": f"waiting {n}"}}], f"request {n}", None)

    async def main():
        hold = Hold(d, "finalize")
        first = asyncio.create_task(run_req(d, [{"op": "todoist.add", "args": {"content": "first"}}], pid=2))
        await hold.held()
        second = await run_req(d, [{"op": "todoist.add", "args": {"content": "second"}}], pid=2)
        hold.let_go()
        return await first, second

    first, second = go(main())
    assert second["ok"] and second["approval"]  # (the one that got to the cap first)
    assert first == {"ok": False, "error": f"{MAX_PENDING} requests are already waiting for the owner; wait for their answer"}
    assert d.approvals.pending_count() == MAX_PENDING


def test_two_requests_cant_both_ask_to_connect_an_account(tools, acme):  # noqa: F811
    acme()
    d, _, _ = tools()
    s = d.services
    s.gmail_client = FakeGmail()
    s.connector = oc.Connector(lambda t: None)
    connect = [{"op": "signin.connect", "args": {"account": "acme"}}]

    async def main():
        hold = Hold(d, "finalize")
        first = asyncio.create_task(run_req(d, connect))
        await hold.held()
        second = await run_req(d, connect)
        hold.let_go()
        return await first, second

    first, second = go(main())
    assert second["ok"] and second["approval"]
    assert not first["ok"] and "already waiting" in first["error"]
    assert d.approvals.pending_count() == 1


# --- ops_telegram 422→513 duplicate text (R5) ------------------------------------------------------------------------

def test_two_identical_telegram_messages_dont_both_wait(tgd):
    d, client, store = tgd()

    async def main():
        hold = Hold(d, "finalize")
        send = [{"op": "telegram.send", "args": {"chat": "Anna K", "text": "see you at noon"}}]
        first = asyncio.create_task(run_req(d, send, pid=501))
        await hold.held()
        second = await run_req(d, send, pid=501)
        hold.let_go()
        return await first, second

    first, second = go(main())
    assert second.get("approval") and not first.get("approval") and not first["ok"]
    assert d.approvals.pending_count() == 1 and client.sent == []


# --- 420→422 attach cap, then the sweep: a file is deleted before its row exists --------------------------------------

def test_the_sweep_spares_a_file_whose_request_isnt_recorded_yet(att):  # noqa: F811
    d, state, _ = att

    async def main():
        hold = Hold(d, "finalize")
        task = asyncio.create_task(run_req(d, [attach_op()]))
        await hold.held()
        await d.x.sweep(keep=[])  # what the periodic cleanup does: nothing waits for the file yet
        assert len(staged(d)) == 1
        hold.let_go()
        return await task

    resp = go(main())
    assert resp["ok"] and resp.get("approval") and len(staged(d)) == 1
    assert d.approvals.pending_count() == 1


# --- 695→696, 1105→1106 busy, then claim: a scenario starts in between --------------------------------------------------

def test_a_scenario_that_starts_after_the_busy_check_is_caught_at_execute(tools):
    d, td, _ = tools()
    d.services.flows = SimpleNamespace(busy=False, running=False, stuck="")
    d.approvals.add([{"op": "checkout.status", "args": {}}], "check the page", None)
    (row,) = d.approvals.unnotified()

    async def main():
        hold = Hold(d, "device_check")  # (after the busy check and the claim, before execute)
        task = asyncio.create_task(d.handle({"cmd": "approvals.decide", "id": row["id"], "approve": True,
                                             "nonce": row["nonce"], "message_id": None}, BRIDGE))
        await hold.held()
        d.services.flows.busy = True  # a scenario started meanwhile
        hold.let_go()
        return await task

    out = go(main())
    assert out["status"] == "failed" and out["text"] == "Not done: a scenario is using the checkout browser right now; wait until it is done"
    assert d.approvals.get(row["id"])["status"] == "failed"


# --- 696→719 claim, device check, execute: "stop everything" lands after refuse (R4) ---------------------------------------

def test_a_switch_off_after_the_claim_still_stops_the_approved_action(tools):
    d, td, _ = tools()
    asked = go(run_req(d, [ADD], pid=2))  # (an unknown process: asks)
    assert asked["approval"]
    (row,) = d.approvals.unnotified()

    async def main():
        hold, executed = Hold(d, "device_check"), Calls(d, "execute")
        task = asyncio.create_task(d.handle({"cmd": "approvals.decide", "id": row["id"], "approve": True,
                                             "nonce": row["nonce"], "message_id": None}, BRIDGE))
        await hold.held()
        d.permissions.apply("chat", {"todoist.add": ["default", "off"]}, "test")
        hold.let_go()
        return await task, executed

    out, executed = go(main())
    assert out["status"] == "failed" and out["text"].startswith("Not done: the owner switched todoist.add off")
    assert len(executed) == 0 and writes(td) == []


# --- 1439/1448→1552, 1591→1614 key and limits of a watcher (R2) -----------------------------------------------------------

def watch_run(d, h, key, step="add", name="tasker"):
    return d.handle({"cmd": "watch.run", "origin": f"watcher:personal/{name}@{h[:12]}", "step": step, "idem_key": key,
                     "ops": [{"op": "todoist.add", "args": {"content": "Buy milk", "project": "Work"}}],
                     "ttl_seconds": 1800}, BRIDGE)


def test_the_same_idempotency_key_never_acts_twice_even_when_two_arrive_together(keeper_daemon):  # noqa: F811
    d, td = keeper_daemon
    h = activate(d, TASKER, "all")

    async def main():
        hold = Hold(d, "resolve_write")
        first = asyncio.create_task(watch_run(d, h, "run1:add"))
        await hold.held()
        second = await watch_run(d, h, "run1:add")  # (the key isn't in the audit log yet)
        hold.let_go()
        return await first, second

    first, second = go(main())
    assert second["ok"] and not second.get("replay") and first["ok"] and first["replay"]
    assert [w for w in writes(td) if w == ("POST", "/tasks")] == [("POST", "/tasks")]


def test_the_daily_action_limit_holds_when_two_actions_arrive_together(keeper_daemon):  # noqa: F811
    d, td = keeper_daemon
    h = activate(d, TASKER + "\n[limits]\nactions_per_day = 1\n", "all")

    async def main():
        hold = Hold(d, "resolve_write")
        first = asyncio.create_task(watch_run(d, h, "run1:add"))
        await hold.held()
        second = await watch_run(d, h, "run2:add")
        hold.let_go()
        return await first, second

    first, second = go(main())
    assert second["ok"] and not first["ok"] and "daily action limit" in first["error"]
    assert [w for w in writes(td) if w == ("POST", "/tasks")] == [("POST", "/tasks")]


# --- 1614→1622 approval, note, audit row: a second approval for one key; an audit row stuck at "requested" (R3, R5) -----------

def test_one_idempotency_key_gets_one_approval_and_its_audit_row_is_linked(keeper_daemon):  # noqa: F811
    d, td = keeper_daemon
    h = activate(d, TASKER, "ask")

    async def main():
        hold = Hold(d, "card")
        first = asyncio.create_task(watch_run(d, h, "run1:add"))
        await hold.held()
        second = await watch_run(d, h, "run1:add")
        hold.let_go()
        return await first, second

    first, second = go(main())
    assert second["approval"] and first["replay"] and first["approval"] == second["approval"]
    waiting = [r for r in d.approvals.recent(50) if r["status"] == "pending" and r.get("kind") == "watch.action"]
    assert len(waiting) == 1
    audit = call(d, {"cmd": "watch.audit", "profile": "personal", "name": "tasker"})["items"]
    assert len(audit) == 1 and audit[0]["status"] == "requested" and audit[0]["approval_id"] == waiting[0]["id"]


# --- 1247, 1259-1340 proposal: a proposal replaced twice -----------------------------------------------------------------------

def test_two_proposals_of_one_watcher_leave_one_waiting(keeper_daemon):  # noqa: F811
    d, td = keeper_daemon

    async def main():
        hold = Hold(d, "resolve_routes")
        first = asyncio.create_task(d.handle({"cmd": "watch.propose", "profile": "personal", "name": "tasker",
                                              "files": files(TASKER), "request": "a", "requester": "x", "test_text": "t"}, BRIDGE))
        await hold.held()
        second = await d.handle({"cmd": "watch.propose", "profile": "personal", "name": "tasker",
                                 "files": files(TASKER, desc="Other"), "request": "b", "requester": "x", "test_text": "t"}, BRIDGE)
        hold.let_go()
        return await first, second

    first, second = go(main())
    assert first["ok"] and second["ok"] and first["approval"] != second["approval"]
    waiting = [r for r in d.approvals.recent(50) if r["status"] == "pending" and r.get("kind") == "watch.activate"]
    assert [r["id"] for r in waiting] == [first["approval"]]  # the later one to be stored replaced the earlier
    assert d.approvals.get(second["approval"])["status"] == "expired"


# --- phone modes: phone_set, ask_device, _decide_device -------------------------------------------------------------------------

RULES = {"apps": {WOLT: "ask", SETTINGS: "ask"}}


def phone_set(d, changes):
    return hub_data.answer(d, "hub.phoneset", {"changes": changes})


def test_an_approval_cant_overwrite_a_phone_mode_just_made_stricter(phone):  # noqa: F811
    d, p = phone(rules=RULES)
    d.owner_edits_ask = lambda: True  # as while approvals need the owner's fingerprint (as main's own tests do)
    out = go(phone_set(d, {WOLT: ["ask", "full"]}))  # looser: asks in Telegram
    (item,) = [i for i in d.approvals.unnotified() if "Let Ampi do more" in i["summary"]]

    async def main():
        hold = Hold(d, "device_modes")
        stricter = asyncio.create_task(phone_set(d, {WOLT: ["ask", "off"]}))  # written at once, then confirmed by the executor
        await hold.held()
        approved = await d.handle({"cmd": "approvals.decide", "id": item["id"], "approve": True, "nonce": item["nonce"],
                                   "message_id": 9}, BRIDGE)
        hold.let_go()
        return await stricter, approved

    stricter, approved = go(main())
    assert out["approval"] and stricter["changed"] == 1
    assert approved["status"] == "failed" and "meanwhile" in approved["text"]
    assert hub_data.phone_now(d, WOLT) == "off" and executor_of(d).services.device_side.rules.mode(WOLT) == "off"


def test_the_hub_answers_a_stricter_phone_mode_only_after_the_executor_has_it(phone):  # noqa: F811
    d, p = phone(rules=RULES)

    async def main():
        hold = Hold(d, "device_modes")
        task = asyncio.create_task(phone_set(d, {WOLT: ["ask", "off"]}))
        await hold.held()
        await asyncio.sleep(0.05)
        answered_early = task.done()
        hold.let_go()
        return answered_early, await task

    answered_early, out = go(main())
    assert not answered_early and out["changed"] == 1
    assert executor_of(d).services.device_side.rules.mode(WOLT) == "off"


# --- hub set_, stop, resume, ask_settings: the page is out of date ---------------------------------------------------------------

def test_a_page_is_one_consistent_read_after_the_executor_has_answered(tools):
    d, _, _ = tools()

    async def main():
        hold = Hold(d, "flows")
        page = asyncio.create_task(hub_data.answer(d, "hub.abilities", {"scope": "chat"}))
        await hold.held()
        hub_data.set_(d, "chat", {"changes.*": ["default", "ask"]})  # lands while the page waits for the booking scripts
        hold.let_go()
        return await page

    page = go(main())
    assert page["changes"] == "ask"
    row = next(r for a in page["adapters"] for r in a["ops"] if r["op"] == "todoist.add")
    assert row["mode"] == "default"  # (the modes in the rows are read in the same stretch as `changes`)
