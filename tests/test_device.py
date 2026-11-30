"""Ampi's own phone (ops_device): reading the screen, acting in an app the owner allowed, approvals, the guard around Ampi's
own Telegram chat, watchers, and the `device` command."""

from __future__ import annotations

import asyncio
import base64
import json

import pytest
from test_keeper import call, decide, files, pending
from test_tg_write import BRIDGE, fake_proc

from ampi_tools import client as cli
from ampi_tools import ops_device as dev
from ampi_tools import watch_spec as ws
from ampi_tools.keeper import Keeper
from ampi_tools.ops import Approvals, Policy, Services
from ampi_tools.ops_telegram import RunRegistry
from ampi_tools.server import Daemon
from ampi_tools.todoist import ToolError

WOLT, TG, SETTINGS = "com.wolt.android", "org.telegram.messenger", "com.android.settings"


def run(coro):
    return asyncio.run(coro)


def node(i, w, text, b, f="c", desc="", d=1):
    return {"i": i, "w": w, "p": -1, "d": d, "cls": "Button", "text": text, "desc": desc, "rid": "", "b": b, "f": f}


def wolt_screen():
    return {"app": WOLT, "cut": False,
            "windows": [{"i": 0, "type": "system", "app": "com.android.systemui", "title": "", "active": False,
                         "b": [0, 0, 1080, 136]},
                        {"i": 1, "type": "app", "app": WOLT, "title": "Wolt", "active": True, "b": [0, 0, 1080, 2400]}],
            "nodes": [node(0, 0, "11:12", [40, 40, 170, 90], f=""),
                      node(1, 1, "Noodle Story", [0, 150, 1080, 300], f=""),
                      node(2, 1, "Add to order", [100, 2000, 980, 2100]),
                      node(3, 1, "", [100, 400, 980, 500], f="e", desc="Search")]}


def telegram_screen(title):
    return {"app": TG, "cut": False,
            "windows": [{"i": 0, "type": "app", "app": TG, "title": "Telegram", "active": True, "b": [0, 0, 1080, 2400]}],
            "nodes": [node(0, 0, title, [200, 150, 800, 230], f=""),
                      node(1, 0, "Approve", [100, 1500, 500, 1600]),
                      node(2, 0, "", [0, 2200, 900, 2350], f="e", desc="Message")]}


class FakePhone:
    """The Ampi Device app, as ops_device sees it."""

    def __init__(self, screen=None):
        self.screen = screen or wolt_screen()
        self.calls: list[dict] = []
        self.stopped = False

    def _at(self, x, y):
        wins = {w["i"]: w for w in self.screen["windows"]}
        hits = [n for n in self.screen["nodes"] if n["b"][0] <= x < n["b"][2] and n["b"][1] <= y < n["b"][3]]
        if not hits:
            return {"app": self.screen["app"], "label": ""}
        n = min(hits, key=lambda n: (n["b"][2] - n["b"][0]) * (n["b"][3] - n["b"][1]))
        return {"app": wins[n["w"]]["app"], "label": n["text"] or n["desc"]}

    async def call(self, req, acts=False):
        self.calls.append(req)
        cmd = req["cmd"]
        if cmd == "state":
            return {"app": self.screen["app"], "stopped": self.stopped, "owner": True, "screen_on": True,
                    "locked": False, "width": 1080, "height": 2400}
        if self.stopped and cmd != "stop":
            raise ToolError(dev.REFUSALS["stopped"])
        if cmd == "layout":
            return json.loads(json.dumps(self.screen))
        if cmd == "at":
            return self._at(req["x"], req["y"])
        if cmd == "screenshot":
            return {"jpeg": base64.b64encode(b"\xff\xd8jpeg").decode(), "width": 720, "height": 1600, "scale": 1.5}
        if cmd == "apps":
            return {"apps": [{"app": WOLT, "label": "Wolt", "system": False}, {"app": SETTINGS, "label": "Settings",
                                                                                 "system": True}]}
        if cmd == "stop":
            self.stopped = True
            return {"stopped": True}
        if cmd in ("tap", "act", "swipe"):
            here = self._at(req["x"], req["y"])
            if here["app"] != req["app"]:
                raise ToolError(dev.REFUSALS["app_changed"])
            if "expect" in req and req["expect"] != here["label"]:
                raise ToolError(dev.REFUSALS["changed"])
        return {"done": True}

    def acted(self):
        return [c for c in self.calls if c["cmd"] in ("tap", "act", "swipe", "open", "remove", "key")]


