"""A bot check, shown live to the owner on their own phone, who solves it there (docs/DEVICE.md, docs/COMPANION.md).

Some pages stop a browser with a check (a puzzle to drag, pictures to pick, a box to press and hold). Ampi never
solves one, and never sends one to a solving service: the owner does, with their own fingers. `firefox.captcha`
streams the screen with the check to the companion app on the owner's phone (a notification opens it) and replays
the owner's touches, taps and drags alike, where the check is.

Where the check is, is a Source:
- PhoneSource: Firefox on Ampi's own phone (pictures from Ampi Device's screenshots, touches as a held gesture).
- a headless browser on the server (Obscura) is a source of its own, later; the stream says which kind it is.

The stream goes through the phone gateway (src/ampi_phone/gateway.py, a screen channel): ampi-tools opens it on the
gateway's control socket; the companion app dials in when told to. Inside it, frames of JSON: pictures and an end to the
owner's phone; watching/away, down/move/up, done/give_up back. It ends when the owner says done or gives up, after
STREAM_LIFE, or when what is on Ampi's phone stops being Firefox (or turns guarded).

`firefox.captcha` waits up to WAIT seconds for the owner (Claude Code's Bash time limit); `--wait` waits on.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import struct
import time
from typing import Any

from . import ops_device as dev
from . import ops_firefox as ff
from .ops import FIELDS, OPS, Op, Result, Services, _bool, clean
from .todoist import ToolError

STREAM_LIFE = 240  # seconds the owner has (the gateway closes the channel at 250)
DIAL = 25  # the gateway waits 12 s for the phone to dial in
WAIT = 95  # one `firefox.captcha`: under the 110 s the CLI waits
DOWN_WAIT = 0.15  # a touch goes down with its first move, if one comes this soon (a finger kept still is a long press)
FIRST_MOVE = 300  # ms: that first move lasts at least this long, while the next part is on its way
FRAME_GAP, FRAME_GAP_HELD = 0.35, 1.0
MOVING = 0.6  # a finger moved this recently: pictures and checks wait (the phone does one thing at a time)  # seconds between pictures (Android takes at most about three a second)
SHOT_WIDTH, SHOT_QUALITY = 480, 50
CHECK_GAP = 2.0  # how often what is on Ampi's phone is checked
WAKE_GAP = 10.0  # the phone's screen sleeps after 30 s; gestures don't count as touches
MAX_IN = 64 * 1024  # one frame from the owner's phone
EDGE_X, EDGE_TOP, EDGE_BOTTOM = 0.03, 0.04, 0.05  # never at the screen's edges: the system's own gestures are there
CODES = {
    "offline": "the owner's phone isn't connected to Ampi right now",
    "no_stream": "the companion app on the owner's phone is too old to show a check (it needs 0.7 or newer)",
    "busy": "another check is already being shown to the owner",
    "limit": "ten checks an hour have been shown to the owner already; try later",
    "no_answer": "the owner's phone didn't take the stream (no connection, or the app was stopped)",
    "bad_request": "the gateway didn't take the request",
}
OUTCOMES = {
    "done": "The owner says they finished the check.",
    "give_up": "The owner gave up on the check; don't show it to them again unless they ask.",
    "timeout": "Nobody finished the check in 4 minutes; the stream ended.",
    "lost": "The stream to the owner's phone broke off.",
    "cancelled": "The stream was stopped.",
}
# --- sources ---------------------------------------------------------------------------------------------

class Source:
    """Where the check is: pictures of it, and touches on it (in its own pixels)."""

    kind = ""

    async def frame(self) -> dict | None:
        """{"w", "h", "jpg"}: the picture (base64 JPEG) and the size of the source's screen; None: none this time."""
        raise NotImplementedError

    async def down(self, x: int, y: int, pts: list[tuple[int, int]] | None = None, ms: int = 0) -> bool:
        """The finger goes down (and, with `pts`, starts moving along them for `ms`); False: not there."""
        raise NotImplementedError

    async def move(self, pts: list[tuple[int, int]], ms: int) -> bool:
        raise NotImplementedError

    async def up(self) -> None:
        raise NotImplementedError

    async def check(self) -> str:
        """Why the stream must end now ("": it may go on)."""
        return ""


