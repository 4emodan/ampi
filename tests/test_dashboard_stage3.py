"""What the dashboard's new commands (docs/adr/0001, 0002) do with the front/executor split (docs/rust/stage3-tools-front.md,
sections 3 and 4.5): a request answered twice runs once, the personal info stays in the executor, and nothing personal is
logged or quoted in an error. The same tests run in one process and over the link (AMPI_TEST_LINK=1)."""
from __future__ import annotations

import asyncio
import json
import logging

import pytest
from pause_util import Hold, executor_of
from test_abilities import agent, env, pending, writes  # noqa: F401 (fixture)
from test_dashboard_info import CARD, STREET, Maps, info  # noqa: F401 (fixture)
from test_dashboard_owner import asked, last, web  # noqa: F401 (fixture)
from test_ampi_tools import BRIDGE_PID

import ampi_tools.server as srv
from ampi_tools.ops import ToolError

DASH = 4242


def go(coro):
    return asyncio.run(coro)


async def dashboard_tap(d, ask, item, choice="approve"):
    return await ask("hub.decide", id=item["id"], choice=choice)


async def telegram_tap(d, item):
    return await d.handle({"cmd": "approvals.decide", "id": item["id"], "approve": True, "choice": "approve",
                           "nonce": item["nonce"], "message_id": None}, BRIDGE_PID)


# --- R1: a request answered twice runs once (the claim in `decide` is the guard; nothing is awaited before it starts) ----

def test_two_dashboard_taps_run_the_request_once(web):
    d, gm, store, ask = web
    item = asked(d)

    async def main():
        hold = Hold(d, "busy", nth=1)  # (a watcher's request waits for `busy` before its claim)
        first = asyncio.create_task(dashboard_tap(d, ask, item))
        await hold.held()
        second = await dashboard_tap(d, ask, item)  # the whole of the second tap: claim, run, finish
        assert second["status"] == "done"
        hold.let_go()
        return second, await first

    second, first = go(main())
    assert first["status"] == "done" and "already done" in first["text"]
    assert len(writes(gm)) == 1 and d.approvals.get(item["id"])["status"] == "done"


def test_a_dashboard_tap_and_a_telegram_tap_run_the_request_once(web):
    d, gm, store, ask = web
    item = asked(d)

    async def main():  # Telegram first, the dashboard held before its claim
        hold = Hold(d, "busy", nth=1)
        dash = asyncio.create_task(dashboard_tap(d, ask, item))
        await hold.held()
        tg = await telegram_tap(d, item)
        hold.let_go()
        return tg, await dash

    tg, dash = go(main())
    assert tg["status"] == "done" and dash["status"] == "done" and "already done" in dash["text"]
    assert len(writes(gm)) == 1


def test_a_telegram_tap_held_before_its_claim_loses_to_the_dashboard(web):
    d, gm, store, ask = web
    item = asked(d)

    async def main():
        hold = Hold(d, "busy", nth=1)
        tg = asyncio.create_task(telegram_tap(d, item))
        await hold.held()
        dash = await dashboard_tap(d, ask, item)
        hold.let_go()
        return dash, await tg

    dash, tg = go(main())
    assert dash["status"] == "done" and tg["status"] == "done" and "already done" in tg["text"]
    assert len(writes(gm)) == 1


# --- the outcome is stored in Telegram before the page is answered; an error is reported too -----------------------------

def test_an_error_of_the_answer_is_told_and_returned(web):
    d, gm, store, ask = web
    item = asked(d)

    async def refuse(*a, **k):
        raise ToolError("not allowed any more")

    d.decide = refuse
    before = len(store.unsent_notices())
    out = go(ask("hub.decide", id=item["id"], choice="approve"))
    assert not out["ok"] and "not allowed any more" in out["error"]
    assert len(store.unsent_notices()) == before + 1  # (already stored when the page got its answer)
    assert "answered in the dashboard" in last(store) and "not allowed any more" in last(store)


def test_the_answer_is_told_once_with_the_request_s_own_message(web):
    d, gm, store, ask = web
    item = asked(d)
    meta = json.loads(d.approvals.get(item["id"])["meta"])
    d.approvals.db.execute("UPDATE approvals SET meta=? WHERE id=?", (json.dumps({**meta, "where": [123, 7]}), item["id"]))
    d.approvals.db.commit()
    go(ask("hub.decide", id=item["id"], choice="approve"))
    notes = [n for n in store.unsent_notices() if "answered in the dashboard" in n["text"]]
    assert len(notes) == 1 and "Done" in notes[0]["text"]


# --- personal info: the view is built in the executor, so a card's number never crosses towards the front -------------

def seen_by_the_front(d, names):
    """Records what the executor answers to these calls (on the link: what it sends)."""
    x, out = executor_of(d), []
    for name in names:
        original = getattr(x, name)

        async def recording(*args, _original=original, **kw):
            result = await _original(*args, **kw)
            out.append(json.dumps(result))
            return result

        setattr(x, name, recording)
    return out