RULES = {"apps": {WOLT: "full", SETTINGS: "ask", "com.bank.app": "off", "com.news": "read", TG: "full"},
         "guard": ["Ampi", "@my_ampi_bot"], "confirm_on_phone": True}


@pytest.fixture
def phone(tmp_path):
    def make(rules=None, screen=None):
        proc = tmp_path / "proc"
        fake_proc(proc, BRIDGE, 1, 10)
        fake_proc(proc, 500, BRIDGE, 20)
        fake_proc(proc, 501, 500, 21)
        fake_proc(proc, 600, BRIDGE, 30)
        fake_proc(proc, 601, 600, 31)
        fake_proc(proc, 700, 1, 40)
        p = FakePhone(screen)
        services = Services(device_side=dev.DeviceSide(p, dev.DeviceRules.parse(rules or RULES)))

        async def trusted(pid):
            return pid == BRIDGE

        d = Daemon(services, Approvals(tmp_path / "a.sqlite3"), Policy(), trusted, RunRegistry(proc),
                   keeper=Keeper(tmp_path / "w.sqlite3"))
        run(d.handle({"cmd": "runs.register", "pid": 500, "origin": "private"}, BRIDGE))
        run(d.handle({"cmd": "runs.register", "pid": 600, "origin": "group:friends"}, BRIDGE))
        return d, p

    return make


def ask(d, op, pid=501, **args):
    return run(d.handle({"cmd": "run", "ops": [{"op": op, "args": args}]}, pid))


def items(d):
    return run(d.handle({"cmd": "approvals.pending"}, BRIDGE))["items"]


# --- reading -----------------------------------------------------------------------------------------------

def test_the_screen_is_read_with_numbered_elements_and_kept_for_presses(phone):
    d, p = phone()
    out = ask(d, "device.screen")
    assert out["ok"], out
    sid = out["text"].split()[1]
    assert f"device press {sid} N" in out["text"]
    assert "#2 Button “Add to order” (540,2050) c" in out["text"] and "#3 Button “Search” (540,450) e" in out["text"]
    assert "Noodle Story" in out["text"]
    pressed = ask(d, "device.press", snapshot=sid, node=2)
    assert pressed["ok"] and "approval" not in pressed, pressed  # Wolt is "full" and this is the owner's chat
    assert p.calls[-1] == {"cmd": "act", "x": 540, "y": 2050, "expect": "Add to order", "gesture": "click", "app": WOLT}


def test_reading_is_for_the_owners_chat_and_watchers_only(phone):
    d, p = phone()
    for pid in (601, 700):  # a group, an unknown process
        out = ask(d, "device.screen", pid=pid)
        assert not out["ok"] and "own chat" in out["error"]
    assert ask(d, "device.state")["ok"] and "Phone: on screen: com.wolt.android" in ask(d, "device.state")["text"]
    apps = ask(d, "device.apps")["text"]
    assert "Wolt · com.wolt.android · full" in apps and "Settings · com.android.settings · ask · system" in apps


def test_apps_that_are_off_are_neither_shown_nor_photographed(phone):
    screen = wolt_screen()
    screen["windows"].append({"i": 2, "type": "app", "app": "com.bank.app", "title": "Bank", "active": False,
                              "b": [0, 1200, 1080, 2400]})
    screen["nodes"].append(node(4, 2, "Balance 1 234 €", [0, 1300, 1080, 1400], f=""))
    d, p = phone(screen=screen)
    text = ask(d, "device.screen")["text"]
    assert "Balance" not in text and "1 window(s) of apps that are off" in text
    out = ask(d, "device.screenshot")
    assert not out["ok"] and "off for Ampi" in out["error"]
    screen["app"] = "com.bank.app"
    assert "isn't read" in ask(d, "device.screen")["error"]


def test_a_screenshot_comes_back_as_a_picture(phone):
    d, _ = phone()
    out = ask(d, "device.screenshot")
    assert out["ok"] and base64.b64decode(out["jpeg"]) == b"\xff\xd8jpeg" and "multiply its pixels by 1.5" in out["text"]


