"""A stricter setting can't be overtaken (docs/rust/stage3-tools-front.md, section 3): on main the device check and the run
were one stretch; with the executor behind a link the front is told "this app is on full", the owner switches it off, and
`execute` must still refuse. `execute` judges again, in the same stretch as the run. Same tests in one process and over
the link (AMPI_TEST_LINK=1)."""
import asyncio

import pytest
from pause_util import Hold
from test_device import SETTINGS, WOLT, phone  # noqa: F401 (phone: fixture)
from test_payment import SHOP, make as make_checkout, req as checkout_req  # noqa: F401
from test_tg_write import ANNA, tgd  # noqa: F401 (tgd: fixture)
from test_ampi_tools import BRIDGE_PID

from ampi_tools import hub_data
from ampi_tools.ops import ToolError

BRIDGE = BRIDGE_PID
RULES = {"apps": {WOLT: "full", SETTINGS: "ask"}}
OPEN = {"op": "device.open", "args": {"app": WOLT}}


def go(coro):
    return asyncio.run(coro)


def phone_set(d, changes):
    return hub_data.answer(d, "hub.phoneset", {"changes": changes})


def ask_open(d, pid=501):
    return d.handle({"cmd": "run", "ops": [OPEN]}, pid)


# --- auto: what the front was told, and what is true when the run starts ----------------------------------------------

def test_an_app_switched_off_after_the_answer_is_still_not_opened(phone):  # noqa: F811
    d, p = phone(rules=RULES)

    async def main():
        hold = Hold(d, "fact", after=True)  # (the executor has said "no need to ask"; the front hasn't heard yet)
        task = asyncio.create_task(ask_open(d))
        await hold.held()
        await phone_set(d, {WOLT: ["full", "off"]})
        hold.let_go()
        return await task

    out = go(main())
    assert not out["ok"] and "is off for Ampi" in out["error"]
    assert p.acted() == []


def test_an_app_set_to_ask_after_the_answer_is_not_opened_without_asking(phone):  # noqa: F811
    d, p = phone(rules=RULES)

    async def main():
        hold = Hold(d, "fact", after=True)
        task = asyncio.create_task(ask_open(d))
        await hold.held()
        await phone_set(d, {WOLT: ["full", "ask"]})
        hold.let_go()
        return await task

    out = go(main())
    assert not out["ok"] and "settings changed just now" in out["error"]
    assert p.acted() == [] and d.approvals.pending_count() == 0


def test_an_app_that_was_already_on_ask_still_runs_when_the_owner_approved(phone):  # noqa: F811
    """The answer "asks" stays "asks": nothing got stricter, so an approved request goes on."""
    d, p = phone(rules={"apps": {WOLT: "ask"}})
    assert go(ask_open(d))["approval"]
    (item,) = d.approvals.unnotified()
    out = go(d.handle({"cmd": "approvals.decide", "id": item["id"], "approve": True, "nonce": item["nonce"],
                       "message_id": None}, BRIDGE))
    assert out["status"] == "done" and len(p.acted()) == 1


def test_a_telegram_permission_revoked_after_the_answer_is_not_used(tgd):  # noqa: F811
    d, client, store = tgd()
    store.grant(ANNA.id, "send", "Anna K")

    async def main():
        hold = Hold(d, "fact", after=True)
        task = asyncio.create_task(d.handle({"cmd": "run", "ops": [
            {"op": "telegram.send", "args": {"chat": "Anna K", "text": "see you at noon"}}]}, 501))
        await hold.held()
        store.revoke(ANNA.id, "send")
        hold.let_go()
        return await task

    out = go(main())
    assert not out["ok"] and "settings changed just now" in out["error"]
    assert client.sent == []
    assert store.db.execute("SELECT COUNT(*) FROM writes WHERE status='sent' OR auto=1").fetchone()[0] == 0


def test_a_site_permission_taken_away_after_the_lookup_is_not_used():
    import tempfile
    from pathlib import Path
    with tempfile.TemporaryDirectory() as tmp:
        d, side, ctl = make_checkout(Path(tmp))
        side.vault.grant(SHOP, ["email"])
        fills = [{"ref": "f0:4", "field": "email"}]

        async def main():
            x = d.x
            job = (await x.validate(1, ops=checkout_req("checkout.fill", fills=fills)))["job"]
            view = (await x.resolve_run(job, "private"))["view"]
            assert view[0]["args"]["resolved"]["granted"] is True
            side.vault.db.execute("DELETE FROM grants")
            side.vault.db.commit()
            with pytest.raises(ToolError, match="permission for this site is gone"):
                await x.execute(job, mode="auto")

        go(main())
        assert [c for c in ctl.calls if c["cmd"] == "fill"] == []


# --- approved: an app on the phone made stricter since the owner was asked ----------------------------------------------

def test_an_app_switched_off_while_the_owner_decided_is_not_opened(phone):  # noqa: F811
    d, p = phone(rules={"apps": {WOLT: "ask"}})
    assert go(ask_open(d))["approval"]
    (item,) = d.approvals.unnotified()

    async def main():
        hold = Hold(d, "device_check", after=True)  # (the check that was always there has passed; execute must judge again)
        task = asyncio.create_task(d.handle({"cmd": "approvals.decide", "id": item["id"], "approve": True,
                                             "nonce": item["nonce"], "message_id": None}, BRIDGE))
        await hold.held()
        await phone_set(d, {WOLT: ["ask", "off"]})
        hold.let_go()
        return await task

    out = go(main())
    assert out["status"] == "failed" and "is off for Ampi" in out["text"]
    assert p.acted() == []
    assert d.approvals.get(item["id"])["status"] == "failed"


def test_execute_of_stored_ops_judges_the_phone_mode_itself(phone):  # noqa: F811
    d, p = phone(rules={"apps": {WOLT: "ask"}})

    async def main():
        x = d.x
        job = (await x.validate(1, ops=[OPEN]))["job"]
        await x.resolve_run(job, "private")
        stored = (await x.finalize(job, "private"))["ops"]
        await x.end(job)
        await phone_set(d, {WOLT: ["ask", "read"]})
        with pytest.raises(ToolError, match="may only read"):
            await x.execute(stored=stored, mode="approved", approval_id=1)

    go(main())
    assert p.acted() == []