class PhoneSource(Source):
    """Firefox on Ampi's own phone, through Ampi Device."""

    kind = "phone"

    def __init__(self, s: Services):
        self.s, self.d = s, dev.side(s)
        self.w = self.h = 0
        self.held = False
        self.woke = 0.0

    async def _call(self, req: dict, acts: bool = False) -> dict:
        if acts:
            self.d.acting()
        try:
            return await self.d.client.call(req, acts=acts)
        finally:
            if acts:
                self.d.acting()

    async def frame(self) -> dict | None:
        try:
            r = await self._call({"cmd": "screenshot", "width": SHOT_WIDTH, "quality": SHOT_QUALITY})
        except ToolError as e:
            if "three a second" in str(e):
                return None
            raise
        scale = r.get("scale") or 1
        self.w, self.h = round(r.get("width", 0) * scale), round(r.get("height", 0) * scale)
        return {"w": self.w, "h": self.h, "jpg": r.get("jpeg", "")}

    def _inside(self, x: float, y: float) -> bool:
        return (self.w > 0 and self.w * EDGE_X <= x <= self.w * (1 - EDGE_X)
                and self.h * EDGE_TOP <= y <= self.h * (1 - EDGE_BOTTOM))

    def _clamp(self, x: float, y: float) -> list[int]:
        return [round(min(max(x, self.w * EDGE_X), self.w * (1 - EDGE_X))),
                round(min(max(y, self.h * EDGE_TOP), self.h * (1 - EDGE_BOTTOM)))]

    async def down(self, x: int, y: int, pts: list[tuple[int, int]] | None = None, ms: int = 0) -> bool:
        if not self._inside(x, y):
            return False
        self.held = False
        req = {"cmd": "touch", "phase": "down", "app": ff.FF, "x": int(x), "y": int(y)}
        if pts:
            req |= {"pts": [self._clamp(px, py) for px, py in pts[:100]], "ms": max(FIRST_MOVE, min(ms, 1000))}
        await self._call(req, acts=True)
        self.held = True
        return True

    async def move(self, pts: list[tuple[int, int]], ms: int) -> bool:
        if not self.held:
            return False
        try:
            await self._call({"cmd": "touch", "phase": "move", "pts": [self._clamp(x, y) for x, y in pts[:100]],
                              "ms": max(10, min(ms, 1000))}, acts=True)
        except ToolError:
            self.held = False
            raise
        return True

    async def up(self) -> None:
        if self.held:
            self.held = False
            await self._call({"cmd": "touch", "phase": "up"}, acts=True)

    async def check(self) -> str:
        if time.monotonic() - self.woke > WAKE_GAP:
            self.woke = time.monotonic()
            with contextlib.suppress(ToolError):
                await self._call({"cmd": "wake"})
        try:
            layout = await dev._guard(self.s, acts=not self.held, reading=True)
        except ToolError as e:
            return str(e)
        if layout.get("app") and layout.get("app") != ff.FF:
            return ff.what_is_there(layout)
        why = ff.refused_address(ff.address(layout))
        return f"Firefox went to an address Ampi doesn't open ({why})" if why else ""


# --- the stream ------------------------------------------------------------------------------------------

async def connect(path: str) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
    """The phone gateway's control socket."""
    return await asyncio.open_unix_connection(path, limit=1024 * 1024)


def frame(msg: dict) -> bytes:
    b = json.dumps(msg, separators=(",", ":")).encode()
    return struct.pack(">I", len(b)) + b


async def read_frame(rd: asyncio.StreamReader, most: int = MAX_IN) -> dict:
    n = struct.unpack(">I", await rd.readexactly(4))[0]
    if n > most:
        raise ValueError("too big")
    m = json.loads(await rd.readexactly(n))
    if not isinstance(m, dict):
        raise ValueError("not an object")
    return m


def _num(v: Any) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and -1e5 < v < 1e5 else None