# --- acting and the owner's modes ----------------------------------------------------------------------------

def test_modes_full_ask_read_off(phone):
    d, p = phone()
    assert ask(d, "device.tap", app=WOLT, x=540, y=2050)["ok"]
    assert p.calls[-1]["expect"] == "Add to order"
    asked = ask(d, "device.open", app=SETTINGS)
    assert asked["approval"] and not [c for c in p.acted() if c["cmd"] == "open"]
    (item,) = items(d)
    assert "Open com.android.settings on Ampi's phone" in item["summary"]
    assert "read" in ask(d, "device.open", app="com.news")["error"] and "off" in ask(d, "device.open", app="com.bank.app")["error"]
    unknown = ask(d, "device.open", app="org.example.other")  # not listed: the default, "ask"
    assert unknown["approval"]


def test_groups_and_unknown_processes_get_nothing_not_even_a_look(phone):
    d, p = phone()
    for pid in (601, 700):
        out = ask(d, "device.tap", pid=pid, app=WOLT, x=540, y=2050)
        assert not out["ok"] and "only for the owner's own chat" in out["error"]
    assert p.calls == [] and items(d) == []  # the phone wasn't even asked what is at that point


def test_an_ask_approval_shows_the_label_and_expires(phone):
    d, p = phone(rules={"apps": {WOLT: "ask"}})
    ask(d, "device.tap", app=WOLT, x=540, y=2050)
    (item,) = items(d)
    assert "Tap on Ampi's phone in com.wolt.android at (540,2050) on “Add to order”" in item["summary"]
    row = d.approvals.get(item["id"])
    assert row["expires"] and row["expires"] - row["created"] <= 900  # a screen doesn't stay the same for days


def test_an_approved_tap_lands_only_on_what_was_shown(phone):
    d, p = phone(rules={"apps": {WOLT: "ask"}})
    ask(d, "device.tap", app=WOLT, x=540, y=2050)
    (item,) = items(d)
    p.screen["nodes"][2]["text"] = "Pay 41.90 €"  # the screen changed while the owner was deciding
    run(d.handle({"cmd": "approvals.notified", "id": item["id"], "message_id": 9}, BRIDGE))
    out = run(d.handle({"cmd": "approvals.decide", "id": item["id"], "approve": True, "nonce": item["nonce"],
                        "message_id": 9}, BRIDGE))
    assert out["status"] == "failed" and "screen changed" in out["text"]


def test_the_target_app_is_fixed_and_checked(phone):
    d, p = phone()
    out = ask(d, "device.tap", app=SETTINGS, x=540, y=2050)
    assert not out["ok"] and "is com.wolt.android, not com.android.settings" in out["error"]
    assert "never touched" in ask(d, "device.open", app="app.ampi.device")["error"]
    assert not ask(d, "device.open", app="not a package")["ok"]
    for bad in ("intent:#Intent;end", "file:///sdcard/x", "content://x", "javascript:alert(1)"):
        assert not ask(d, "device.open", app=WOLT, link=bad)["ok"], bad
    assert ask(d, "device.open", app=WOLT, link="https://wolt.com/fi/fin/helsinki")["ok"]


def test_press_by_label_needs_exactly_one(phone):
    d, p = phone()
    assert ask(d, "device.press", app=WOLT, label="Add to order")["ok"]
    p.screen["nodes"].append(node(9, 1, "Add to order", [100, 2200, 980, 2300]))
    assert "2 elements" in ask(d, "device.press", app=WOLT, label="Add to order")["error"]
    assert "no element" in ask(d, "device.press", app=WOLT, label="Checkout")["error"]


def test_typing_replaces_the_fields_text(phone):
    d, p = phone()
    out = ask(d, "device.type", app=WOLT, label="Search", input="ramen")
    assert out["ok"], out
    assert p.calls[-1] == {"cmd": "act", "x": 540, "y": 450, "expect": "Search", "gesture": "set_text", "text": "ramen",
                           "app": WOLT}


