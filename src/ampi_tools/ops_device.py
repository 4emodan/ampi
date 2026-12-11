"""Ampi's own phone (docs/DEVICE.md): the Ampi Device app's abilities, as ampi-tools operations (registered into ops.OPS).

The phone decides nothing. Here:
- every app has a mode, set by the owner in config.toml [device] (root-owned): off (Ampi neither sees nor touches it),
  read, ask (each change asks the owner) or full (changes without asking from the owner's own chat; watchers as
  declared and approved). Anything else that asks for a change (a group, a forwarded message) asks the owner; reading
  the screen is only for the owner's chat and watchers.
- the app every change is meant for, and the label at the point it touches, are fixed before anyone approves; the phone
  refuses if another app or another label is there when it acts.
- Ampi's own Telegram chat with the owner is never touched or read on the phone (the guard): Approve buttons pressed
  there would count as the owner's. Recognizing that chat on screen can't be complete (notification replies, share
  sheets, other Telegram apps, Telegram on the web), so the bridge also ignores the owner's messages and button presses
  for a while after every action here (device.quiet), and Telegram links, long presses in Telegram, the system's
  panels and edge swipes are never used.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import secrets
import time
from collections import OrderedDict, deque
from pathlib import Path
from urllib.parse import unquote, urlsplit
from dataclasses import dataclass, field
from typing import Any

from .ops import FIELDS, OPS, PRE_RESOLVE, Op, Services, _choice, clean
from .todoist import ToolError

DEFAULT_ADDRESS = "unix:/run/ampi-device/device.sock"
DEFAULT_HUB = "unix:/run/ampi-device/hub.sock"  # ampi-adb (src/ampi_hub): which phones are plugged in, adopting one
MODES = ("off", "read", "ask", "full")
RANK = {m: i for i, m in enumerate(MODES)}
READS = frozenset({"device.state", "device.apps", "device.screen", "device.screenshot", "device.events", "device.info",
                   "device.find", "device.wait", "device.wake"})
WRITES = frozenset({"device.open", "device.install", "device.tap", "device.press", "device.type", "device.swipe",
                    "device.key", "device.remove", "device.settings", "device.clear", "device.permission"})
# Every op that changes something on Ampi's phone or its box, until the hub's modes are known (the executor refuses all of
# these until then). `device.stop` is left out on purpose (it only takes Ampi's hands off the phone: stricter, and must
# work at once); `device.wake` only turns the screen on and is listed among the reads.
CHANGES = WRITES | {"device.adopt"}
ALWAYS_ASK = frozenset({"device.remove", "device.clear", "device.permission"})  # whatever the app's mode
# The phone's own settings Ampi may change (each asks: they are changes in Settings, which is never "full").
SETTINGS = {"sound": "on or off (everything muted)", "volume_media": "0-100", "volume_ring": "0-100",
            "volume_alarm": "0-100", "brightness": "0-100 or auto", "screen_timeout": "seconds: 15, 30, 60, 120, 300, 600 or 1800",
            "wifi": "on or off", "location": "on or off"}
# Runtime permissions Ampi may grant or take back, per app.
PERMISSIONS = ("camera", "microphone", "location", "notifications", "photos", "contacts")
WAIT_MAX = 30
OWNER_ONLY = frozenset({"device.stop", "device.phones", "device.adopt"})
# The ops that take the phone for themselves from their first command to their last (turn); other modules add theirs
# (ops_wolt_app, ops_meta_app, ops_firefox). Not: those of one command (state, apps, info, events, wake), the
# ones that wait for long (device.wait and firefox.captcha take turns themselves), and device.stop, which never waits.
TURN_OPS: set[str] = {"device.screen", "device.screenshot", "device.find", "signin.app", "signin.app_code"} | WRITES
TURN_WAIT = 30  # seconds an operation waits for its turn (`device` commands give up at 110)
PHONE_BUSY = "the phone is busy with another request; nothing was done, try again"
# Telegram apps: Ampi's own bot chat is off limits in them (an Approve press there would count as the owner's).
TELEGRAM_APPS = frozenset({"org.telegram.messenger", "org.telegram.messenger.web", "org.thunderdog.challegram",
                           "tw.nekomimi.nekogram", "nekox.messenger", "xyz.nextalone.nagram", "com.exteragram.messenger",
                           "org.telegram.plus", "com.radolyn.ayugram", "ir.ilmili.telegraph"})
# Links into Telegram (its apps, t.me, Telegram Web) are never opened on the phone.
TELEGRAM_LINK = re.compile(r"(tg|tgb):|[a-z][a-z0-9+.-]*://([^/?#@]*@)?([a-z0-9-]+\.)*(t\.me|telegram\.(me|org|dog)|"
                           r"telesco\.pe|tdesktop\.com)(:\d+)?([/?#]|$)", re.IGNORECASE)
SYSTEM_UI = "com.android.systemui"  # notifications, quick settings, heads-up replies: never touched
STORE = "com.android.vending"
GESTURES = ("click", "long", "scroll_forward", "scroll_backward", "focus")
KEYS = ("back", "home")  # recents and the notification shade would show what other apps hold
SNAPSHOTS_KEPT = 5
GUARD_TOP = 0.2  # a chat's title bar: the top fifth of its window
BAR = 0.15  # a system bar along an edge is at most this part of the screen; anything bigger is a panel over it
EDGE = 0.03  # swipes don't start this close to the screen's edges (system gestures: recents, the shade)
UNLABELLED = ("device.tap", "device.press", "device.type", "device.swipe")
SETTINGS_APP = "com.android.settings"  # never "full": each change there asks (special access, accounts, Ampi itself)
# Apps that act on their own later (automation, assistants, shell access): never used, never installed, never touched.
NEVER = frozenset({"com.arlosoft.macrodroid", "net.dinglisch.android.taskerm", "net.dinglisch.android.tasker",
                   "com.llamalab.automate", "com.joaomgcd.autoinput", "com.joaomgcd.autonotification", "com.ifttt.ifttt",
                   "moe.shizuku.privileged.api", "com.google.android.apps.bard", "com.google.android.googlequicksearchbox",
                   "com.google.android.apps.googleassistant", "com.termux", "com.samsung.android.bixby.agent"})
TELEGRAM_HOSTS = ("t.me", "telegram.me", "telegram.org", "telegram.dog", "telesco.pe", "tdesktop.com")
# Telegram addresses in text: typed into a browser, or in its address bar.
TELEGRAM_TEXT = re.compile(r"(?<![\w-])(t\.me|telegram\.(me|org|dog)|telesco\.pe|tdesktop\.com)(?![\w-])", re.IGNORECASE)
KEYS_PER_MINUTE = 6  # Back and Home always work: not as a way to keep the owner's messages ignored (device.quiet)
REQUEST_LIFE = 15  # seconds: a request that reaches the phone later is refused there
UNSURE_MAX = 120  # an action without an answer keeps the owner's input on hold this long at most
BAR_PX = 170  # a status or navigation bar is a full-width strip this thin (a heads-up notification is more)
# The phone answers with codes; only these words reach Ampi.
REFUSALS = {
    "stopped": "the owner stopped Ampi on the phone (only they can let it control again, from its notification)",
    "own_app": "Ampi Device itself is never touched", "app_changed": "another app is on screen there now; nothing was done",
    "changed": "the screen changed since it was read; nothing was done (read it again)", "no_app": "that app isn't on the phone",
    "no_link": "no app on the phone opens that link", "not_owner": "Ampi Device isn't the phone's administrator (docs/DEVICE.md)",
    "system_app": "system apps aren't removed, wiped or given permissions by Ampi", "secure": "the app on screen doesn't allow screenshots",
    "too_soon": "screenshots at most about three a second; try again", "not_editable": "that element doesn't take text",
    "cancelled": "the phone cancelled the gesture", "timeout": "the phone didn't finish in time; check the screen",
    "failed": "the phone couldn't do it", "bad_request": "the phone didn't understand the request",
    "system_ui": "the system's own panels (notifications, quick settings) aren't touched; nothing was done",
    "late": "the request reached the phone too late (or the phone's clock is off); nothing was done",
    "not_allowed": "Android didn't allow that change on this phone", "no_setting": "the phone doesn't have that setting",
    "no_touch": "no touch is held on the phone",
    "guarded": "a login was just typed into that app: for 30 seconds it isn't read, shown or touched (its field could show it)",
    "not_requested": "that app doesn't ask for that permission", "partly": "Android allowed only part of it (e.g. coarse "
    "location but not fine); check the app",
}
APP_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,60}(\.[A-Za-z0-9_]{1,60}){1,8}")
BANNED_SCHEMES = ("intent", "file", "content", "javascript", "data", "android-app")


# --- arguments ---------------------------------------------------------------------------------------------

def _app(v: Any) -> str:
    if not isinstance(v, str) or not APP_RE.fullmatch(v):
        raise ToolError("an app is its package name, like com.wolt.android (see `device apps`)")
    return v


def _link(v: Any) -> str:
    if not isinstance(v, str) or not 0 < len(v) <= 500 or re.search(r"[\s\x00-\x1f]", v):
        raise ToolError("a link of at most 500 characters, without spaces")
    m = re.match(r"([a-z][a-z0-9+.-]{0,30}):", v)
    if not m or m[1] in BANNED_SCHEMES:
        raise ToolError("a web, store or app link (not intent:, file: or content:)")
    decoded = v
    for _ in range(3):  # %2E, %252E: what a redirect would decode
        decoded = unquote(decoded)
    if TELEGRAM_LINK.match(v) or any(TELEGRAM_TEXT.search(x) or "telegram" in x.lower() for x in (v, decoded)) or "\\" in v:
        raise ToolError("links into Telegram aren't opened on Ampi's phone")
    if m[1] in ("http", "https"):
        parts = urlsplit(v)
        if not re.fullmatch(r"[A-Za-z0-9.-]{1,253}(:\d{1,5})?", parts.netloc or ""):
            raise ToolError("an unusual web address (user names, encoded or foreign characters in the host); give the plain one")
        host = (parts.hostname or "").rstrip(".").lower()
        if any(host == h or host.endswith("." + h) for h in TELEGRAM_HOSTS):
            raise ToolError("links into Telegram aren't opened on Ampi's phone")
    return v


def _coord(v: Any) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v <= 10000:
        raise ToolError("a screen coordinate in pixels")
    return v


def _ms(v: Any) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or not 100 <= v <= 3000:
        raise ToolError("100-3000 ms")
    return v


def _snapshot(v: Any) -> str:
    if not isinstance(v, str) or not re.fullmatch(r"[0-9a-f]{8}", v):
        raise ToolError("the screen id from `device screen`")
    return v


def _node(v: Any) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v < 5000:
        raise ToolError("an element number from `device screen`")
    return v


def _label(v: Any) -> str:
    if not isinstance(v, str) or not v.strip() or len(v) > 200:
        raise ToolError("a label of at most 200 characters")
    return v.strip()


def _input(v: Any) -> str:
    if not isinstance(v, str) or len(v) > 2000 or re.search(r"[\x00-\x08\x0b-\x1f\x7f]", v):
        raise ToolError("text of at most 2000 characters (line breaks allowed)")
    if TELEGRAM_TEXT.search(v):
        raise ToolError("Telegram addresses aren't typed on Ampi's phone")
    return v


def _hold(v: Any) -> bool:
    if not isinstance(v, bool):
        raise ToolError("true or false")
    return v


FIELDS.update({"app": _app, "link": _link, "x": _coord, "y": _coord, "x2": _coord, "y2": _coord, "ms": _ms,
               "snapshot": _snapshot, "node": _node, "label": _label, "input": _input, "hold": _hold,
               "gesture": _choice(*GESTURES), "key": _choice(*KEYS)})


# --- rules and the phone ---------------------------------------------------------------------------------------

@dataclass(frozen=True)
class DeviceRules:
    """[device] in config.toml (root-owned: Ampi can't change it)."""

    address: str = DEFAULT_ADDRESS
    hub: str = DEFAULT_HUB
    default: str = "ask"
    apps: dict = field(default_factory=dict)
    guard: tuple = ()
    confirm_on_phone: bool = False  # approvals also need the owner's fingerprint on their own phone (companion app)

    @staticmethod
    def parse(raw: Any) -> "DeviceRules | None":
        if raw is None:
            return None
        if not isinstance(raw, dict) or set(raw) - {"address", "hub", "default", "apps", "guard", "confirm_on_phone"}:
            raise ValueError("[device] takes address, hub, default, apps, guard and confirm_on_phone")
        address, hub = raw.get("address", DEFAULT_ADDRESS), raw.get("hub", DEFAULT_HUB)
        for name, v in (("address", address), ("hub", hub)):
            if not isinstance(v, str) or not re.fullmatch(r"unix:/[\w./-]+|tcp:127\.0\.0\.1:\d{2,5}", v):
                raise ValueError(f'[device] {name}: "unix:/path" or "tcp:127.0.0.1:PORT"')
        default = raw.get("default", "ask")
        if default not in MODES:
            raise ValueError(f"[device] default: one of {', '.join(MODES)}")
        apps = raw.get("apps", {})
        if not isinstance(apps, dict) or any(not APP_RE.fullmatch(str(k)) or v not in MODES for k, v in apps.items()):
            raise ValueError(f"[device] apps: package = one of {', '.join(MODES)}")
        guard = raw.get("guard", [])
        if not isinstance(guard, list) or not all(isinstance(g, str) and 2 <= len(g.strip()) <= 80 for g in guard):
            raise ValueError('[device] guard: the names and @username of Ampi\'s bot, as Telegram shows them')
        confirm = raw.get("confirm_on_phone", False)
        if not isinstance(confirm, bool):
            raise ValueError("[device] confirm_on_phone: true or false")
        return DeviceRules(address, hub, default, dict(apps), tuple(g.strip() for g in guard), confirm)

    def mode(self, app: str) -> str:
        return self.apps.get(app, self.default)


class DeviceClient:
    """One JSON line to the phone (through the hub's forward of adb), one JSON line back."""

    def __init__(self, address: str, timeout: float = 20):
        self.address, self.timeout = address, timeout
        self.lock = asyncio.Lock()  # one command at a time (a queue there would act late); whole operations: DeviceSide.turn
        self.unsure = False  # an action got no answer: it may still happen (device.quiet stays at 0 until the phone answers)
        self.unsure_since = 0.0

    async def _open(self):
        kind, _, where = self.address.partition(":")
        if kind == "unix":
            return await asyncio.open_unix_connection(where, limit=16 * 1024 * 1024)
        host, _, port = where.rpartition(":")
        return await asyncio.open_connection(host, int(port), limit=16 * 1024 * 1024)

    async def call(self, req: dict, acts: bool = False) -> dict:
        try:
            async with asyncio.timeout(30):  # (not wait_for: on 3.11 it could leave the lock taken)
                await self.lock.acquire()
        except TimeoutError:
            raise ToolError(PHONE_BUSY) from None
        try:
            return await self._call({**req, "until": int((time.time() + REQUEST_LIFE) * 1000)}, acts)
        finally:
            self.lock.release()

    async def _call(self, req: dict, acts: bool) -> dict:
        try:
            rd, wr = await asyncio.wait_for(self._open(), 5)
        except (OSError, asyncio.TimeoutError, ValueError):
            raise ToolError("the phone isn't connected (the hub computer and its USB cable)" +
                            ("; nothing was done" if acts else "")) from None
        try:
            wr.write(json.dumps(req).encode() + b"\n")
            await wr.drain()
            line = await asyncio.wait_for(rd.readline(), self.timeout)
            resp = json.loads(line) if line else None
        except (asyncio.TimeoutError, OSError, ValueError):
            resp = None
        finally:
            wr.close()
        if not isinstance(resp, dict):
            # No answer: Android may have closed the socket (the app restarted) or it is still busy.
            if acts:
                self.unsure, self.unsure_since = True, time.time()
            raise ToolError("no answer from the phone" + ("; it may or may not have happened, read the screen again"
                                                          if acts else ""))
        self.unsure = False  # it answered: whatever was before is done (it serves one request at a time)
        if not resp.get("ok"):
            raise ToolError(REFUSALS.get(str(resp.get("error")), "the phone refused"))
        data = resp.get("data")
        return data if isinstance(data, dict) else {}


class HubClient:
    """ampi-adb on the box: one JSON line each way. It only lists phones and adopts one (src/ampi_hub)."""

    def __init__(self, address: str):
        self.address = address

    async def call(self, req: dict) -> dict:
        kind, _, where = self.address.partition(":")
        try:
            if kind == "unix":
                rd, wr = await asyncio.wait_for(asyncio.open_unix_connection(where, limit=1024 * 1024), 5)
            else:
                host, _, port = where.rpartition(":")
                rd, wr = await asyncio.wait_for(asyncio.open_connection(host, int(port), limit=1024 * 1024), 5)
        except (OSError, asyncio.TimeoutError, ValueError):
            raise ToolError("Ampi's box doesn't answer about phones (ampi-adb isn't running)") from None
        try:
            wr.write(json.dumps(req).encode() + b"\n")
            await wr.drain()
            line = await asyncio.wait_for(rd.readline(), 90)
            resp = json.loads(line) if line else None
        except (asyncio.TimeoutError, OSError, ValueError):
            resp = None
        finally:
            wr.close()
        if not isinstance(resp, dict):
            raise ToolError("no answer from ampi-adb")
        if not resp.get("ok"):
            raise ToolError(clean(resp.get("error") or "ampi-adb refused", 400))
        data = resp.get("data")
        return data if isinstance(data, dict) else {}


@dataclass
class DeviceSide:
    client: Any
    rules: DeviceRules
    hub: Any = None
    screens: OrderedDict = field(default_factory=OrderedDict)  # snapshot id -> layout (the last few)
    last_act: float = 0.0  # time.time() of the last action on the phone (device.quiet), kept in `state`
    state: Path | None = None
    keys: deque = field(default_factory=deque)
    base: DeviceRules | None = None  # config.toml's; `rules` is it with the modes set in the hub on top
    known_apps: list = field(default_factory=list)  # from the last `device apps`, for the hub's page
    stream: Any = None  # ops_captcha.Stream: a check on the screen, shown to the owner, who touches it from their phone
    _turn: asyncio.Lock = field(default_factory=asyncio.Lock)
    _turn_of: Any = None  # the task whose turn it is

    def __post_init__(self) -> None:
        if self.base is None:
            self.base = self.rules
        if self.state is not None:
            try:
                self.last_act = float(self.state.read_text().strip())
            except (OSError, ValueError):
                self.last_act = time.time()  # unknown after a restart: as if it had just acted

    def turn_held(self) -> bool:
        return self._turn_of is not None and self._turn_of is asyncio.current_task()

    @contextlib.asynccontextmanager
    async def turn(self):
        """The phone for one whole operation: between its commands (open an app, read, type, press) another operation's
        would move the app away under it. Inside a turn of the same task it is that same turn."""
        if self.turn_held():
            yield
            return
        try:
            async with asyncio.timeout(TURN_WAIT):
                await self._turn.acquire()
        except TimeoutError:
            raise ToolError(PHONE_BUSY) from None
        self._turn_of = asyncio.current_task()
        try:
            yield
        finally:
            self._turn_of = None
            self._turn.release()

    def acting(self) -> None:
        self.last_act = time.time()
        if self.state is not None:
            try:
                tmp = self.state.with_suffix(".tmp")
                tmp.write_text(repr(self.last_act))
                tmp.replace(self.state)
            except OSError:
                pass

    def quiet_for(self) -> float | None:
        if getattr(self.client, "unsure", False):
            # An action without an answer may still be happening: quiet until the phone answers, for 2 minutes at most.
            since = time.time() - getattr(self.client, "unsure_since", 0.0)
            if since < UNSURE_MAX:
                return 0.0
            return max(0.0, since - UNSURE_MAX + 20.0)
        return None if not self.last_act else max(0.0, time.time() - self.last_act)

    def key_allowed(self) -> bool:
        now = time.monotonic()
        while self.keys and now - self.keys[0] > 60:
            self.keys.popleft()
        if len(self.keys) >= KEYS_PER_MINUTE:
            return False
        self.keys.append(now)
        return True

    def keep(self, layout: dict) -> str:
        sid = secrets.token_hex(4)
        self.screens[sid] = layout
        while len(self.screens) > SNAPSHOTS_KEPT:
            self.screens.popitem(last=False)
        return sid


def base_value(d: DeviceSide, app: str) -> str:
    """config.toml's own value for an app ("*": the default); "" when it has none."""
    return d.base.default if app == "*" else d.base.apps.get(app, "")


def hub_modes(d: DeviceSide, rows: dict) -> dict[str, str]:
    """The hub's modes that still count: one set there is dropped once root changes config.toml's value for that app
    (root's file has the last word)."""
    return {app: mode for app, (mode, base) in rows.items() if mode in MODES and base == base_value(d, app)}


def apply_modes(d: DeviceSide, rows: dict) -> None:
    """The hub's modes over config.toml's (the hub's Phone page; looser ones were approved by the owner)."""
    from dataclasses import replace
    hub = hub_modes(d, rows)
    d.rules = replace(d.base, apps={**d.base.apps, **{k: v for k, v in hub.items() if k != "*"}},
                      default=hub.get("*", d.base.default))


def side(s: Services) -> DeviceSide:
    d = getattr(s, "device_side", None)
    if d is None:
        raise ToolError("Ampi's phone isn't set up ([device] in the tools' config.toml, docs/DEVICE.md)")
    return d


def turn(s: Services, ops: list[dict]) -> Any:
    """The phone for a request's ops (DeviceSide.turn), when any of them needs it for itself."""
    d = s.device_side
    if d is None or not any(o["op"] in TURN_OPS for o in ops):
        return contextlib.nullcontext()
    return d.turn()


# --- the guard -------------------------------------------------------------------------------------------------

def is_telegram(app: str) -> bool:
    return app in TELEGRAM_APPS or "telegram" in app.lower()


def guarded(rules: DeviceRules, layout: dict) -> bool:
    """Ampi's own bot chat is on screen in a Telegram app: its name or @username in the title bar (the top of that
    app's own window, so split screen and small windows count too)."""
    windows = {w.get("i"): w for w in layout.get("windows") or []}
    for n in layout.get("nodes") or []:  # Telegram on the web: its address at the top of a browser
        w = windows.get(n.get("w"))
        if w is None or is_telegram(str(w.get("app") or "")):
            continue
        top, bottom = (w.get("b") or [0, 0, 0, 0])[1], (w.get("b") or [0, 0, 0, 0])[3]
        if (n.get("b") or [0, 0, 0, 0])[1] <= top + (bottom - top) * GUARD_TOP and \
                TELEGRAM_TEXT.search(f"{n.get('text') or ''} {n.get('desc') or ''}"):
            return True
    tg = {i: w for i, w in windows.items() if is_telegram(str(w.get("app") or ""))}
    if not tg:
        return False
    if not rules.guard:
        return True  # no markers configured: every Telegram screen counts as Ampi's chat
    marks = [g.casefold() for g in rules.guard]
    for n in layout.get("nodes") or []:
        w = tg.get(n.get("w"))
        if w is None:
            continue
        top, bottom = (w.get("b") or [0, 0, 0, 0])[1], (w.get("b") or [0, 0, 0, 0])[3]
        if (n.get("b") or [0, 0, 0, 0])[1] > top + (bottom - top) * GUARD_TOP:
            continue
        for t in (str(n.get("text") or ""), str(n.get("desc") or "")):
            t = t.strip().casefold()
            if t and any(t == m or (m.startswith("@") and m in t) for m in marks):
                return True
    return False


async def _layout(s: Services) -> dict:
    return await side(s).client.call({"cmd": "layout"})


def _height(layout: dict) -> int:
    return max([(w.get("b") or [0, 0, 0, 0])[3] for w in layout.get("windows") or []] + [1])


def covered(layout: dict) -> bool:
    """A system panel bigger than the status bar is open (the notification shade, quick settings, a heads-up
    notification, a dialog of the system's): it shows what other apps hold."""
    h = _height(layout)
    width = max([(w.get("b") or [0, 0, 0, 0])[2] for w in layout.get("windows") or []] + [1])
    for w in layout.get("windows") or []:
        b = w.get("b") or [0, 0, 0, 0]
        if w.get("app") != SYSTEM_UI:
            continue
        # The status and navigation bars: full-width strips along an edge, thin. Anything else of the system's (a heads-up
        # notification, the shade) is a panel over the screen.
        thin_h = b[3] - b[1] <= min(h * BAR, BAR_PX) and b[2] - b[0] >= width * 0.95 and (b[1] <= 0 or b[3] >= h)
        thin_w = b[2] - b[0] <= min(width * BAR, BAR_PX) and b[3] - b[1] >= h * 0.95 and (b[0] <= 0 or b[2] >= width)
        bar = thin_h or thin_w
        if not bar:
            return True
    return False


async def _guard(s: Services, layout: dict | None = None, acts: bool = True, reading: bool = False) -> dict:
    """Reads the screen; if Ampi's own chat is there (or, for reading, a system panel), leaves it (Back) and refuses."""
    d = side(s)
    layout = layout if layout is not None else await _layout(s)
    if reading and covered(layout):
        if acts:
            try:
                d.acting()
                await d.client.call({"cmd": "key", "key": "back"}, acts=True)
            except ToolError:
                pass
        raise ToolError("a system panel (notifications, quick settings) is open over the screen; it isn't read. Back was "
                        "pressed: read the screen again")
    if guarded(d.rules, layout):
        if acts:
            try:
                d.acting()
                await d.client.call({"cmd": "key", "key": "back"}, acts=True)
            except ToolError:
                pass
        if not d.rules.guard:
            raise ToolError("Telegram on the phone is off until the owner names Ampi's bot in [device] guard")
        raise ToolError("Ampi's own Telegram chat is on the phone's screen: it's never touched or read there (Back was "
                        "pressed)")
    return layout


def mode_of(s: Services, app: str) -> str:
    return side(s).rules.mode(app)


# --- reading ---------------------------------------------------------------------------------------------------

async def dev_state(s: Services, a: dict) -> str:
    st = await side(s).client.call({"cmd": "state"})
    bits = [f"on screen: {st.get('app') or '(nothing readable)'}", f"{st.get('width')}×{st.get('height')}"]
    if st.get("stopped"):
        bits.append("STOPPED by the owner on the phone")
    if not st.get("owner"):
        bits.append("not the phone's administrator")
    if not st.get("screen_on"):
        bits.append("screen off")
    if st.get("locked"):
        bits.append("locked")
    return "Phone: " + ", ".join(bits)


async def dev_apps(s: Services, a: dict) -> str:
    d = side(s)
    got = await d.client.call({"cmd": "apps"})
    rows = sorted(got.get("apps") or [], key=lambda x: str(x.get("label")).casefold())
    d.known_apps = [{"app": str(x.get("app")), "label": clean(x.get("label"), 60), "system": bool(x.get("system"))}
                    for x in rows if APP_RE.fullmatch(str(x.get("app")))][:500]
    lines = [f"- {clean(x.get('label'), 60)} · {x.get('app')} · {d.rules.mode(str(x.get('app')))}"
             + (" · system" if x.get("system") else "") for x in rows]
    return f"Apps on the phone (label · package · Ampi's mode there), {len(rows)}:\n" + "\n".join(lines)


def _center(n: dict) -> tuple[int, int]:
    b = n.get("b") or [0, 0, 0, 0]
    return (b[0] + b[2]) // 2, (b[1] + b[3]) // 2


def _off(rules: DeviceRules, app: str) -> bool:
    return not app or rules.mode(app) == "off"  # a window whose app can't be read counts as off


def _visible_layout(s: Services, layout: dict) -> dict:
    """Windows of apps the owner switched off for Ampi are left out, with their elements."""
    rules = side(s).rules
    # Off apps, and the system's bars (a heads-up notification there would show another app's message).
    off = {w.get("i") for w in layout.get("windows") or [] if _off(rules, str(w.get("app") or "")) or w.get("app") == SYSTEM_UI}
    return {**layout, "windows": [w for w in layout.get("windows") or [] if w.get("i") not in off],
            "nodes": [n for n in layout.get("nodes") or [] if n.get("w") not in off], "hidden": len(off)}


def render(sid: str, layout: dict) -> str:
    lines = [f"Screen {sid} · on top: {layout.get('app') or '?'} · elements are #N (center x,y) flags: c click, l long press, "
             "e text field, s scrolls, x/X checkbox off/on, f focused, d disabled. Press one: `device press "
             f"{sid} N`."]
    if layout.get("hidden"):
        lines.append(f"({layout['hidden']} window(s) of apps that are off for Ampi aren't shown)")
    by_window: dict[Any, list[dict]] = {}
    for n in layout.get("nodes") or []:
        by_window.setdefault(n.get("w"), []).append(n)
    for w in layout.get("windows") or []:
        top = min((int(n.get("d") or 0) for n in by_window.get(w.get("i"), [])), default=0)
        lines.append(f"[window {w.get('i')} · {w.get('type')} · {w.get('app')}" +
                     (f" · {clean(w.get('title'), 60)}" if w.get("title") else "") + "]")
        for n in by_window.get(w.get("i"), []):
            text, desc, rid, flags = n.get("text") or "", n.get("desc") or "", n.get("rid") or "", n.get("f") or ""
            if not (text or desc or set(flags) & set("cels")):
                continue
            x, y = _center(n)
            label = text or desc
            extra = f" ({clean(desc, 80)})" if text and desc and desc != text else ""
            rid = f" id={rid.rsplit('/', 1)[-1]}" if rid else ""
            lines.append(f"{' ' * min(int(n.get('d') or 0) - top, 12)}#{n.get('i')} {n.get('cls')} “{clean(label, 200)}”"
                         f"{extra}{rid} ({x},{y}) {flags}".rstrip())
    if layout.get("cut"):
        lines.append("(cut at 1500 elements)")
    return "\n".join(lines)


async def dev_screen(s: Services, a: dict) -> str:
    d = side(s)
    layout = await _guard(s, acts=True, reading=True)
    if _off(d.rules, str(layout.get("app") or "")):
        raise ToolError(f"{layout.get('app') or 'what is on screen'} is off for Ampi: its screen isn't read")
    layout = _visible_layout(s, layout)
    return render(d.keep(layout), layout)


async def dev_screenshot(s: Services, a: dict) -> dict:
    d = side(s)
    layout = await _guard(s, acts=True, reading=True)
    if any(_off(d.rules, str(w.get("app") or "")) for w in layout.get("windows") or []):
        raise ToolError("an app that is off for Ampi is on screen: no screenshot")
    shot = await d.client.call({"cmd": "screenshot"})
    after = await _layout(s)  # the picture is from between these two reads: both must be fine
    if covered(after) or guarded(d.rules, after) or any(_off(d.rules, str(w.get("app") or "")) for w in after.get("windows") or []):
        raise ToolError("the screen changed while the screenshot was taken (a notification, another app); try again")
    scale = float(shot.get("scale") or 1)
    return {"text": f"Screenshot of {layout.get('app')}, {shot.get('width')}×{shot.get('height')}" +
                    (f"; multiply its pixels by {scale:g} for screen coordinates" if abs(scale - 1) > 0.01 else ""),
            "jpeg": shot.get("jpeg", "")}


def _int(v: Any) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or not 0 <= v < 2**53:
        raise ToolError("a number from an earlier answer")
    return v


def _boot(v: Any) -> str:
    if not isinstance(v, str) or not re.fullmatch(r"[0-9a-f]{0,16}", v):
        raise ToolError("the boot id from an earlier answer")
    return v


def _look_for(v: Any) -> str:
    if not isinstance(v, str) or not 1 <= len(v.strip()) <= 100:
        raise ToolError("the text to look for: 1 to 100 characters")
    return v.strip()


def _within(v: Any) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or not 1 <= v <= WAIT_MAX:
        raise ToolError(f"seconds to wait: 1 to {WAIT_MAX}")
    return v


def _level(v: Any) -> str:
    if isinstance(v, bool) or not isinstance(v, (str, int)) or len(str(v)) > 10:
        raise ToolError("the setting's new value")
    return str(v).strip().lower()


FIELDS.update({"after": _int, "boot": _boot, "look_for": _look_for, "within": _within, "level": _level,
               "setting": _choice(*SETTINGS), "perm": _choice(*PERMISSIONS), "grant": _choice("grant", "deny", "default")})


def setting_value(name: str, level: str) -> str:
    """The value as the phone takes it, or ToolError."""
    if name in ("sound", "wifi", "location"):
        if level not in ("on", "off"):
            raise ToolError(f"{name}: on or off")
        return level
    if name == "brightness" and level == "auto":
        return level
    if name == "screen_timeout":
        if level not in ("15", "30", "60", "120", "300", "600", "1800"):
            raise ToolError("screen_timeout: seconds, one of 15, 30, 60, 120, 300, 600, 1800")
        return level
    if not level.isdigit() or not 0 <= int(level) <= 100:
        raise ToolError(f"{name}: {SETTINGS[name]}")
    return str(int(level))


# --- more reads: the phone itself, finding and waiting for things on screen ------------------------------------

async def dev_info(s: Services, a: dict) -> str:
    i = await side(s).client.call({"cmd": "info"})
    bits = [f"{clean(i.get('model'), 40)}, Android {clean(i.get('android'), 10)} (security patch {clean(i.get('patch'), 12)})",
            f"battery {i.get('battery')}%" + (" charging" if i.get("charging") else " NOT charging"),
            f"storage free {i.get('free_mb')} of {i.get('total_mb')} MB",
            "Wi-Fi " + ("connected" if i.get("wifi_connected") else "on, not connected" if i.get("wifi") else "off"),
            "location " + ("on" if i.get("location") else "off"),
            "sound " + ("muted" if i.get("muted") else "on") + f" (media {i.get('volume_media')}%, ring {i.get('volume_ring')}%, "
            f"alarm {i.get('volume_alarm')}%)",
            "brightness " + ("auto" if i.get("brightness_auto") else f"{i.get('brightness')}%"),
            f"screen timeout {i.get('screen_timeout')} s"]
    return "Ampi's phone: " + "; ".join(bits)


def _matches(layout: dict, text: str) -> list[dict]:
    t = text.casefold()
    return [n for n in layout.get("nodes") or [] if t in str(n.get("text") or "").casefold()
            or t in str(n.get("desc") or "").casefold() or t == str(n.get("rid") or "").rsplit("/", 1)[-1].casefold()]


async def _readable(s: Services) -> dict:
    d = side(s)
    layout = await _guard(s, acts=True, reading=True)
    if _off(d.rules, str(layout.get("app") or "")):
        raise ToolError(f"{layout.get('app') or 'what is on screen'} is off for Ampi: its screen isn't read")
    return _visible_layout(s, layout)


def _found(sid: str, layout: dict, hits: list[dict], text: str) -> str:
    if not hits:
        return f"Nothing on screen {sid} ({layout.get('app')}) matches “{clean(text, 100)}”."
    lines = [f"Screen {sid} · {layout.get('app')} · {len(hits)} element(s) matching “{clean(text, 100)}” (press one: "
             f"`device press {sid} N`):"]
    for n in hits[:30]:
        x, y = _center(n)
        lines.append(f"#{n.get('i')} {n.get('cls')} “{clean(n.get('text') or n.get('desc'), 160)}” ({x},{y}) {n.get('f') or ''}".rstrip())
    return "\n".join(lines)


async def dev_find(s: Services, a: dict) -> str:
    if not a.get("look_for"):
        raise ToolError("what to look for? (look_for)")
    layout = await _readable(s)
    return _found(side(s).keep(layout), layout, _matches(layout, a["look_for"]), a["look_for"])


async def dev_wait(s: Services, a: dict) -> str:
    """Until an element with that text shows (or `app` is on top), at most `within` seconds; reads the screen about once a
    second meanwhile."""
    if not a.get("look_for") and not a.get("app"):
        raise ToolError("wait for what? look_for (text on screen) and/or app (on top)")
    deadline = time.monotonic() + (a.get("within") or 10)
    while True:
        async with side(s).turn():  # (each look; others may act between them)
            layout = await _readable(s)
        hits = _matches(layout, a["look_for"]) if a.get("look_for") else []
        if (not a.get("app") or layout.get("app") == a["app"]) and (hits or not a.get("look_for")):
            sid = side(s).keep(layout)
            return f"There after waiting. " + (_found(sid, layout, hits, a["look_for"]) if a.get("look_for") else
                                               f"Screen {sid}: {layout.get('app')} is on top.")
        if time.monotonic() >= deadline:
            return (f"Not there after {a.get('within') or 10} s: on top is {layout.get('app') or '?'}. Read the screen "
                    "(`device screen`) to see what is there instead.")
        await asyncio.sleep(1.0)


async def dev_wake(s: Services, a: dict) -> str:
    st = await side(s).client.call({"cmd": "wake"})
    return "The screen is on." if st.get("screen_on") else "The phone didn't turn its screen on."


async def dev_events(s: Services, a: dict) -> dict:
    """Notifications on the phone since `after` (of `boot`): never Telegram's, Ampi Device's or apps that are off; only
    `app`'s when given. Their text was written by others."""
    d = side(s)
    got = await d.client.call({"cmd": "events", "after": a.get("after") or 0, "boot": a.get("boot") or ""})
    keep = []
    for e in got.get("events") or []:
        if not isinstance(e, dict):
            continue
        app = str(e.get("app") or "")
        if is_telegram(app) or app in ("app.ampi.device", SYSTEM_UI) or _off(d.rules, app):
            continue
        if a.get("app") and app != a["app"]:
            continue
        keep.append({"app": app, "title": clean(e.get("title"), 200), "text": clean(e.get("text"), 1000),
                     "time": e.get("time"), "seq": e.get("seq")})
    lines = [f"- {e['app']}: {e['title']}: {e['text']}" for e in keep]
    return {"text": f"{len(keep)} notification(s) on Ampi's phone" + (":\n" + "\n".join(lines) if lines else "."),
            "events": keep, "last": got.get("last"), "newest": got.get("newest"), "boot": got.get("boot"),
            "more": bool(got.get("more"))}


# --- acting: fixed before anyone approves ------------------------------------------------------------------------

async def _at(s: Services, x: int, y: int) -> dict:
    return await side(s).client.call({"cmd": "at", "x": x, "y": y})


def named_at(layout: dict, w: Any, x: int, y: int) -> dict | None:
    """What the phone names at a point of window `w` (as Ampi Device's `at`): the elements there in the order they are
    drawn (parents before children, each one's children by their drawing order "o"), where one that is pressable or
    labelled covers every earlier one but its own parents (a dialog's button, a floating button, over what Android
    still lists under it); of those left, the smallest labelled. Inside a web page the order is the page's, not the
    drawing's, so its elements cover nothing."""
    nodes = [n for n in layout.get("nodes") or [] if n.get("w") == w]
    by = {n.get("i"): n for n in nodes}
    kids: dict[Any, list[dict]] = {}
    for n in nodes:
        kids.setdefault(n.get("p") if n.get("p") in by else -1, []).append(n)
    drawn: list[dict] = []
    stack = [iter(sorted(kids.get(-1, []), key=_order))]
    while stack:
        n = next(stack[-1], None)
        if n is None:
            stack.pop()
            continue
        drawn.append(n)
        stack.append(iter(sorted(kids.get(n.get("i"), []), key=_order)))  # (sorted: stable, listed order on ties)
    here: list[tuple[dict, set, bool]] = []  # (element, its parents, inside a web page)
    for n in drawn:
        b = n.get("b") or [0, 0, 0, 0]
        if not (b[0] <= x < b[2] and b[1] <= y < b[3]):
            continue
        ups, web, q = set(), False, n.get("p")
        while q not in (None, -1) and q in by and q not in ups:
            ups.add(q)
            web = web or str(by[q].get("cls") or "").rsplit(".", 1)[-1] == "WebView"
            q = by[q].get("p")
        here.append((n, ups, web))
    top: list[dict] = []
    for n, ups, web in here:
        if not web and (_named(n) or "c" in str(n.get("f") or "")):
            top = [m for m in top if m.get("i") in ups]
        top.append(n)
    best = None
    for n in top:
        if _named(n) and (best is None or _area(n) < _area(best)):
            best = n
    return best


def _order(n: dict) -> int:
    o = n.get("o")
    return o if isinstance(o, int) and not isinstance(o, bool) else 0


def _named(n: dict) -> str:
    return str(n.get("text") or "").strip() or str(n.get("desc") or "").strip()


def _area(n: dict) -> int:
    b = n.get("b") or [0, 0, 0, 0]
    return (b[2] - b[0]) * (b[3] - b[1])


def _node_of(s: Services, a: dict) -> dict:
    """An element from a screen read earlier (`device screen`): by snapshot + number, or the one element with a label."""
    d = side(s)
    if a.get("snapshot") is not None:
        layout = d.screens.get(a["snapshot"])
        if layout is None:
            raise ToolError("that screen id is too old; read the screen again (`device screen`)")
        n = next((n for n in layout.get("nodes") or [] if n.get("i") == a.get("node")), None)
        if n is None:
            raise ToolError(f"there is no element #{a.get('node')} on screen {a['snapshot']}")
        return n
    raise ToolError("give the screen id and element number from `device screen`, or an app and a label")


async def _target(s: Services, a: dict) -> dict:
    """The point an action touches, its app and its label, checked on the phone right now."""
    if a.get("label") is not None:
        if not a.get("app"):
            raise ToolError("a label needs the app it is in")
        layout = await _guard(s, acts=False)
        wins = {w.get("i") for w in layout.get("windows") or [] if w.get("app") == a["app"]}
        hits = [n for n in layout.get("nodes") or [] if n.get("w") in wins and
                (str(n.get("text") or "").strip() == a["label"] or str(n.get("desc") or "").strip() == a["label"])]
        if not hits:
            raise ToolError(f"no element labelled “{clean(a['label'], 80)}” in {a['app']} on screen now")
        if len(hits) > 1:
            raise ToolError(f"{len(hits)} elements are labelled “{clean(a['label'], 80)}”; use `device screen` and a number")
        x, y = _center(hits[0])
        want = str(hits[0].get("text") or "").strip() or str(hits[0].get("desc") or "").strip()  # as the phone says it
    elif a.get("snapshot") is not None:
        n = _node_of(s, a)
        x, y = _center(n)
        want = str(n.get("text") or "").strip() or str(n.get("desc") or "").strip()
    else:
        want = None
        x, y = a.get("x"), a.get("y")
        if x is None or y is None:
            raise ToolError("where? x and y, a screen id and element number, or an app and a label")
    at = await _at(s, x, y)
    app = str(at.get("app") or "")
    if a.get("app") and app != a["app"]:
        raise ToolError(f"at ({x},{y}) is {app or 'nothing readable'}, not {a['app']}")
    if not app:
        raise ToolError(f"nothing readable at ({x},{y})")
    if app == SYSTEM_UI:
        raise ToolError("the system's own panels (notifications, quick settings) aren't touched")
    label = str(at.get("label") or "")
    if want is not None and label != want:
        # Another element is on top there now (a dialog, a list that moved): not what was chosen.
        raise ToolError("the screen changed since it was read; nothing was done (read it again)")
    return {"app": app, "x": x, "y": y, "label": label}


async def pre_resolve(s: Services, a: dict, op: str) -> dict:
    d = side(s)
    r: dict[str, Any]
    if op in ("device.open", "device.install", "device.remove"):
        if not a.get("app"):
            raise ToolError("which app? Its package name (see `device apps`)")
        r = {"app": a["app"]}
        if op == "device.open" and a.get("link"):
            r["link"] = a["link"]
    elif op == "device.settings":
        if a.get("setting") is None or a.get("level") is None:
            raise ToolError("which setting, and its new value (setting, level): " +
                            "; ".join(f"{k} {v}" for k, v in SETTINGS.items()))
        r = {"app": SETTINGS_APP, "setting": a["setting"], "level": setting_value(a["setting"], a["level"])}
    elif op in ("device.clear", "device.permission"):
        if not a.get("app"):
            raise ToolError("which app? Its package name (see `device apps`)")
        r = {"app": a["app"]}
        if op == "device.permission":
            if not a.get("perm"):
                raise ToolError("which permission? " + ", ".join(PERMISSIONS))
            r.update(perm=a["perm"], grant=a.get("grant") or "grant")
    elif op == "device.key":
        st = await d.client.call({"cmd": "state"})
        r = {"app": str(st.get("app") or ""), "key": a.get("key") or "back"}
    elif op == "device.swipe":
        for k in ("x", "y", "x2", "y2"):
            if a.get(k) is None:
                raise ToolError("a swipe needs x, y, x2 and y2")
        st = await d.client.call({"cmd": "state"})
        w, h = int(st.get("width") or 0), int(st.get("height") or 0)
        if not (w * EDGE <= a["x"] <= w * (1 - EDGE) and h * EDGE <= a["y"] <= h * (1 - EDGE)):
            raise ToolError("swipes don't start at the screen's edges (those are the system's gestures); use `device key`")
        t = await _target(s, {"x": a["x"], "y": a["y"], "app": a.get("app")})
        r = {**t, "x2": a["x2"], "y2": a["y2"], "ms": a.get("ms") or 400}
    else:  # tap, press, type
        r = await _target(s, a)
        if op == "device.tap":
            r["hold"] = bool(a.get("hold"))
        elif op == "device.press":
            r["gesture"] = a.get("gesture") or "click"
        else:
            if a.get("input") is None:
                raise ToolError("what text? (input)")
            r["input"] = a["input"]
    if r["app"] == "app.ampi.device":
        raise ToolError("Ampi Device itself is never touched")
    if r["app"] == SYSTEM_UI:
        raise ToolError("the system's own panels (notifications, quick settings) aren't touched")
    if is_telegram(r["app"]) and (r.get("hold") or r.get("gesture") == "long"):
        raise ToolError("long presses in Telegram (scheduled messages, quick actions) aren't done on Ampi's phone")
    if op != "device.key":
        await _guard(s, acts=False)  # nothing is even asked while Ampi's own chat is open (Back and Home always work)
    return {"resolved": r}


for _op in WRITES:
    PRE_RESOLVE[_op] = (lambda name: (lambda s, a: pre_resolve(s, a, name)))(_op)


def check_who(ops: list[dict], origin: str, own: bool = False) -> None:
    """Before anything is asked of the phone: reading it and stopping Ampi there are for the owner's chat (and reading for
    approved watchers and the bridge's own trigger checks); one change at a time."""
    for o in ops:
        if o["op"] in OWNER_ONLY and origin != "private":
            raise ToolError("stopping Ampi's phone, and adopting one, are for the owner's own chat")
        if own and o["op"] in READS:
            continue
        if o["op"] in READS | WRITES and origin != "private" and not origin.startswith("watcher:"):
            # Not even asked: a group or a forwarded message could learn what is on screen from the answers.
            raise ToolError("Ampi's phone is only for the owner's own chat and approved watchers")
    if sum(o["op"] in WRITES for o in ops) > 1:
        raise ToolError("one action on the phone per request (each one changes the screen for the next)")


def check(s: Services, o: dict, origin: str, watcher: bool = False) -> bool:
    """Whether a change asks the owner (True), or raises when it isn't allowed at all. `watcher`: an approved watcher's
    declared action, whose own approval covers "full" apps."""
    op = o["op"]
    app = str(o["args"]["resolved"].get("app") or "")
    mode = side(s).rules.mode(app)
    if op == "device.key" and o["args"]["resolved"].get("key") in ("back", "home"):
        mode = "full" if mode != "off" else "ask"  # leaving is always possible; never a way into an app
    if app in NEVER and op != "device.key":
        raise ToolError(f"{app} acts on its own later (automation, assistant or shell access): Ampi never uses it")
    if app == SETTINGS_APP and mode == "full":
        mode = "ask"
    if mode == "off":
        raise ToolError(f"{app or 'that app'} is off for Ampi (the owner's [device] settings)")
    if mode == "read":
        raise ToolError(f"Ampi may only read {app} (the owner's [device] settings)")
    if is_telegram(app) and op != "device.key" and not side(s).rules.confirm_on_phone:  # (Back and Home: leaving)
        # The owner's Telegram there could answer Ampi's own approval requests: not before those need a fingerprint too.
        raise ToolError("Telegram on Ampi's phone needs [device] confirm_on_phone = true first (approvals then also need "
                        "the owner's fingerprint on their own phone)")
    store_asks = False
    if op == "device.install":  # it is a page in the Play Store: the Store's mode counts too
        store = side(s).rules.mode(STORE)
        if store in ("off", "read"):
            raise ToolError(f"the Play Store is {store} for Ampi (the owner's [device] settings)")
        store_asks = store == "ask"
    r = o["args"]["resolved"]
    if op in UNLABELLED and not r.get("label") and not (mode == "full" and origin == "private" and not watcher):
        raise ToolError("nothing labelled is at that point, so nobody could check what it touches: only in the owner's "
                        "own chat, in an app that is on full")
    return mode == "ask" or store_asks or op in ALWAYS_ASK or (origin != "private" and not watcher)


async def _act(s: Services, r: dict, req: dict) -> None:
    d = side(s)
    if d.stream is not None and not d.stream.over.is_set():
        raise ToolError("the owner is solving a check on the phone's screen right now; nothing was done "
                        "(`device firefox captcha --wait` waits for them)")
    if req.get("cmd") != "key":
        await _guard(s)  # again, right before acting
    d.acting()  # before: a message the press sends may reach the bot while the phone still answers
    try:
        await d.client.call({**req, "app": r["app"]} if req.get("cmd") != "key" else req, acts=True)
    finally:
        d.acting()


def _where(r: dict) -> str:
    label = f" on “{clean(r['label'], 120)}”" if r.get("label") else ""
    return f"in {r['app']} at ({r['x']},{r['y']}){label}"


async def dev_open(s: Services, a: dict) -> str:
    r = a["resolved"]
    await _act(s, r, {"cmd": "open", "link": r.get("link", "")})
    return f"Opened {r['app']}" + (f" at {r['link']}" if r.get("link") else "") + ". Read the screen to see it."


async def dev_install(s: Services, a: dict) -> str:
    r = a["resolved"]
    await _act(s, {"app": STORE}, {"cmd": "open", "link": f"market://details?id={r['app']}"})
    return (f"The Play Store page of {r['app']} is open. Check it (`device screen`), then press Install there "
            f"(a press in {STORE}).")


async def dev_remove(s: Services, a: dict) -> str:
    r = a["resolved"]
    await _act(s, r, {"cmd": "remove"})
    return f"Removing {r['app']} started; `device apps` shows when it's gone."


async def dev_tap(s: Services, a: dict) -> str:
    r = a["resolved"]
    await _act(s, r, {"cmd": "tap", "x": r["x"], "y": r["y"], "expect": r["label"], "long": r.get("hold", False)})
    return f"{'Long-pressed' if r.get('hold') else 'Tapped'} {_where(r)}. Read the screen to see the result."


async def dev_press(s: Services, a: dict) -> str:
    r = a["resolved"]
    await _act(s, r, {"cmd": "act", "x": r["x"], "y": r["y"], "expect": r["label"], "gesture": r["gesture"]})
    return f"{r['gesture']} {_where(r)}. Read the screen to see the result."


async def dev_type(s: Services, a: dict) -> str:
    r = a["resolved"]
    await _act(s, r, {"cmd": "act", "x": r["x"], "y": r["y"], "expect": r["label"], "gesture": "set_text",
                      "text": r["input"]})
    return f"Typed {len(r['input'])} characters {_where(r)}."


async def dev_swipe(s: Services, a: dict) -> str:
    r = a["resolved"]
    await _act(s, r, {"cmd": "swipe", "x": r["x"], "y": r["y"], "x2": r["x2"], "y2": r["y2"], "ms": r["ms"],
                      "expect": r["label"]})
    return f"Swiped in {r['app']} from ({r['x']},{r['y']}) to ({r['x2']},{r['y2']})."


async def dev_key(s: Services, a: dict) -> str:
    r = a["resolved"]
    if not side(s).key_allowed():
        raise ToolError(f"at most {KEYS_PER_MINUTE} Back/Home presses a minute")
    await _act(s, r, {"cmd": "key", "key": r["key"]})
    return f"Pressed {r['key']}."


async def dev_settings(s: Services, a: dict) -> str:
    r = a["resolved"]
    await _act(s, r, {"cmd": "settings", "setting": r["setting"], "level": r["level"]})
    return f"Set {r['setting']} to {r['level']} on Ampi's phone."


async def dev_clear(s: Services, a: dict) -> str:
    r = a["resolved"]
    await _act(s, r, {"cmd": "clear"})
    return f"Cleared the data of {r['app']}: it starts as if new (signed out)."


async def dev_permission(s: Services, a: dict) -> str:
    r = a["resolved"]
    await _act(s, r, {"cmd": "permission", "perm": r["perm"], "grant": r["grant"]})
    return {"grant": f"{r['app']} has the {r['perm']} permission now.", "deny": f"{r['app']} can't use {r['perm']} now.",
            "default": f"{r['app']} asks for {r['perm']} again when it needs it."}[r["grant"]]


async def dev_stop(s: Services, a: dict) -> str:
    await side(s).client.call({"cmd": "stop"}, acts=True)
    return "Ampi is stopped on the phone. Only the owner can let it control again, from its notification there."


# --- adopting a phone (src/ampi_hub) ------------------------------------------------------------------------------

def _serial(v: Any) -> str:
    if not isinstance(v, str) or not re.fullmatch(r"[A-Za-z0-9._:-]{1,64}", v):
        raise ToolError("a phone's serial, as `device phones` shows it")
    return v


FIELDS["serial"] = _serial


def _hub(s: Services) -> HubClient:
    h = side(s).hub
    if h is None:
        raise ToolError("Ampi's box isn't set up to adopt phones ([device] hub)")
    return h


async def dev_phones(s: Services, a: dict) -> str:
    from ampi_hub.adopt import view_text
    return view_text(await _hub(s).call({"cmd": "phones"}))


async def pre_adopt(s: Services, a: dict) -> dict:
    """The phone is fixed before the owner approves: this serial, with the model it has now, ready to adopt."""
    if not a.get("serial"):
        raise ToolError("which phone? Its serial, from `device phones`")
    got = await _hub(s).call({"cmd": "phones"})
    p = next((x for x in got.get("phones") or [] if x.get("serial") == a["serial"]), None)
    if p is None:
        raise ToolError("no phone with that serial is plugged in (`device phones`)")
    if p.get("state") != "device":
        raise ToolError("that phone hasn't allowed Ampi's box yet, or isn't ready (`device phones` says what to do)")
    if p.get("owner") not in ("", "app.ampi.device") or (p.get("owner") != "app.ampi.device" and p.get("accounts") != 0):
        raise ToolError("that phone can't be adopted: only a freshly reset phone without accounts can (`device phones`)")
    adopted = got.get("adopted") or {}
    return {"resolved": {"serial": a["serial"], "model": clean(p.get("model"), 60), "maker": clean(p.get("maker"), 40),
                         "android": clean(p.get("android"), 10), "patch": clean(p.get("patch"), 10),
                         "replaces": clean(adopted.get("model"), 60) if adopted and adopted.get("serial") != a["serial"] else ""}}


PRE_RESOLVE["device.adopt"] = pre_adopt


async def dev_adopt(s: Services, a: dict) -> str:
    r = a["resolved"]
    await _hub(s).call({"cmd": "adopt", "serial": r["serial"], "model": r["model"]})
    return (f"Adopting the {r['model']} started; it takes a minute or two. `device phones` shows each step, and what the "
            "owner does next.")


async def describe(s: Services, a: dict, op: str = "") -> str:
    r = a["resolved"]
    if op == "device.adopt":
        text = (f"Adopt the phone {r['maker']} {r['model']} (serial {r['serial']}, Android {r['android']}, security patch "
                f"{r['patch'] or '?'}) as Ampi's phone: install Ampi Device, make it the phone's administrator (only a "
                "factory reset undoes that), turn on its screen access and connect it to Ampi")
        if r.get("replaces"):
            text += f". It replaces {r['replaces']} as Ampi's phone"
        return text
    if "x" in r and op != "device.swipe":
        what = {"device.tap": "Long-press" if r.get("hold") else "Tap", "device.press": f"Press ({r.get('gesture')})",
                "device.type": "Type into"}.get(op, "Touch")
        text = f"{what} on Ampi's phone {_where(r)}"
        if op == "device.type":
            text += f":\n{clean(r['input'], 2000)}"
        return text
    if op == "device.swipe":
        return f"Swipe on Ampi's phone in {r['app']} from ({r['x']},{r['y']}) to ({r['x2']},{r['y2']})"
    return {"device.open": f"Open {r['app']} on Ampi's phone" + (f" at {r.get('link')}" if r.get("link") else ""),
            "device.install": f"Open the Play Store page of {r['app']} on Ampi's phone",
            "device.remove": f"REMOVE the app {r['app']} from Ampi's phone, with its data",
            "device.key": f"Press {r.get('key')} on Ampi's phone (now in {r.get('app')})",
            "device.settings": f"Change a setting on Ampi's phone: {r.get('setting')} to {r.get('level')}",
            "device.clear": f"CLEAR ALL DATA of {r['app']} on Ampi's phone (it is signed out; what it kept is gone)",
            "device.permission": {"grant": f"Give {r['app']} the {r.get('perm')} permission on Ampi's phone",
                                  "deny": f"Take the {r.get('perm')} permission from {r['app']} on Ampi's phone",
                                  "default": f"Let {r['app']} ask for {r.get('perm')} again on Ampi's phone"}.get(
                str(r.get("grant")), op)}.get(op, op)


def _describer(op: str):
    return lambda s, a: describe(s, a, op)


DEVICE_OPS = [
    Op("device.state", False, dev_state),
    Op("device.apps", False, dev_apps),
    Op("device.screen", False, dev_screen),
    Op("device.screenshot", False, dev_screenshot),
    Op("device.events", False, dev_events),
    Op("device.info", False, dev_info),
    Op("device.find", False, dev_find),
    Op("device.wait", False, dev_wait),
    Op("device.wake", False, dev_wake),
    Op("device.settings", False, dev_settings, _describer("device.settings"), "Setting on Ampi's phone"),
    Op("device.clear", True, dev_clear, _describer("device.clear"), "CLEAR app data on Ampi's phone"),
    Op("device.permission", True, dev_permission, _describer("device.permission"), "Permission on Ampi's phone"),
    Op("device.open", False, dev_open, _describer("device.open"), "Open app on Ampi's phone"),
    Op("device.install", False, dev_install, _describer("device.install"), "Play Store page on Ampi's phone"),
    Op("device.remove", True, dev_remove, _describer("device.remove"), "REMOVE app from Ampi's phone"),
    Op("device.tap", False, dev_tap, _describer("device.tap"), "Tap on Ampi's phone"),
    Op("device.press", False, dev_press, _describer("device.press"), "Press on Ampi's phone"),
    Op("device.type", False, dev_type, _describer("device.type"), "Type on Ampi's phone"),
    Op("device.swipe", False, dev_swipe, _describer("device.swipe"), "Swipe on Ampi's phone"),
    Op("device.key", False, dev_key, _describer("device.key"), "Key on Ampi's phone"),
    Op("device.stop", False, dev_stop),
    Op("device.phones", False, dev_phones),
    Op("device.adopt", True, dev_adopt, _describer("device.adopt"), "Adopt a phone as Ampi's phone"),
]
OPS.update({op.name: op for op in DEVICE_OPS})


def load(home_config: dict, home: Path | None = None) -> DeviceSide | None:
    rules = DeviceRules.parse(home_config.get("device"))
    if rules is None:
        return None
    return DeviceSide(DeviceClient(rules.address), rules, hub=HubClient(rules.hub),
                      state=home / "device-last-act" if home else None)

