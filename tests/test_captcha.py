"""A bot check shown live to the owner (ops_captcha): the stream to their phone, their touches replayed on Ampi's phone,
the ways it ends, and `device firefox captcha`. The gateway and the owner's phone are faked over a socket pair."""

from __future__ import annotations

import asyncio
import json
import socket
import types

import pytest
from test_device import ask, phone, run  # noqa: F401 (fixture)
from test_firefox import RULES, FirefoxPhone, SITES, para

from ampi_tools import client as cli
from ampi_tools import ops_captcha as oc
from ampi_tools import ops_device as dev
from ampi_tools import ops_firefox as ff
from ampi_tools import watch_spec as ws
from ampi_tools.todoist import ToolError


class Owner:
    """The gateway and the owner's phone behind it: answers the request, then follows a script."""

    def __init__(self, script=(), code=None):
        self.script, self.code = list(script), code
        self.req = None
        self.got: list[dict] = []
        self.task = None

    async def connect(self, path):
        a, b = socket.socketpair()
        rd, wr = await asyncio.open_connection(sock=a)
        ord_, owr = await asyncio.open_connection(sock=b)
        self.task = asyncio.create_task(self.play(ord_, owr))
        return rd, wr

    async def frame(self, rd):
        m = await oc.read_frame(rd)
        self.got.append(m)
        return m

    async def play(self, rd, wr):
        try:
            self.req = json.loads(await rd.readline())
            if self.code:
                wr.write(json.dumps({"ok": False, "code": self.code}).encode() + b"\n")
                await wr.drain()
                return
            wr.write(b'{"ok": true}\n')
            await wr.drain()
            await self.frame(rd)  # hello
            for step in self.script:
                if step == "frame":
                    while (await self.frame(rd))["t"] != "frame":
                        pass
                elif step == "pause":
                    await asyncio.sleep(0.4)
                elif step == "hang":  # reads on, does nothing
                    break
                elif step == "close":
                    wr.close()
                    return
                else:
                    wr.write(oc.frame(step))
                    await wr.drain()
                    await asyncio.sleep(0.02)
            while True:
                await self.frame(rd)
        except (asyncio.IncompleteReadError, OSError):
            pass


class FakeSource(oc.Source):
    kind = "phone"

    def __init__(self, leave_after=None):
        self.did: list = []
        self.checks = 0
        self.leave_after = leave_after
        self.held = False

    async def frame(self):
        return {"w": 1080, "h": 2400, "jpg": "aGk="}

    async def down(self, x, y, pts=None, ms=0):
        self.did.append(("down", x, y))
        if pts:
            self.did.append(("move", pts, ms))
        self.held = True
        return True

    async def move(self, pts, ms):
        self.did.append(("move", pts, ms))
        return True

    async def up(self):
        if self.held:
            self.did.append(("up",))
        self.held = False

    async def check(self):
        self.checks += 1
        return "Telegram is on the phone's screen" if self.leave_after and self.checks >= self.leave_after else ""


@pytest.fixture
def quick(monkeypatch):
    monkeypatch.setattr(oc, "FRAME_GAP", 0.01)
    monkeypatch.setattr(oc, "FRAME_GAP_HELD", 0.01)
    monkeypatch.setattr(oc, "CHECK_GAP", 0.02)


def stream(owner, monkeypatch, source=None):
    monkeypatch.setattr(oc, "connect", owner.connect)
    st = oc.Stream(source or FakeSource(), "/run/x.sock", "shop.example", "Just a moment...")

    async def go():
        st.start()
        await asyncio.wait_for(st.over.wait(), 10)
        await asyncio.sleep(0.05)
    run(go())
    return st


def test_the_owner_drags_and_says_done(quick, monkeypatch):
    owner = Owner(["frame", {"t": "down", "x": 300, "y": 1200},
                   {"t": "move", "p": [[320, 1200, 16], [340, 1201, 16]]}, {"t": "move", "p": [[360, 1202, 20]]},
                   {"t": "up"}, "frame", {"t": "done"}])
    src = FakeSource()
    st = stream(owner, monkeypatch, src)
    assert st.outcome == "done" and st.touches == 1
    assert owner.req == {"cmd": "stream", "site": "shop.example", "source": "phone"}
    hello = owner.got[0]
    assert hello["t"] == "hello" and hello["site"] == "shop.example" and hello["title"] == "Just a moment..."
    assert hello["source"] == "phone" and hello["until"] > 0
    assert {"t": "frame", "w": 1080, "h": 2400, "jpg": "aGk="} in owner.got
    assert owner.got[-1] == {"t": "end", "why": "done"}
    assert src.did[0] == ("down", 300, 1200) and src.did[-1] == ("up",)
    moved = [p for d in src.did if d[0] == "move" for p in d[1]]
    assert moved == [(320, 1200), (340, 1201), (360, 1202)]