def test_removing_an_app_always_asks(phone):
    d, p = phone()
    out = ask(d, "device.remove", app=WOLT)
    assert out["approval"] and "REMOVE the app com.wolt.android" in items(d)[0]["summary"]


def test_one_change_per_request(phone):
    d, _ = phone()
    out = run(d.handle({"cmd": "run", "ops": [{"op": "device.key", "args": {"key": "back"}},
                                               {"op": "device.key", "args": {"key": "home"}}]}, 501))
    assert not out["ok"] and "one action" in out["error"]


# --- the off switch -----------------------------------------------------------------------------------------

def test_stop_is_the_owners_and_ends_everything(phone):
    d, p = phone()
    assert "own chat" in ask(d, "device.stop", pid=601)["error"]
    assert ask(d, "device.stop")["ok"] and p.stopped
    assert "stopped Ampi" in ask(d, "device.screen")["error"]
    assert "stopped Ampi" in ask(d, "device.tap", app=WOLT, x=540, y=2050)["error"]


# --- the guard: Ampi's own Telegram chat -----------------------------------------------------------------------

def test_ampis_own_chat_is_never_touched_or_read(phone):
    d, p = phone(screen=telegram_screen("Ampi"))
    out = ask(d, "device.tap", app=TG, x=300, y=1550)
    assert not out["ok"] and "Ampi's own Telegram chat" in out["error"]
    assert not [c for c in p.acted() if c["cmd"] == "tap"]
    out = ask(d, "device.screen")
    assert not out["ok"] and "Approve" not in json.dumps(out) and p.calls[-1] == {"cmd": "key", "key": "back"}
    assert not ask(d, "device.screenshot")["ok"]
    assert not ask(d, "device.press", app=TG, label="Approve")["ok"]
    assert ask(d, "device.key", key="back")["ok"]  # leaving always works


def test_the_guard_matches_the_title_or_the_username(phone):
    rules = dev.DeviceRules.parse(RULES)
    assert dev.guarded(rules, telegram_screen("ampi"))
    assert dev.guarded(rules, telegram_screen("Ampi via @my_ampi_bot"))
    assert not dev.guarded(rules, telegram_screen("Anna"))
    lower = telegram_screen("Anna")
    lower["nodes"].append(node(5, 0, "Ampi", [100, 1800, 500, 1900], f=""))  # someone's message saying "Ampi"
    assert not dev.guarded(rules, lower)
    assert not dev.guarded(rules, wolt_screen())
    d, p = phone(screen=telegram_screen("Anna"))
    assert ask(d, "device.type", app=TG, label="Message", input="hi")["ok"]


def test_telegram_waits_until_the_bot_is_named(phone):
    d, p = phone(rules={"apps": {TG: "full"}}, screen=telegram_screen("Anna"))
    out = ask(d, "device.screen")
    assert not out["ok"] and "guard" in out["error"]


def test_config_is_checked():
    assert dev.DeviceRules.parse(None) is None
    for bad in ({"default": "maybe"}, {"apps": {"wolt": "full"}}, {"apps": {WOLT: "yes"}}, {"guard": "Ampi"},
                {"address": "tcp:10.0.0.5:7310"}, {"other": 1}):
        with pytest.raises(ValueError):
            dev.DeviceRules.parse(bad)
    assert dev.DeviceRules.parse({"address": "tcp:127.0.0.1:7310"}).mode("x.y") == "ask"


# --- watchers -------------------------------------------------------------------------------------------------

ORDER = '''
name = "reorder"
description = "Adds the usual to the Wolt basket"

[[triggers]]
type = "manual"

[[steps]]
id = "open"
type = "adapter"
op = "device.open"
args = { app = "com.wolt.android" }

[[steps]]
id = "add"
type = "adapter"
op = "device.press"
args = { app = "com.wolt.android", label = "Add to order" }
'''


