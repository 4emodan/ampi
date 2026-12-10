"""The re-checks of rules R2 to R5 (docs/rust/stage3-tools-front.md, section 3) that sit where a call to the executor can have
let the world change: one behaviour test for each, so that deleting the re-check is noticed. Each test holds one named
executor call open (pause_util.Hold), lets what conflicts happen, lets go, and shows that the re-check refused. Same
tests in one process and over the link (AMPI_TEST_LINK=1).

Two re-checks cannot be tested because nothing can get between them and the check they repeat; see the end of the file."""
import asyncio
import json
from types import SimpleNamespace as NS

import pytest
from pause_util import Calls, Hold
from test_flow import ask as ask_flow, env as flow_env  # noqa: F401 (env: fixture)
from test_keeper import AGENT, SHOPPER, TASKER, activate, call, files, keeper_daemon  # noqa: F401 (keeper_daemon: fixture)
from test_pause import watch_run
from test_payment import PAY, SHOP, SUBMIT, make as make_checkout, req as checkout_req
from test_tg_write import ANNA, tgd  # noqa: F401 (tgd: fixture)
from test_ampi_tools import BRIDGE_PID

from ampi_tools import permissions as perms
from ampi_tools.keeper import ALL_WATCHERS_PENDING_CAP, WATCHER_PENDING_CAP
from ampi_tools.ops_telegram import TG_PENDING_CAP, text_hash

BRIDGE = BRIDGE_PID


def go(coro):
    return asyncio.run(coro)


def other_request(d, op):
    """What another request that got in meanwhile leaves behind: a waiting request with that op."""
    return d.approvals.add([{"op": op, "args": {}}], "another request", None)


# --- R2: "already waiting" is checked again right before the insert (chat) ---------------------------------------------

def test_two_payments_cant_both_wait(tmp_path):
    d, side, ctl = make_checkout(tmp_path)

    async def main():
        hold = Hold(d, "finalize")
        first = asyncio.create_task(d.run(checkout_req("checkout.pay", **PAY), None, origin="private"))
        await hold.held()
        other_request(d, "checkout.pay")
        hold.let_go()
        with pytest.raises(Exception, match="a payment is already waiting"):
            await first

    go(main())
    assert d.approvals.pending_count() == 1


def test_two_button_presses_cant_both_wait(tmp_path):
    d, side, ctl = make_checkout(tmp_path)
    ctl.elements["f0:20"]["label"], ctl.totals = "Book Now", []

    async def main():
        hold = Hold(d, "finalize")
        first = asyncio.create_task(d.run(checkout_req("checkout.submit", **SUBMIT), None, origin="private"))
        await hold.held()
        other_request(d, "checkout.submit")
        hold.let_go()
        with pytest.raises(Exception, match="a button press is already waiting"):
            await first

    go(main())
    assert d.approvals.pending_count() == 1


def test_two_bookings_cant_both_wait(flow_env):  # noqa: F811
    d, site, phone, _ = flow_env

    async def main():
        hold = Hold(d, "finalize")
        from ampi_tools.ops import validate
        from test_flow import DAY
        args = {"flow": "class", "flow_date": DAY, "flow_time": "18:30"}
        run_first = asyncio.create_task(d.run(validate([{"op": "checkout.flow", "args": args}]), None, origin="private"))
        await hold.held()
        other_request(d, "checkout.flow")
        hold.let_go()
        with pytest.raises(Exception, match="a booking is already waiting"):
            await run_first

    go(main())
    assert d.approvals.pending_count() == 1


# --- R2: a watcher's caps are checked again right before its request is recorded --------------------------------------

def hold_a_watcher_request(d, h, prefill_who, n_prefill):
    """The watcher's request is held after its card is made; `n_prefill` requests of `prefill_who` arrive meanwhile."""
    async def main():
        hold = Hold(d, "card")
        first = asyncio.create_task(watch_run(d, h, "run1:add"))
        await hold.held()
        for i in range(n_prefill):
            d.approvals.add([{"op": "todoist.add", "args": {"content": f"x{i}"}}], "a request of a watcher", None,
                            kind="watch.action", meta={"watcher": prefill_who})
        hold.let_go()
        return await first
    return go(main())