def test_a_card_number_and_cvc_never_cross_towards_the_front(info):
    seen = seen_by_the_front(info.d, ("info_show", "info_save", "info_delete"))
    assert info.save("card", "card-main", CARD)["ok"]
    info.save("card", "card-main", {**CARD, "label": "Groceries"}, entry="card-main")
    info.rows()
    crossing = " ".join(seen)
    assert len(seen) >= 4 and "4242424242424242" not in crossing and "4242 4242" not in crossing and "737" not in crossing
    assert "4242" in crossing  # (the last four digits)


def test_a_closed_page_never_reaches_the_executor(info):
    info.save("person", "me", {"name": "Test Person"})
    rev = info.rows()["me"]["rev"]
    calls = []
    x = executor_of(info.d)
    for name in ("info_show", "info_save", "info_delete"):
        original = getattr(x, name)

        async def counting(*args, _original=original, **kw):
            calls.append(name)
            return await _original(*args, **kw)

        setattr(x, name, counting)
    info.d.owner_edits_ask = lambda: True
    for out in (go(info.ask("hub.info")), go(info.ask("hub.infodelete", entry="me", rev=rev)),
                info.save("person", "me", {"name": "X"}, entry="me", rev=rev)):
        assert not out["ok"] and "fingerprint" in out["error"]
    assert calls == []


def test_not_set_up_is_said_before_closed(web):
    d, _, _, ask = web  # (no vault in this daemon)
    d.owner_edits_ask = lambda: True
    for cmd in ("hub.info", "hub.infosave", "hub.infodelete"):
        out = go(ask(cmd))
        assert not out["ok"] and out["error"] == "personal info isn't set up", cmd


def test_an_unexpected_error_carries_no_value(info, caplog):
    secret = "Unlikely-Value-9137"

    def boom(*a, **k):
        raise ValueError(f"bad value {secret}")

    info.vault.replace_entry = boom
    with caplog.at_level(logging.DEBUG):
        out = info.save("person", "me", {"name": secret})
    assert not out["ok"] and "personal info call failed" in out["error"] and secret not in out["error"]
    assert secret not in caplog.text and secret not in "".join(str(r.exc_info) for r in caplog.records)


def test_nothing_personal_is_logged_when_an_entry_is_saved_or_deleted(info, caplog):
    with caplog.at_level(logging.DEBUG):
        info.save("person", "mum-secret-name", {"name": "Test Person", "email": "t@example.com"})
        info.save("place", "gym", STREET)
        rev = info.rows()["mum-secret-name"]["rev"]
        go(info.ask("hub.infodelete", entry="mum-secret-name", rev=rev))
    for value in ("mum-secret-name", "t@example.com", "Test Person", "Example Street"):
        assert value not in caplog.text, value


# --- the wait for Google Maps: the entry is compared again by the write, in the same stretch ----------------------------

def test_an_entry_changed_during_the_maps_wait_is_not_overwritten(info):
    info.save("place", "gym", STREET, search=True)
    same = info.rows()["gym"]
    release = asyncio.Event()
    entered = asyncio.Event()
    original = info.maps.search

    async def slow(query, limit):
        entered.set()
        await release.wait()
        return await original(query, limit)

    info.maps.search = slow

    async def main():
        first = asyncio.create_task(info.ask(
            "hub.infosave", kind="place", name="gym", entry="gym", rev=same["rev"], search=True,
            fields={**same["fields"], "line1": "Other Street 2"}))  # (a new address: waits for Maps)
        await asyncio.wait_for(entered.wait(), 10)
        second = await info.ask("hub.infosave", kind="place", name="gym", entry="gym", rev=same["rev"], search=True,
                                fields={**same["fields"], "company": "Gym Oy"})  # (no lookup: done at once)
        release.set()
        return second, await first

    second, first = go(main())
    assert second["ok"] and second["changed"] == 1
    assert not first["ok"] and "was changed meanwhile" in first["error"]
    now = info.vault.entry("gym")["fields"]
    assert now["company"] == "Gym Oy" and now["address"]["line1"] == STREET["line1"]  # (the slower one wrote nothing)


def test_an_entry_deleted_during_the_maps_wait_stays_deleted(info):
    info.save("place", "gym", STREET)
    same = info.rows()["gym"]
    release, entered = asyncio.Event(), asyncio.Event()
    original = info.maps.search

    async def slow(query, limit):
        entered.set()
        await release.wait()
        return await original(query, limit)

    info.maps.search = slow

    async def main():
        first = asyncio.create_task(info.ask(
            "hub.infosave", kind="place", name="gym", entry="gym", rev=same["rev"],
            fields={**same["fields"], "line1": "Other Street 2"}))
        await asyncio.wait_for(entered.wait(), 10)
        gone = await info.ask("hub.infodelete", entry="gym", rev=same["rev"])
        release.set()
        return gone, await first

    gone, first = go(main())
    assert gone["ok"] and not first["ok"] and info.vault.entry("gym") is None