class Stream:
    """One check shown to the owner: opens the channel, sends pictures, replays touches, until it ends."""

    def __init__(self, source: Source, socket_path: str, site: str, title: str):
        self.source, self.path, self.site, self.title = source, socket_path, site, title
        self.outcome = ""  # done, give_up, timeout, lost, cancelled, a gateway code, or "left: why"
        self.over = asyncio.Event()
        self.started = time.time()
        self.watching = True
        self.touches = 0
        self.last_touch = 0.0  # time.monotonic() of the owner's last touch message
        self.task: asyncio.Task | None = None
        self._wr: asyncio.StreamWriter | None = None
        self._send = asyncio.Lock()

    def start(self) -> None:
        self.task = asyncio.create_task(self.run())

    def left(self) -> int:
        return max(0, int(self.started + STREAM_LIFE - time.time()))

    def end(self, outcome: str) -> None:
        if not self.outcome:
            self.outcome = outcome
        if self.task is not None and not self.task.done() and asyncio.current_task() is not self.task:
            self.task.cancel()

    async def _out(self, msg: dict) -> None:
        async with self._send:
            assert self._wr is not None
            self._wr.write(frame(msg))
            await self._wr.drain()

    async def run(self) -> None:
        try:
            await self._run()
        except asyncio.CancelledError:
            self.outcome = self.outcome or "cancelled"
        except (OSError, ValueError, asyncio.IncompleteReadError, ToolError) as e:
            if not self.outcome:
                self.outcome = f"left: {e}" if isinstance(e, ToolError) else "lost"
        finally:
            with contextlib.suppress(Exception):
                await asyncio.shield(self.source.up())
            if self._wr is not None:
                with contextlib.suppress(Exception):
                    self._wr.write(frame({"t": "end", "why": self.outcome.split(":")[0]}))
                    await asyncio.wait_for(self._wr.drain(), 2)
                self._wr.close()
            self.outcome = self.outcome or "lost"
            self.over.set()

    async def _run(self) -> None:
        try:
            rd, wr = await asyncio.wait_for(connect(self.path), 5)
        except (OSError, asyncio.TimeoutError, AttributeError):  # (AttributeError: no Unix sockets here)
            self.outcome = "offline"
            return
        self._wr = wr
        wr.write(json.dumps({"cmd": "stream", "site": self.site, "source": self.source.kind}).encode() + b"\n")
        await wr.drain()
        line = await asyncio.wait_for(rd.readline(), DIAL)
        try:
            first = json.loads(line) if line else {}
        except ValueError:
            first = {}
        if not isinstance(first, dict) or first.get("ok") is not True:
            code = first.get("code") if isinstance(first, dict) else None
            self.outcome = code if code in CODES else "lost"
            return
        self.started = time.time()
        await self._out({"t": "hello", "site": self.site, "title": self.title, "source": self.source.kind,
                         "until": int((self.started + STREAM_LIFE) * 1000)})
        touches: asyncio.Queue = asyncio.Queue(maxsize=200)
        jobs = [asyncio.create_task(self._listen(rd, touches)), asyncio.create_task(self._touch(touches)),
                asyncio.create_task(self._pictures()), asyncio.create_task(self._watch())]
        try:
            done, _ = await asyncio.wait(jobs, timeout=STREAM_LIFE, return_when=asyncio.FIRST_COMPLETED)
            if not done:
                self.outcome = self.outcome or "timeout"
            for j in done:
                if j.exception() is not None and not self.outcome:
                    e = j.exception()
                    self.outcome = f"left: {e}" if isinstance(e, ToolError) else "lost"
        finally:
            for j in jobs:
                j.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)

    async def _listen(self, rd: asyncio.StreamReader, touches: asyncio.Queue) -> None:
        """The owner's phone: what they do. Ends with done or give_up (or the channel)."""
        while True:
            try:
                m = await read_frame(rd)
            except asyncio.IncompleteReadError:
                self.outcome = self.outcome or "lost"
                return
            t = m.get("t")
            if t in ("done", "give_up"):
                self.outcome = self.outcome or t
                return
            if t in ("watching", "away"):
                self.watching = t == "watching"
            elif t in ("down", "move", "up"):
                self.last_touch = time.monotonic()
                with contextlib.suppress(asyncio.QueueFull):  # (a flood is dropped, not queued)
                    touches.put_nowait(m)

    async def _touch(self, touches: asyncio.Queue) -> None:
        src = self.source
        while True:
            m = await touches.get()
            t = m["t"]
            try:
                if t == "down":
                    x, y = _num(m.get("x")), _num(m.get("y"))
                    if x is None or y is None:
                        continue
                    pts: list[tuple[int, int]] = []
                    ms = 0
                    with contextlib.suppress(asyncio.TimeoutError):
                        nxt = await asyncio.wait_for(touches.get(), DOWN_WAIT)
                        if nxt["t"] == "move":
                            pts, ms = self._moves(nxt, touches)
                        else:
                            touches._queue.appendleft(nxt)  # noqa: SLF001 (back in front: an up, another down)
                    if await src.down(int(x), int(y), pts, ms):
                        self.touches += 1
                elif t == "move":
                    pts, ms = self._moves(m, touches)
                    if pts:
                        await src.move(pts, ms or 16)
                else:
                    await src.up()
            except ToolError as e:  # that touch is over; the next one starts afresh
                with contextlib.suppress(Exception):
                    await self._out({"t": "note", "text": clean(str(e), 120)})

    @staticmethod
    def _moves(m: dict, touches: asyncio.Queue) -> tuple[list[tuple[int, int]], int]:
        """The points of a move, and of the moves that piled up after it (they go as one), and how long they took."""
        pts: list[tuple[int, int]] = []
        ms = 0
        while True:
            for p in m.get("p") or []:
                if isinstance(p, list) and len(p) >= 2 and None not in (_num(p[0]), _num(p[1])):
                    pts.append((int(p[0]), int(p[1])))
                    ms += int(_num(p[2]) or 0) if len(p) > 2 else 16
            nxt = touches._queue[0] if not touches.empty() else None  # noqa: SLF001
            if nxt is None or nxt.get("t") != "move" or len(pts) >= 100:
                return pts, ms
            m = touches.get_nowait()

    def moving(self) -> bool:
        return time.monotonic() - self.last_touch < MOVING

    async def _pictures(self) -> None:
        while True:
            if self.moving():
                await asyncio.sleep(0.1)
                continue
            if self.watching:
                f = await self.source.frame()
                if f is not None and f.get("jpg"):
                    await self._out({"t": "frame", **f})
            await asyncio.sleep(FRAME_GAP_HELD if getattr(self.source, "held", False) else FRAME_GAP)

    async def _watch(self) -> None:
        while True:
            await asyncio.sleep(CHECK_GAP)
            if self.moving():
                continue
            why = await self.source.check()
            if why:
                self.outcome = self.outcome or f"left: {why}"
                return


