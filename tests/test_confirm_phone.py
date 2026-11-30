"""Approvals confirmed with the owner's fingerprint on their own phone ([device] confirm_on_phone): a tap in Telegram
alone doesn't run anything, because the owner's Telegram may be signed in on Ampi's own phone."""

from __future__ import annotations

import asyncio

import pytest
from test_device import BRIDGE, SETTINGS, TG, WOLT, FakePhone, fake_proc, telegram_screen

from ampi_tools import ops_device as dev
from ampi_tools import server as srv
from ampi_tools.keeper import Keeper
from ampi_tools.ops import Approvals, Policy, Services
from ampi_tools.ops_telegram import RunRegistry
from ampi_tools.server import Daemon
from ampi_tools.todoist import ToolError


class OwnersPhone:
    """The companion app on the owner's own phone, behind the gateway."""

    def __init__(self, states=("approved",), offline=False):
        self.asked: list[tuple[str, dict]] = []
        self.states = list(states)
        self.offline = offline

    async def call(self, req):
        kind, body = req["kind"], req["body"]
        self.asked.append((kind, body))
        if self.offline:
            return {"ok": False, "code": "offline", "paired": True, "last_seen": None}
        if kind == "confirm.result":
            state = self.states.pop(0) if len(self.states) > 1 else self.states[0]
            return {"ok": True, "answer": {"ok": True, "data": {"state": state}}, "hello": {}}
        return {"ok": True, "answer": {"ok": True, "data": {}}, "hello": {}}


class Notices:
    def __init__(self):
        self.texts: list[str] = []

    def notice(self, text, where=None):
        self.texts.append(text)

    def unsent_notices(self):
        return []


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(srv, "CONFIRM_POLL", 0.01)

    def make(states=("approved",), offline=False, rules=None):
        proc = tmp_path / "proc"
        fake_proc(proc, BRIDGE, 1, 10)
        fake_proc(proc, 500, BRIDGE, 20)
        fake_proc(proc, 501, 500, 21)
        device = FakePhone()
        owners = OwnersPhone(states, offline)
        rules = rules or {"apps": {SETTINGS: "ask", WOLT: "full"}, "confirm_on_phone": True}
        services = Services(device_side=dev.DeviceSide(device, dev.DeviceRules.parse(rules)), phone_client=owners)

        async def trusted(pid):
            return pid == BRIDGE

        d = Daemon(services, Approvals(tmp_path / "a.sqlite3"), Policy(), trusted, RunRegistry(proc),
                   keeper=Keeper(tmp_path / "w.sqlite3"))
        notes = Notices()
        services.telegram_side = type("Side", (), {"store": notes})()
        return d, device, owners, notes

    return make


async def request_and_tap(d):
    await d.handle({"cmd": "runs.register", "pid": 500, "origin": "private"}, BRIDGE)
    out = await d.handle({"cmd": "run", "ops": [{"op": "device.open", "args": {"app": SETTINGS}}]}, 501)
    assert out["approval"], out
    (item,) = (await d.handle({"cmd": "approvals.pending"}, BRIDGE))["items"]
    await d.handle({"cmd": "approvals.notified", "id": item["id"], "message_id": 9}, BRIDGE)
    tap = await d.handle({"cmd": "approvals.decide", "id": item["id"], "approve": True, "nonce": item["nonce"],
                          "message_id": 9}, BRIDGE)
    return item, tap


def opened(device):
    return [c for c in device.calls if c["cmd"] == "open"]


def test_the_tap_alone_does_nothing_and_the_fingerprint_runs_it(setup):
    d, device, owners, notes = setup()

    async def go():
        item, tap = await request_and_tap(d)
        assert tap["ok"] and tap["status"] == "confirming" and "fingerprint" in tap["text"]
        assert not opened(device)  # nothing yet
        kind, body = owners.asked[0]
        assert kind == "confirm.ask" and body["title"] == f"Approve request #{item['id']}?"
        assert "Open com.android.settings" in body["text"] and body["token"].startswith(f"{item['id']}.")
        again = await d.handle({"cmd": "approvals.decide", "id": item["id"], "approve": True, "nonce": item["nonce"],
                                "message_id": 9}, BRIDGE)
        assert "Still waiting" in again["text"] and sum(k == "confirm.ask" for k, _ in owners.asked) == 1
        await d._confirming[item["id"]]
        return item

    item = asyncio.run(go())
    assert opened(device) and d.approvals.get(item["id"])["status"] == "done"
    assert "confirmed on your phone" in notes.texts[-1] and "✅ Done" in notes.texts[-1]


@pytest.mark.parametrize("state", ["rejected", "expired", "unknown"])
def test_no_fingerprint_means_nothing_happens(setup, state):
    d, device, owners, notes = setup(states=("pending", state))

    async def go():
        item, tap = await request_and_tap(d)
        await d._confirming[item["id"]]
        return item

    item = asyncio.run(go())
    assert not opened(device) and d.approvals.get(item["id"])["status"] == "rejected"
    assert "wasn't confirmed on your phone" in notes.texts[-1]


