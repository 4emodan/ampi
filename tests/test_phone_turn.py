"""One operation at a time on Ampi's phone (ops_device.turn): an operation is many commands, and another one's between them
would move the app away under it."""

from __future__ import annotations

import asyncio
import time
import types

import pytest
from test_device import BRIDGE, WOLT, FakePhone, items, phone, run  # noqa: F401 (fixture)
from test_meta_app import IG, TH, MetaPhone, meta  # noqa: F401 (fixture)

from ampi_tools import ops_captcha as oc
from ampi_tools import ops_device as dev
from ampi_tools import ops_firefox as ff
from ampi_tools import ops_meta_app as app
from ampi_tools import ops_wolt_app as wolt
from ampi_tools.ops import OPS
from ampi_tools.todoist import ToolError

monotonic = time.monotonic


@types.coroutine
def let_others_run():
    yield


def slow(p, d=None):
    """The same phone, but every command gives the other requests a chance to go in between (as the real one does)."""
    call = p.call
    p.unheld = []

    async def slowly(req, acts=False):
        if d is not None and not d.services.device_side.turn_held():
            p.unheld.append(req["cmd"])
        for _ in range(5):
            await let_others_run()
        return await call(req, acts)

    p.call = slowly
    return p


def req(d, op, pid=501, **args):
    return d.handle({"cmd": "run", "ops": [{"op": op, "args": args}]}, pid)


async def decide(d):
    (item,) = (await d.handle({"cmd": "approvals.pending"}, BRIDGE))["items"]
    await d.handle({"cmd": "approvals.notified", "id": item["id"], "message_id": 9}, BRIDGE)
    return await d.handle({"cmd": "approvals.decide", "id": item["id"], "approve": True, "nonce": item["nonce"],
                           "message_id": 9}, BRIDGE)


@pytest.fixture
def busy_phone(meta, monkeypatch):  # noqa: F811
    def make():
        monkeypatch.setattr(app.time, "monotonic", monotonic)  # (the event loop's clock too: not the fixture's jumps)
        d, p = meta()
        return d, p
    return make


def test_a_post_and_a_like_at_once_dont_mix(busy_phone):
    d, p = busy_phone()
    assert run(req(d, "thapp.publish", text="First post"))["approval"]
    slow(p)
    p.calls.clear()

    async def both():
        return await asyncio.gather(decide(d), req(d, "thapp.like", app_post="@demo_user#1"))

    posted, liked = run(both())
    assert posted["status"] == "done" and p.sent == [("th_new", "First post")], posted
    assert liked["ok"] and p.liked[TH], liked
    assert "still open" not in posted["text"]


def test_between_the_commands_of_an_operation_nothing_else_goes_to_the_phone(busy_phone):
    d, p = busy_phone()
    slow(p)
    who = []
    call = p.call

    async def noted(req, acts=False):
        who.append(asyncio.current_task().get_name())
        return await call(req, acts)

    p.call = noted

    async def go():
        tasks = [asyncio.create_task(req(d, "thapp.profile", user="demo_user"), name="a"),
                 asyncio.create_task(req(d, "igapp.profile", user="demo_user"), name="b"),
                 asyncio.create_task(req(d, "thapp.like", app_post="@demo_user#1"), name="c")]
        return await asyncio.gather(*tasks)

    assert all(out["ok"] for out in run(go()))
    runs = [x for i, x in enumerate(who) if not i or who[i - 1] != x]
    assert runs == ["a", "b", "c"]


def test_who_takes_turns():
    phones = {o for o in OPS if o.startswith(("device.", "igapp.", "thapp.", "wolt.", "firefox.", "signin.app"))}
    assert phones - dev.TURN_OPS == {
        "device.state", "device.apps", "device.info", "device.events", "device.wake",  # one command each
        "device.wait", "firefox.captcha",  # long waits: they take turns themselves
        "device.stop", "device.phones", "device.adopt"}  # at once; not the phone's app
    assert dev.TURN_OPS <= phones and oc.OPS is OPS and ff.OPS_HERE and wolt.CHANGE_OPS


def test_stopping_never_waits_and_a_turn_that_doesnt_come_does_nothing(phone, monkeypatch):  # noqa: F811
    d, p = phone()
    monkeypatch.setattr(dev, "TURN_WAIT", 0.05)

    async def go():
        async with d.services.device_side.turn():
            screen = await asyncio.create_task(req(d, "device.screen"))
            opened = await asyncio.create_task(req(d, "device.open", app=WOLT))
            before = list(p.calls)
            state = await asyncio.create_task(req(d, "device.state"))
            stopped = await asyncio.create_task(req(d, "device.stop"))
        return screen, opened, before, state, stopped, await req(d, "device.state")

    screen, opened, before, state, stopped, after = run(go())
    assert dev.PHONE_BUSY in screen["error"] and dev.PHONE_BUSY in opened["error"] and before == []
    assert state["ok"] and stopped["ok"] and after["ok"]


def test_a_turn_is_given_back_after_an_error_and_a_cancelled_wait(phone):  # noqa: F811
    d, p = phone()
    side = d.services.device_side

    async def go():
        with pytest.raises(ToolError):
            async with side.turn():
                async with side.turn():  # (the same task's: no second wait)
                    raise ToolError("no")
        async with side.turn():
            waiting = asyncio.create_task(req(d, "device.screen"))
            await asyncio.sleep(0.01)
            waiting.cancel()
            await asyncio.wait({waiting})
        return await req(d, "device.screen")

    assert run(go())["ok"] and not side._turn.locked()


def test_an_app_made_stricter_while_a_change_waits_isnt_touched(phone):  # noqa: F811
    d, p = phone()
    side = d.services.device_side

    async def go():
        async with side.turn():
            pass
        item = asyncio.create_task(req(d, "device.open", app=WOLT))
        resolved = asyncio.Event()
        real = d.x.execute

        async def execute(*a, **k):
            await side._turn.acquire()  # another operation took the phone since the request was looked at
            resolved.set()
            return await real(*a, **k)

        d.x.execute = execute
        await resolved.wait()
        await asyncio.sleep(0.01)
        side.rules = dev.DeviceRules.parse({"apps": {WOLT: "off"}})
        side._turn.release()
        return await item

    out = run(go())
    assert not out["ok"] and "off for Ampi" in out["error"] and not p.acted()


def test_device_wait_lets_others_act_between_its_looks(phone):  # noqa: F811
    d, p = phone()

    async def go():
        waiting = asyncio.create_task(req(d, "device.wait", look_for="Order sent", within=5))
        await asyncio.sleep(0.1)
        opened = await asyncio.wait_for(req(d, "device.open", app=WOLT), 0.5)
        p.screen["nodes"][1]["text"] = "Order sent"
        return opened, await waiting

    opened, waited = run(go())
    assert opened["ok"] and "There after waiting" in waited["text"]