def test_the_watchers_own_cap_is_checked_again_before_its_request_is_recorded(keeper_daemon):  # noqa: F811
    d, td = keeper_daemon
    h = activate(d, TASKER, "ask")
    out = hold_a_watcher_request(d, h, "personal/tasker", WATCHER_PENDING_CAP)
    assert not out["ok"] and f"{WATCHER_PENDING_CAP} requests of this watcher are already waiting" in out["error"]
    assert d.approvals.watcher_pending("personal/tasker") == WATCHER_PENDING_CAP


def test_the_cap_of_all_watchers_is_checked_again_before_a_request_is_recorded(keeper_daemon):  # noqa: F811
    d, td = keeper_daemon
    h = activate(d, TASKER, "ask")
    out = hold_a_watcher_request(d, h, "personal/another", ALL_WATCHERS_PENDING_CAP)
    assert not out["ok"] and f"{ALL_WATCHERS_PENDING_CAP} watcher requests are already waiting" in out["error"]
    assert d.approvals.watcher_pending() == ALL_WATCHERS_PENDING_CAP


# --- R2: a watcher that was paused meanwhile gets no new request --------------------------------------------------------

def test_a_watcher_paused_while_its_request_is_prepared_leaves_no_request(keeper_daemon):  # noqa: F811
    d, td = keeper_daemon
    h = activate(d, TASKER, "ask")

    async def main():
        hold = Hold(d, "card")
        first = asyncio.create_task(watch_run(d, h, "run1:add"))
        await hold.held()
        assert (await d.handle({"cmd": "watch.status", "profile": "personal", "name": "tasker", "status": "paused"}, BRIDGE))["ok"]
        hold.let_go()
        return await first

    out = go(main())
    assert not out["ok"] and d.approvals.watcher_pending() == 0
    assert call(d, {"cmd": "watch.audit", "profile": "personal", "name": "tasker"})["items"] == []


# --- R2: a payment that is already waiting stops a watcher's payment ---------------------------------------------------

def test_a_payment_that_got_in_meanwhile_stops_a_watchers_payment(tmp_path):
    d, side, ctl = make_checkout(tmp_path)
    from ampi_tools.keeper import Keeper
    d.keeper = Keeper(tmp_path / "w.sqlite3")
    h = activate(d, SHOPPER.replace("https://tickets.example", SHOP), "ask", name="shopper")
    d.keeper.checkout_sessions[ctl.session] = ("personal", "shopper", SHOP)
    origin = f"watcher:personal/shopper@{h[:12]}#buy"

    async def main():
        hold = Hold(d, "card")
        first = asyncio.create_task(d.run(checkout_req("checkout.pay", **PAY), None, origin=origin))
        await hold.held()
        other_request(d, "checkout.pay")  # (the owner's own chat asked to pay while the watcher's request was made ready)
        hold.let_go()
        with pytest.raises(Exception, match="a payment is already waiting"):
            await first

    go(main())
    assert d.approvals.watcher_pending() == 0 and d.approvals.pending_count() == 1


def test_a_watcher_pays_one_purchase_at_a_time(tmp_path):
    """Why the weekly and monthly counts need no second look before the audit row: two payments of one watcher can't be
    in flight together (the counts only change with a payment of that very watcher)."""
    d, side, ctl = make_checkout(tmp_path)
    from ampi_tools.keeper import Keeper
    d.keeper = Keeper(tmp_path / "w.sqlite3")
    h = activate(d, SHOPPER.replace("https://tickets.example", SHOP), "ask", name="shopper")
    d.keeper.checkout_sessions[ctl.session] = ("personal", "shopper", SHOP)
    origin = f"watcher:personal/shopper@{h[:12]}#buy"

    async def main():
        hold = Hold(d, "checkout_session")
        first = asyncio.create_task(d.run(checkout_req("checkout.pay", **PAY), None, origin=origin))
        await hold.held()
        with pytest.raises(Exception, match="another payment of this watcher is in progress"):
            await d.run(checkout_req("checkout.pay", **PAY), None, origin=origin)
        hold.let_go()
        return await first

    assert go(main()).get("approval")


# --- R4: the last check is the latest, also for a watcher -----------------------------------------------------------------

READER = '''
name = "reader"
description = "Reads the tasks"

[[triggers]]
type = "time.every"
minutes = 60

[[steps]]
id = "look"
type = "adapter"
op = "todoist.tasks"
args = { filter = "today" }
'''