def test_an_unreachable_phone_keeps_the_request_waiting(setup):
    d, device, owners, notes = setup(offline=True)

    async def go():
        return await request_and_tap(d)

    item, tap = asyncio.run(go())
    assert not tap["ok"] and tap["keep"] and "couldn't be asked" in tap["error"]
    assert d.approvals.get(item["id"])["status"] == "pending" and not opened(device)


def test_rejecting_in_telegram_needs_no_fingerprint(setup):
    d, device, owners, notes = setup()

    async def go():
        await d.handle({"cmd": "runs.register", "pid": 500, "origin": "private"}, BRIDGE)
        out = await d.handle({"cmd": "run", "ops": [{"op": "device.open", "args": {"app": SETTINGS}}]}, 501)
        (item,) = (await d.handle({"cmd": "approvals.pending"}, BRIDGE))["items"]
        return await d.handle({"cmd": "approvals.decide", "id": out["approval"], "approve": False,
                               "nonce": item["nonce"]}, BRIDGE)

    out = asyncio.run(go())
    assert out["status"] == "rejected" and owners.asked == []


def test_without_the_setting_telegram_on_the_phone_is_refused(setup):
    d, device, owners, notes = setup(rules={"apps": {TG: "full"}, "guard": ["Ampi"]})
    device.screen = telegram_screen("Anna")

    async def go():
        await d.handle({"cmd": "runs.register", "pid": 500, "origin": "private"}, BRIDGE)
        return await d.handle({"cmd": "run", "ops": [{"op": "device.press", "args": {"app": TG, "label": "Message"}}]}, 501)

    out = asyncio.run(go())
    assert not out["ok"] and "confirm_on_phone" in out["error"]


def test_the_setting_is_checked():
    assert dev.DeviceRules.parse({"confirm_on_phone": True}).confirm_on_phone
    with pytest.raises(ValueError):
        dev.DeviceRules.parse({"confirm_on_phone": "yes"})


def test_a_refused_phone_answer_is_words(setup):
    from ampi_tools import ops_phone
    assert "screen lock" in ops_phone.REFUSALS["no_lock"]
    with pytest.raises(ToolError):
        raise ToolError(ops_phone.REFUSALS["no_lock"])


def test_the_phone_shows_which_button_was_pressed(setup):
    d, device, owners, notes = setup()

    async def go():
        await d.handle({"cmd": "runs.register", "pid": 500, "origin": "private"}, BRIDGE)
        out = await d.handle({"cmd": "run", "ops": [{"op": "device.open", "args": {"app": SETTINGS}}]}, 501)
        (item,) = (await d.handle({"cmd": "approvals.pending"}, BRIDGE))["items"]
        # (device actions offer no "always"; a plain approve says "once")
        await d.handle({"cmd": "approvals.decide", "id": out["approval"], "approve": True, "nonce": item["nonce"]}, BRIDGE)
        d._confirming[out["approval"]].cancel()

    asyncio.run(go())
    (kind, body), = [a for a in owners.asked if a[0] == "confirm.ask"]
    assert body["text"].startswith("You pressed: ✅ Approve, once")


def test_a_second_tap_while_the_phone_is_being_asked_waits(setup):
    d, device, owners, notes = setup()
    gate = asyncio.Event() if False else None
    slow = owners.call

    async def call(req):
        if req["kind"] == "confirm.ask":
            await asyncio.sleep(0.2)  # the phone takes a moment to show it
        return await slow(req)

    owners.call = call

    async def go():
        await d.handle({"cmd": "runs.register", "pid": 500, "origin": "private"}, BRIDGE)
        out = await d.handle({"cmd": "run", "ops": [{"op": "device.open", "args": {"app": SETTINGS}}]}, 501)
        (item,) = (await d.handle({"cmd": "approvals.pending"}, BRIDGE))["items"]
        tap = {"cmd": "approvals.decide", "id": out["approval"], "approve": True, "nonce": item["nonce"]}
        first, second = await asyncio.gather(d.handle(tap, BRIDGE), d.handle(tap, BRIDGE))
        await d._confirming[out["approval"]]
        return first, second

    first, second = asyncio.run(go())
    assert sum(k == "confirm.ask" for k, _ in owners.asked) == 1
    assert "Still waiting" in (first.get("text", "") + second.get("text", ""))


def test_a_restart_while_waiting_tells_the_owner(setup):
    d, device, owners, notes = setup(states=("pending",))

    async def go():
        await d.handle({"cmd": "runs.register", "pid": 500, "origin": "private"}, BRIDGE)
        out = await d.handle({"cmd": "run", "ops": [{"op": "device.open", "args": {"app": SETTINGS}}]}, 501)
        (item,) = (await d.handle({"cmd": "approvals.pending"}, BRIDGE))["items"]
        await d.handle({"cmd": "approvals.decide", "id": out["approval"], "approve": True, "nonce": item["nonce"]}, BRIDGE)
        d._confirming[out["approval"]].cancel()  # the service stops
        return out["approval"]

    aid = asyncio.run(go())
    assert d.lost_confirmations() == [aid] and d.approvals.get(aid)["status"] == "expired" and not opened(device)