def test_a_watcher_acts_only_in_the_app_it_declared(phone):
    d, p = phone(rules={"apps": {WOLT: "full", SETTINGS: "ask"}})
    resp = call(d, {"cmd": "watch.propose", "profile": "personal", "name": "reorder", "files": files(ORDER),
                    "request": "reorder", "requester": "you"})
    assert resp["ok"] and resp["risk"] == "medium", resp
    (item,) = pending(d)
    assert "device.press → app: com.wolt.android" in item["summary"]
    assert decide(d, item, "all", confirmed=True)["status"] == "done"
    origin = f"watcher:personal/reorder@{resp['hash'][:12]}"
    out = call(d, {"cmd": "watch.run", "origin": origin, "step": "add",
                   "ops": [{"op": "device.press", "args": {"app": WOLT, "label": "Add to order"}}]})
    assert out["ok"] and "approval" not in out, out
    other = call(d, {"cmd": "watch.run", "origin": origin, "step": "add",
                     "ops": [{"op": "device.press", "args": {"app": SETTINGS, "label": "Wi-Fi"}}]})
    assert not other["ok"]
    stop = call(d, {"cmd": "watch.run", "origin": origin, "step": "add", "ops": [{"op": "device.stop", "args": {}}]})
    assert not stop["ok"] and not p.stopped


def test_an_ask_app_asks_even_an_approved_watcher(phone):
    d, p = phone(rules={"apps": {WOLT: "ask"}})
    resp = call(d, {"cmd": "watch.propose", "profile": "personal", "name": "reorder", "files": files(ORDER),
                    "request": "reorder", "requester": "you"})
    decide(d, pending(d)[0], "all", confirmed=True)
    out = call(d, {"cmd": "watch.run", "origin": f"watcher:personal/reorder@{resp['hash'][:12]}", "step": "add",
                   "ops": [{"op": "device.press", "args": {"app": WOLT, "label": "Add to order"}}], "ttl_seconds": 600})
    assert out["ok"] and out.get("approval"), out


def test_a_variable_app_makes_a_watcher_high_risk():
    spec = ws.parse({"watcher.toml": ORDER.replace('app = "com.wolt.android", label', 'app = "{{item.app}}", label')
                     .replace('type = "manual"', 'type = "manual"').encode()})
    assert ws.risk(ws.manifest(spec))[0] == "high"


# --- the command -----------------------------------------------------------------------------------------------

def test_the_command_builds_the_right_requests():
    p = cli.device_parser()
    assert cli.device_ops(p.parse_args(["press", "a1b2c3d4", "12"])) == [
        {"op": "device.press", "args": {"snapshot": "a1b2c3d4", "node": 12, "gesture": "click"}}]
    assert cli.device_ops(p.parse_args(["press", WOLT, "--label", "Add to order"])) == [
        {"op": "device.press", "args": {"app": WOLT, "label": "Add to order", "gesture": "click"}}]
    assert cli.device_ops(p.parse_args(["type", WOLT, "--label", "Search", "--text", "ramen"]))[0]["args"]["input"] == "ramen"
    assert cli.device_ops(p.parse_args(["tap", WOLT, "540", "2050", "--hold"])) == [
        {"op": "device.tap", "args": {"app": WOLT, "x": 540, "y": 2050, "hold": True}}]
    assert cli.device_ops(p.parse_args(["shot"])) == [{"op": "device.screenshot", "args": {}}]
    with pytest.raises(SystemExit):
        cli.device_ops(p.parse_args(["press", "a1b2c3d4"]))