def test_a_watchers_read_is_refused_when_the_owner_switched_it_off_meanwhile(keeper_daemon):  # noqa: F811
    d, td = keeper_daemon
    h = activate(d, READER, "all", name="reader")

    async def main():
        hold, executed = Hold(d, "resolve_read"), Calls(d, "execute")
        first = asyncio.create_task(d.handle({
            "cmd": "watch.run", "origin": f"watcher:personal/reader@{h[:12]}", "step": "look",
            "ops": [{"op": "todoist.tasks", "args": {"filter": "today"}}], "ttl_seconds": 1800}, BRIDGE))
        await hold.held()
        d.permissions.apply(perms.watcher_scope("personal", "reader"), {"todoist.tasks": ["default", "off"]}, "test")
        hold.let_go()
        return await first, executed

    out, executed = go(main())
    assert not out["ok"] and "switched todoist.tasks off for this watcher" in out["error"]
    assert len(executed) == 0


# --- R5: the note of a request that wasn't recorded after all is taken back, and only that note ------------------------

def notes(store):
    return store.db.execute("SELECT COUNT(*) FROM writes WHERE status='requested'").fetchone()[0]


def tell_async(d, text, pid=501):
    return d.handle({"cmd": "run", "ops": [{"op": "telegram.send", "args": {"chat": "Anna K", "text": text}}]}, pid)


def test_the_note_of_a_chat_request_that_is_refused_at_the_add_is_taken_back_and_no_other(tgd):  # noqa: F811
    d, client, store = tgd()

    async def main():
        assert (await tell_async(d, "first text")).get("approval")  # (waits: its note stays)
        assert notes(store) == 1
        hold = Hold(d, "requested", after=True)  # (the note is written; the front hasn't heard yet)
        second = asyncio.create_task(tell_async(d, "second text"))
        await hold.held()
        assert notes(store) == 2
        for _ in range(TG_PENDING_CAP - 1):  # (the cap of waiting Telegram requests fills up meanwhile)
            d.approvals.add([{"op": "telegram.send", "args": {}}], "another", None)
        hold.let_go()
        return await second

    out = go(main())
    assert not out["ok"] and f"{TG_PENDING_CAP} Telegram requests are already waiting" in out["error"]
    assert notes(store) == 1  # the earlier request's note stays, the refused one's is gone
    assert store.duplicate(ANNA.id, text_hash(ANNA.id, "first text"))
    assert not store.duplicate(ANNA.id, text_hash(ANNA.id, "second text"))


TELLER = '''
name = "teller"
description = "Says something to Anna"

[[triggers]]
type = "manual"

[[steps]]
id = "say"
type = "adapter"
op = "telegram.send"
args = { chat = "Anna K", text = "hello" }
'''


def say(d, h, key, text):
    return d.handle({"cmd": "watch.run", "origin": f"watcher:personal/teller@{h[:12]}", "step": "say", "idem_key": key,
                     "ops": [{"op": "telegram.send", "args": {"chat": "Anna K", "text": text}}], "ttl_seconds": 1800},
                    BRIDGE)


def test_the_note_of_a_watchers_request_that_is_refused_at_the_add_is_taken_back_and_no_other(tgd, tmp_path):  # noqa: F811
    from ampi_tools.keeper import Keeper
    d, client, store = tgd()
    d.keeper = Keeper(tmp_path / "w.sqlite3")
    h = activate(d, TELLER, "ask", name="teller")

    async def main():
        first = await say(d, h, "run1:say", "hello")
        assert first.get("approval") and notes(store) == 1
        hold = Hold(d, "requested", after=True)
        second = asyncio.create_task(say(d, h, "run2:say", "hello again"))
        await hold.held()
        assert notes(store) == 2
        for _ in range(WATCHER_PENDING_CAP - 1):  # (this watcher's cap fills up meanwhile)
            d.approvals.add([{"op": "telegram.send", "args": {}}], "another", None, kind="watch.action",
                            meta={"watcher": "personal/teller"})
        hold.let_go()
        return await second

    out = go(main())
    assert not out["ok"] and "of this watcher are already waiting" in out["error"]
    assert notes(store) == 1
    assert store.duplicate(ANNA.id, text_hash(ANNA.id, "hello"))
    assert not store.duplicate(ANNA.id, text_hash(ANNA.id, "hello again"))