def test_giving_up_and_a_touch_left_held_is_let_go(quick, monkeypatch):
    src = FakeSource()
    st = stream(Owner(["frame", {"t": "down", "x": 300, "y": 1200}, "pause", {"t": "give_up"}]), monkeypatch, src)
    assert st.outcome == "give_up" and src.did[-1] == ("up",)


def test_away_stops_the_pictures(quick, monkeypatch):
    owner = Owner(["frame", {"t": "away"}, "hang"])
    monkeypatch.setattr(oc, "STREAM_LIFE", 0.6)
    st = stream(owner, monkeypatch)
    assert st.outcome == "timeout" and owner.got[-1] == {"t": "end", "why": "timeout"}
    assert len([m for m in owner.got if m["t"] == "frame"]) < 5  # (one or two already on their way)


def test_a_press_without_a_move_goes_down_alone(quick, monkeypatch):
    src = FakeSource()
    st = stream(Owner(["frame", {"t": "down", "x": 300, "y": 1200}, "pause", {"t": "move", "p": [[310, 1200, 16]]},
                       {"t": "up"}, {"t": "done"}]), monkeypatch, src)
    assert st.outcome == "done" and src.did == [("down", 300, 1200), ("move", [(310, 1200)], 16), ("up",)]


def test_rubbish_from_the_phone_is_ignored(quick, monkeypatch):
    src = FakeSource()
    st = stream(Owner(["frame", {"t": "down", "x": "a", "y": 5}, {"t": "move", "p": [["x", 1], 7, [1e9, 2]]},
                       {"t": "zap"}, {"t": "up"}, {"t": "done"}]), monkeypatch, src)
    assert st.outcome == "done" and src.did == []


def test_the_phone_leaving_firefox_ends_it(quick, monkeypatch):
    st = stream(Owner(["frame", "hang"]), monkeypatch, FakeSource(leave_after=2))
    assert st.outcome == "left: Telegram is on the phone's screen"


def test_the_channel_breaking(quick, monkeypatch):
    assert stream(Owner(["frame", "close"]), monkeypatch).outcome == "lost"


@pytest.mark.parametrize("code", ["offline", "no_stream", "busy", "limit", "no_answer"])
def test_the_gateway_says_no(quick, monkeypatch, code):
    assert stream(Owner(code=code), monkeypatch).outcome == code


# --- Ampi's phone as the source ------------------------------------------------------------------------

def side(phone_fixture, screen=None):
    d, _ = phone_fixture(rules=RULES)
    p = FirefoxPhone()
    p.tabs = [["https://example.org/long"]]
    d.services.device_side.client = p
    d.services.phone_client = types.SimpleNamespace(path="/run/ampi-phone.sock")
    return d, p


def test_touches_stay_away_from_the_edges(phone):
    d, p = side(phone)
    src = oc.PhoneSource(d.services)

    async def go():
        await src.frame()
        assert (src.w, src.h) == (1080, 2400)
        assert not await src.down(10, 1200) and not await src.down(540, 30) and not await src.down(540, 2350)
        assert not await src.move([(1, 1)], 16)  # nothing held
        assert await src.down(540, 1200)
        assert await src.move([(0, 1200), (540, 2400), (600, 1300)], 5000)
        await src.up()
        await src.up()  # (once)
    run(go())
    touches = [c for c in p.calls if c["cmd"] == "touch"]
    assert touches[0] == {"cmd": "touch", "phase": "down", "app": ff.FF, "x": 540, "y": 1200}
    assert touches[1]["pts"] == [[32, 1200], [540, 2280], [600, 1300]] and touches[1]["ms"] == 1000
    assert [t["phase"] for t in touches] == ["down", "move", "up"]


def test_the_phone_source_checks_the_screen(phone):
    d, p = side(phone)
    src = oc.PhoneSource(d.services)
    assert run(src.check()) == ""
    p.tabs = []  # the home screen
    assert "not Firefox" in run(src.check())


