"""A minimal Ampi Device on a Unix socket: JSON line in, JSON line out, close (what ampi-tools' ops_device talks to).

Mirrors tests/test_device.py's FakePhone and the Java source (device/src/app/ampi/device/Hands.java and Abilities.java):
- framing: a line of 64 KB or more, or no newline within 10 s, closes the connection without an answer;
- {"ok": true, "data": {...}} or {"ok": false, "error": CODE}; a request that is not a JSON object, an unknown
  cmd or a missing field is "bad_request";
- state, apps, info and stop answer even when the owner has stopped Ampi; everything else says "stopped" then;
- `until` (epoch ms): a request that arrives after it is refused as "late" (not for state/apps/info/stop);
- tap, act and swipe check app and the label at the point (`expect`): own_app, system_ui, app_changed, guarded, changed.

    agent = DeviceAgent(path).start()
    agent.screen = {...}                  # what layout returns (windows and nodes, as FakePhone's screens)
    agent.refuse("screenshot", "too_soon") # scripted refusal for the next call of a cmd
    agent.calls("tap")                    # the requests received
"""

from __future__ import annotations

import base64
import json
import os
import socket
import socketserver
import threading
import time
from pathlib import Path
from typing import Any

MAX_LINE = 64 * 1024
OWN = "app.ampi.device"
SYSTEM_UI = "com.android.systemui"
ALWAYS = ("state", "apps", "info", "stop")  # answered even when stopped, and whatever `until` says
PERMS = ("camera", "microphone", "location", "notifications", "photos", "contacts")
SETTINGS = ("sound", "volume_media", "volume_ring", "volume_alarm", "brightness", "screen_timeout", "wifi", "location")
WOLT = "com.wolt.android"


def node(i: int, w: int, text: str, b: list[int], f: str = "c", desc: str = "") -> dict:
    return {"i": i, "w": w, "p": -1, "d": 1, "cls": "Button", "text": text, "desc": desc, "rid": "", "b": b, "f": f}


def default_screen() -> dict:
    """Wolt in front of the status bar (FakePhone's wolt_screen)."""
    return {"app": WOLT, "cut": False,
            "windows": [{"i": 0, "type": "system", "app": SYSTEM_UI, "title": "", "active": False, "b": [0, 0, 1080, 136]},
                        {"i": 1, "type": "app", "app": WOLT, "title": "Wolt", "active": True, "b": [0, 0, 1080, 2400]}],
            "nodes": [node(0, 0, "11:12", [40, 40, 170, 90], f=""),
                      node(1, 1, "Noodle Story", [0, 150, 1080, 300], f=""),
                      node(2, 1, "Add to order", [100, 2000, 980, 2100]),
                      node(3, 1, "", [100, 400, 980, 500], f="e", desc="Search")]}