def test_a_screenshot_is_saved_in_the_workspace(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(cli, "request", lambda payload, timeout=0: {"ok": True, "text": "Screenshot of x",
                                                                    "jpeg": base64.b64encode(b"img").decode()})
    assert cli.device_main(["shot"]) == 0
    (saved,) = (tmp_path / "device").glob("shot-*.jpg")
    assert saved.read_bytes() == b"img"


# --- after the review ---------------------------------------------------------------------------------------------

def split(title, tg_top=1200):
    """Telegram in the bottom half of a split screen, Wolt on top."""
    screen = wolt_screen()
    screen["windows"][1]["b"] = [0, 0, 1080, 1180]
    screen["windows"].append({"i": 2, "type": "app", "app": TG, "title": "Telegram", "active": False,
                              "b": [0, tg_top, 1080, 2400]})
    screen["nodes"] = screen["nodes"][:3] + [node(5, 2, title, [200, tg_top + 40, 800, tg_top + 120], f=""),
                                             node(6, 2, "Approve", [100, 2000, 500, 2100])]
    return screen


def test_the_guard_sees_telegram_in_split_screen(phone):
    rules = dev.DeviceRules.parse(RULES)
    assert dev.guarded(rules, split("Ampi"))
    assert not dev.guarded(rules, split("Anna"))
    d, p = phone(screen=split("Ampi"))
    out = ask(d, "device.tap", app=WOLT, x=540, y=600)  # even a tap in the other app: nothing while the chat shows
    assert not out["ok"] and "Ampi's own Telegram chat" in out["error"]


def test_other_telegram_apps_count_too():
    rules = dev.DeviceRules.parse(RULES)
    for app in ("org.telegram.plus", "com.example.telegramx", "tw.nekomimi.nekogram"):
        screen = telegram_screen("Ampi")
        screen["windows"][0]["app"] = app
        screen["app"] = app
        assert dev.guarded(rules, screen), app


def test_system_panels_are_neither_read_nor_touched(phone):
    screen = wolt_screen()
    screen["windows"].insert(0, {"i": 3, "type": "system", "app": dev.SYSTEM_UI, "title": "", "active": True,
                                 "b": [0, 0, 1080, 1400]})  # the notification shade, pulled down
    screen["nodes"].append(node(7, 3, "Bank: 1 234 € received", [0, 300, 1080, 400], f=""))
    d, p = phone(screen=screen)
    out = ask(d, "device.screen")
    assert not out["ok"] and "system panel" in out["error"] and "Bank" not in json.dumps(out)
    assert p.calls[-1] == {"cmd": "key", "key": "back"}
    assert not ask(d, "device.screenshot")["ok"]
    out = ask(d, "device.tap", app=dev.SYSTEM_UI, x=540, y=350)
    assert not out["ok"] and "system's own panels" in out["error"]
    for key in ("notifications", "quick_settings", "recents"):
        assert not ask(d, "device.key", key=key)["ok"]


def test_the_status_bar_alone_is_fine(phone):
    d, _ = phone()
    assert ask(d, "device.screen")["ok"]  # wolt_screen has the 136-pixel status bar of systemui


def test_telegram_links_and_long_presses_are_never_used(phone):
    d, p = phone(screen=telegram_screen("Anna"))
    for link in ("tg://resolve?domain=my_ampi_bot", "https://t.me/my_ampi_bot", "https://web.telegram.org/k/",
                 "https://user@T.ME/x", "http://telegram.me/x"):
        out = ask(d, "device.open", app="com.android.chrome", link=link)
        assert not out["ok"] and "Telegram" in out["error"], link
    out = ask(d, "device.tap", app=TG, x=300, y=2275, hold=True)
    assert not out["ok"] and "long presses" in out["error"]
    out = ask(d, "device.press", app=TG, label="Message", gesture="long")
    assert not out["ok"] and "long presses" in out["error"]


def test_a_press_from_an_old_screen_must_still_be_that_element(phone):
    d, p = phone()
    sid = ask(d, "device.screen")["text"].split()[1]
    p.screen["nodes"][2]["text"] = "Remove all"  # a dialog or a moved list put something else there
    out = ask(d, "device.press", snapshot=sid, node=2)
    assert not out["ok"] and "screen changed" in out["error"]
    assert not [c for c in p.acted() if c["cmd"] == "act"]


def test_a_label_covered_by_something_else_is_refused(phone):
    d, p = phone()
    p.screen["nodes"].append(node(8, 1, "Delete account", [300, 2020, 800, 2080]))  # on top of “Add to order”
    out = ask(d, "device.press", app=WOLT, label="Add to order")
    assert not out["ok"] and "screen changed" in out["error"]


def test_unlabelled_points_only_in_the_owners_chat_on_full(phone):
    d, p = phone(rules={"apps": {WOLT: "ask"}})
    out = ask(d, "device.tap", app=WOLT, x=50, y=1000)  # nothing there has a label
    assert not out["ok"] and "nothing labelled" in out["error"]
    d, p = phone()
    assert ask(d, "device.tap", app=WOLT, x=50, y=1000)["ok"]


def test_install_counts_the_store_too(phone):
    d, p = phone(rules={"apps": {WOLT: "full", dev.STORE: "off"}})
    assert "Play Store is off" in ask(d, "device.install", app=WOLT)["error"]
    d, p = phone(rules={"apps": {WOLT: "full", dev.STORE: "ask"}})
    assert ask(d, "device.install", app=WOLT)["approval"]
    d, p = phone(rules={"apps": {WOLT: "full", dev.STORE: "full"}})
    assert ask(d, "device.install", app=WOLT)["ok"] and p.calls[-1]["app"] == dev.STORE


def test_no_swipes_from_the_edges(phone):
    d, _ = phone()
    for x, y in ((540, 2390), (540, 5), (3, 1200), (1078, 1200)):
        out = ask(d, "device.swipe", app=WOLT, x=x, y=y, x2=540, y2=1200)
        assert not out["ok"] and "edges" in out["error"], (x, y)
    assert ask(d, "device.swipe", app=WOLT, x=540, y=2050, x2=540, y2=800)["ok"]


def test_the_bridge_learns_when_ampi_last_acted(phone):
    d, _ = phone()
    assert run(d.handle({"cmd": "device.quiet"}, BRIDGE))["since"] is None
    ask(d, "device.tap", app=WOLT, x=540, y=2050)
    since = run(d.handle({"cmd": "device.quiet"}, BRIDGE))["since"]
    assert since is not None and since < 5
    assert not run(d.handle({"cmd": "device.quiet"}, 501))["ok"]  # only the bridge asks


def test_a_watcher_opens_only_the_link_it_declared(phone):
    d, p = phone(rules={"apps": {"com.android.chrome": "full"}})
    toml = ORDER.replace('op = "device.open"\nargs = { app = "com.wolt.android" }',
                         'op = "device.open"\nargs = { app = "com.android.chrome", link = "https://example.com/menu" }')
    resp = call(d, {"cmd": "watch.propose", "profile": "personal", "name": "reorder", "files": files(toml),
                    "request": "x", "requester": "you"})
    decide(d, pending(d)[0], "all", confirmed=True)
    origin = f"watcher:personal/reorder@{resp['hash'][:12]}"
    ok = call(d, {"cmd": "watch.run", "origin": origin, "step": "open", "ops": [
        {"op": "device.open", "args": {"app": "com.android.chrome", "link": "https://example.com/menu"}}]})
    assert ok["ok"] and "approval" not in ok, ok
    other = call(d, {"cmd": "watch.run", "origin": origin, "step": "open", "ops": [
        {"op": "device.open", "args": {"app": "com.android.chrome", "link": "https://evil.example/x"}}]})
    assert not other["ok"]


# --- the bridge: the owner's input right after an action on the phone -------------------------------------------

class Quiet:
    def __init__(self, since):
        self.value = since

    async def since(self):
        return self.value


def bridge_bot(since):
    from types import SimpleNamespace as NS
    sent, answered = [], []

    async def send_text(chat, thread, text, markdown=True):
        sent.append(text)

    async def answer(cq_id, text=None):
        answered.append(text)

    b = NS(device_quiet=Quiet(since), profile=NS(owner_ids={42}, name="personal"), _send_text=send_text,
           api=NS(answer_callback_query=answer))
    return b, sent, answered


def test_the_owners_input_right_after_an_action_on_the_phone_is_ignored():
    from assistant_bridge.bot import DEVICE_QUIET, ProfileBot
    check = ProfileBot._typed_on_ampis_phone
    msg = {"message": {"from": {"id": 42}, "chat": {"id": 42}, "text": "send the email"}}
    b, sent, _ = bridge_bot(3.0)
    assert run(check(b, msg)) and "Ignored" in sent[0]
    b, sent, answered = bridge_bot(3.0)
    assert run(check(b, {"callback_query": {"id": "q", "from": {"id": 42}, "data": "ap:1:x:y"}})) and answered
    for since in (None, DEVICE_QUIET + 1):
        b, sent, _ = bridge_bot(since)
        assert not run(check(b, msg)) and not sent
    b, sent, _ = bridge_bot(1.0)
    assert not run(check(b, {"message": {"from": {"id": 42}, "chat": {"id": 42}, "text": "/cancel"}}))
    assert not run(check(b, {"message": {"from": {"id": 7}, "chat": {"id": 7}, "text": "hi"}}))  # not the owner
    b.device_quiet = None
    assert not run(check(b, msg))