# --- the operation ---------------------------------------------------------------------------------------

def busy(d: Any) -> bool:
    st = getattr(d, "stream", None)
    return st is not None and not st.over.is_set()


async def _report(s: Services, st: Stream) -> str:
    d = dev.side(s)
    d.stream = None
    o = st.outcome
    if o in CODES:
        raise ToolError(f"the check wasn't shown: {CODES[o]}. Tell the owner here instead")
    text = OUTCOMES.get(o) or f"The stream ended: {clean(o.split(': ', 1)[-1], 200)}."
    if o not in ("done",):
        return text + (" (Touches replayed: %d.)" % st.touches if st.touches else "")
    with contextlib.suppress(ToolError):
        async with d.turn():
            return await ff.read_page(s, 1, note=text + " Firefox now:")
    return text


async def _wait(s: Services, st: Stream) -> str:
    with contextlib.suppress(asyncio.TimeoutError):
        await asyncio.wait_for(asyncio.shield(st.over.wait()), WAIT)
    if st.over.is_set():
        return await _report(s, st)
    return (f"Still on the owner's phone ({st.left()} s left, {st.touches} touches so far). "
            "`device firefox captcha --wait` to wait on; `device firefox captcha --stop` to end it.")


async def ff_captcha(s: Services, a: dict) -> Result:
    d = dev.side(s)
    st: Stream | None = getattr(d, "stream", None)
    if a.get("stop"):
        if st is None:
            return "No check is being shown to the owner."
        st.end("cancelled")
        await st.over.wait()
        return await _report(s, st)
    if st is not None:
        return await _wait(s, st)
    if a.get("wait"):
        raise ToolError("no check is being shown to the owner; `device firefox captcha` shows the one on Firefox's screen")
    ff.allowed(s, True)
    if s.phone_client is None or not getattr(s.phone_client, "path", None):
        raise ToolError("no phone of the owner's is paired (docs/COMPANION.md); tell them here instead")
    async with d.turn():  # until the stream has the screen (from then on _act refuses everyone else)
        if d.stream is not None:  # (another request started one while this one waited)
            raise ToolError("a check is being shown to the owner already; `device firefox captcha --wait` waits for it")
        layout = await ff.screen(s)
        if layout.get("app") != ff.FF or ff.web(layout)[0] is None:
            raise ToolError(ff.what_is_there(layout) + "; a check is shown from a page open in Firefox")
        layout, addr = await ff.shown_address(s, layout)
        site = ff.host_of(addr)
        if not site:
            raise ToolError("Firefox's address isn't readable now; read the page (`device firefox read`) and try again")
        why = ff.refused_address(addr)
        if why:
            raise ToolError(f"{site} isn't a page Ampi opens ({why})")
        st = Stream(PhoneSource(s), s.phone_client.path, site, clean(ff.title(layout), 80))
        d.stream = st
        st.start()
    return await _wait(s, st)


FIELDS.update({"wait": _bool, "stop": _bool})
OPS["firefox.captcha"] = Op("firefox.captcha", False, ff_captcha)