class No(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class DeviceAgent:
    def __init__(self, path: Path | str):
        self.path = str(path)
        self.screen = default_screen()
        self.apps = [{"app": WOLT, "label": "Wolt", "system": False},
                     {"app": "com.android.settings", "label": "Settings", "system": True}]
        self.stopped = False
        self.owner = True
        self.screen_on = True
        self.guarded: set[str] = set()  # apps a login was just typed into
        self.links = ("https:", "http:", "market:")  # what some app on the phone opens
        self.boot = "b0"
        self.events: list[dict] = []
        self.info: dict[str, Any] = {"model": "Google Pixel 6", "android": "16", "patch": "2026-10-05", "battery": 80,
                                     "charging": True, "free_mb": 20000, "total_mb": 100000, "wifi": True,
                                     "wifi_connected": True, "location": True, "volume_media": 50, "volume_ring": 50,
                                     "volume_alarm": 50, "muted": False, "brightness_auto": True, "brightness": 40,
                                     "screen_timeout": 60}
        self.log: list[dict] = []  # every parsed request, in order: {"request", "reply", "late_ms"}
        self.refusals: list[list] = []  # [cmd, code, times left]
        self.cv = threading.Condition()
        self._server: socketserver.UnixStreamServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> "DeviceAgent":
        agent = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self) -> None:
                agent._serve(self.request)

        class Server(socketserver.UnixStreamServer):  # one request at a time, as the phone does
            def handle_error(self, request, client_address):
                pass

        if os.path.exists(self.path):
            os.unlink(self.path)
        self._server = Server(self.path, Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.1},
                                        name="fake-device-agent", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(5)

    # --- what a test sets up and reads ----------------------------------------------------------------------

    def refuse(self, cmd: str, code: str, times: int = 1) -> None:
        """The next `times` requests of `cmd` that get past the stop and `until` checks answer this refusal code."""
        self.refusals.append([cmd, code, times])

    def calls(self, cmd: str | None = None) -> list[dict]:
        """The requests received (parsed), optionally of one cmd."""
        with self.cv:
            return [e["request"] for e in self.log if cmd is None or e["request"].get("cmd") == cmd]

    def wait_call(self, cmd: str, nth: int = 1, timeout: float = 10.0) -> dict:
        deadline = time.monotonic() + timeout
        with self.cv:
            while len(hits := [e["request"] for e in self.log if e["request"].get("cmd") == cmd]) < nth:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise AssertionError(f"the fake device agent never got request {nth} of {cmd}")
                self.cv.wait(left)
            return hits[nth - 1]

    # --- serving --------------------------------------------------------------------------------------------

    def _serve(self, conn: socket.socket) -> None:
        conn.settimeout(10)
        line = b""
        try:
            while True:
                c = conn.recv(1)
                if not c or c == b"\n":  # (EOF ends the line too, as in Hands.readLine)
                    break
                if len(line) >= MAX_LINE:
                    return  # too long: closed, no answer
                line += c
        except OSError:
            return
        try:
            req = json.loads(line.decode("utf-8", "replace"))
            if not isinstance(req, dict):
                raise ValueError
        except ValueError:
            reply: dict = {"ok": False, "error": "bad_request"}
        else:
            try:
                reply = {"ok": True, "data": self._handle(req)}
            except (No, KeyError, TypeError, ValueError) as e:
                reply = {"ok": False, "error": e.code if isinstance(e, No) else "bad_request"}
            with self.cv:
                self.log.append({"request": req, "reply": reply})
                self.cv.notify_all()
        try:
            conn.sendall(json.dumps(reply).encode() + b"\n")
        except OSError:
            pass

    def _handle(self, r: dict) -> dict:
        cmd = r.get("cmd")
        if cmd == "state":
            return {"version": 1, "app": self.screen["app"], "stopped": self.stopped, "owner": self.owner,
                    "screen_on": self.screen_on, "locked": False, "width": 1080, "height": 2400}
        if cmd == "apps":
            return {"apps": self.apps}
        if cmd == "info":
            return dict(self.info)
        if cmd == "stop":
            self.stopped = True
            return {"stopped": True}
        if self.stopped:
            raise No("stopped")
        until = r.get("until", 0)
        if until and int(time.time() * 1000) > until:
            raise No("late")
        for entry in self.refusals:
            if entry[0] == cmd and entry[2] > 0:
                entry[2] -= 1
                raise No(entry[1])
        if cmd == "layout":
            return json.loads(json.dumps(self.screen))
        if cmd == "events":
            after = r.get("after", 0) if r.get("boot") == self.boot else 0
            out = [e for e in self.events if e["seq"] > after]
            newest = max([e["seq"] for e in self.events] + [0])
            return {"boot": self.boot, "events": out, "last": out[-1]["seq"] if out else after, "newest": newest,
                    "more": False}
        if cmd == "at":
            h = self._hit(int(r["x"]), int(r["y"]))
            return {"app": h[0], "label": h[1]}
        if cmd == "screenshot":
            if self.guarded:
                raise No("guarded")
            return {"jpeg": base64.b64encode(b"\xff\xd8jpeg").decode(), "width": 720, "height": 1600, "scale": 1.5}
        if cmd in ("tap", "act", "swipe"):
            self._check(r, int(r["x"]), int(r["y"]))
            return {"done": True}
        if cmd == "key":
            if r["key"] not in ("back", "home"):
                raise No("bad_request")
            return {"done": True}
        if cmd == "open":
            app, link = str(r["app"]), str(r.get("link", ""))
            if app == OWN:
                raise No("own_app")
            if link:
                if not link.startswith(self.links):
                    raise No("no_link")
            elif app not in [a["app"] for a in self.apps]:
                raise No("no_app")
            return {"done": True}
        if cmd == "wake":
            self.screen_on = True
            return {"screen_on": True}
        if cmd in ("remove", "clear", "permission", "settings"):
            return self._admin(cmd, r)
        raise No("bad_request")

    def _hit(self, x: int, y: int) -> tuple[str, str]:
        """The app of the top window at a point and the smallest label in it (windows are listed top first)."""
        for w in self.screen["windows"]:
            b = w["b"]
            if b[0] <= x < b[2] and b[1] <= y < b[3]:
                best, label = None, ""
                for n in self.screen["nodes"]:
                    nb = n["b"]
                    text = (n["text"] or n["desc"]).strip()
                    if n["w"] == w["i"] and text and nb[0] <= x < nb[2] and nb[1] <= y < nb[3]:
                        area = (nb[2] - nb[0]) * (nb[3] - nb[1])
                        if best is None or area < best:
                            best, label = area, text
                return w["app"], label
        return "", ""

    def _check(self, r: dict, x: int, y: int) -> None:
        want = str(r["app"])
        if want == OWN:
            raise No("own_app")
        app, label = self._hit(x, y)
        if app == OWN:
            raise No("own_app")
        if app in ("", SYSTEM_UI):
            raise No("system_ui")
        if want != app:
            raise No("app_changed")
        if app in self.guarded:
            raise No("guarded")
        if "expect" in r and str(r["expect"]) != label:
            raise No("changed")

    def _admin(self, cmd: str, r: dict) -> dict:
        if not self.owner:
            raise No("not_owner")
        if cmd == "settings":
            if r["setting"] not in SETTINGS:
                raise No("no_setting")
            r["level"]
            return {"done": True}
        app = str(r["app"])
        if app == OWN:
            raise No("own_app")
        known = next((a for a in self.apps if a["app"] == app), None)
        if known is None:
            raise No("no_app")
        if known["system"]:
            raise No("system_app")
        if cmd == "permission":
            if r["perm"] not in PERMS or r["grant"] not in ("grant", "deny", "default"):
                raise No("bad_request")
        return {"done": True}