def test_the_operation_shows_it_and_reads_the_page_after(phone, monkeypatch, quick):
    d, p = side(phone)
    owner = Owner(["frame", {"t": "down", "x": 540, "y": 1200}, {"t": "move", "p": [[600, 1200, 30]]},
                   {"t": "up"}, {"t": "done"}])
    monkeypatch.setattr(oc, "connect", owner.connect)
    out = ask(d, "firefox.captcha")
    assert out["ok"], out
    assert out["text"].startswith("The owner says they finished the check. Firefox now:")
    assert "Paragraph 0" in out["text"]
    assert owner.req == {"cmd": "stream", "site": "example.org", "source": "phone"}
    assert owner.got[0]["title"] == "Long page"
    touches = [c for c in p.calls if c["cmd"] == "touch"]
    assert [c["phase"] for c in touches] == ["down", "up"]  # the first move goes down with the finger
    assert touches[0]["pts"] == [[600, 1200]] and touches[0]["ms"] == oc.FIRST_MOVE
    assert d.services.device_side.stream is None


def test_the_operation_while_the_owner_is_still_at_it(phone, monkeypatch, quick):
    d, p = side(phone)
    monkeypatch.setattr(oc, "WAIT", 0.3)
    monkeypatch.setattr(oc, "connect", Owner(["frame", "hang"]).connect)
    out = ask(d, "firefox.captcha")
    assert out["ok"] and out["text"].startswith("Still on the owner's phone (")
    assert "--wait" in out["text"]


def test_the_operation_when_it_cannot_be_shown(phone, monkeypatch, quick):
    d, p = side(phone)
    monkeypatch.setattr(oc, "connect", Owner(code="no_stream").connect)
    out = ask(d, "firefox.captcha")
    assert not out["ok"] and "too old to show a check" in out["error"] and "Tell the owner here" in out["error"]
    assert d.services.device_side.stream is None
    assert "no check is being shown" in ask(d, "firefox.captcha", wait=True)["error"]
    assert ask(d, "firefox.captcha", stop=True)["text"] == "No check is being shown to the owner."
    p.tabs = []
    assert "not Firefox" in ask(d, "firefox.captcha")["error"]
    d.services.phone_client = None
    p.tabs = [["https://example.org/long"]]
    assert "no phone of the owner's" in ask(d, "firefox.captcha")["error"]


def test_nothing_else_touches_the_phone_meanwhile(phone):
    d, p = side(phone)
    d.services.device_side.stream = types.SimpleNamespace(over=asyncio.Event())
    out = ask(d, "firefox.back")
    assert not out["ok"] and "solving a check" in out["error"]
    with pytest.raises(ToolError, match="solving a check"):
        run(dev._act(d.services, {"app": ff.FF}, {"cmd": "tap", "x": 1, "y": 1}))


def test_only_the_owners_chat_and_not_in_read_mode(phone):
    d, p = side(phone)
    assert not ask(d, "firefox.captcha", pid=601)["ok"]  # a group
    assert "firefox.captcha" in ws.NOT_FOR_WATCHERS
    d2, _ = phone(rules={"apps": {ff.FF: "read"}})
    d2.services.device_side.client = p
    assert "may only read" in ask(d2, "firefox.captcha")["error"]


def test_a_reading_says_when_a_page_looks_like_a_check(phone, monkeypatch):
    monkeypatch.setitem(SITES, "https://check.example/", ("Just a moment...", "check.example",
                                                          [para(100, ["Verify you are human by completing the action below."])], 400))
    d, p = side(phone)
    p.tabs = [["https://check.example/"]]
    out = ask(d, "firefox.read")
    assert out["ok"] and "This looks like a bot check" in out["text"] and "`device firefox captcha`" in out["text"]
    p.tabs = [["https://example.org/near"]]
    assert "bot check" not in ask(d, "firefox.read")["text"]


def test_the_command_line():
    p = cli.device_parser()
    assert cli.device_ops(p.parse_args(["firefox", "captcha"])) == [{"op": "firefox.captcha", "args": {}}]
    assert cli.device_ops(p.parse_args(["firefox", "captcha", "--wait"])) == [{"op": "firefox.captcha",
                                                                                "args": {"wait": True}}]
    assert cli.device_ops(p.parse_args(["firefox", "captcha", "--stop"])) == [{"op": "firefox.captcha",
                                                                                "args": {"stop": True}}]
