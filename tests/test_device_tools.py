"""The phone's further tools (ops_device): info, find, wait, wake (reads) and settings, clear, permission (changes)."""

from __future__ import annotations

from test_device import BRIDGE, SETTINGS, WOLT, FakePhone, ask, items, phone, run  # noqa: F401 (fixture)

from ampi_tools import client as cli
from ampi_tools import ops_device as dev
from ampi_tools import watch_spec as ws

INFO = {"model": "Google Pixel 6", "android": "15", "patch": "2026-10-05", "battery": 81, "charging": True, "free_mb": 90000,
        "total_mb": 120000, "wifi": True, "wifi_connected": True, "location": False, "volume_media": 40, "volume_ring": 0,
        "volume_alarm": 80, "muted": False, "brightness_auto": False, "brightness": 30, "screen_timeout": 60}


class Phone(FakePhone):
    async def call(self, req, acts=False):
        if req["cmd"] == "info":
            self.calls.append(req)
            return dict(INFO)
        if req["cmd"] == "wake":
            self.calls.append(req)
            return {"screen_on": True}
        return await super().call(req, acts)


def make(phone, **kw):
    d, p = phone(**kw)
    q = Phone(p.screen)
    d.services.device_side.client = q
    return d, q


def test_info_tells_the_phones_state(phone):
    d, _ = make(phone)
    text = ask(d, "device.info")["text"]
    assert "Google Pixel 6, Android 15 (security patch 2026-10-05)" in text and "battery 81% charging" in text
    assert "Wi-Fi connected" in text and "brightness 30%" in text and "screen timeout 60 s" in text


def test_find_numbers_the_matches_for_a_press(phone):
    d, p = make(phone)
    out = ask(d, "device.find", look_for="add to")
    assert out["ok"], out
    sid = out["text"].split()[1]
    assert "#2 Button “Add to order” (540,2050) c" in out["text"]
    assert ask(d, "device.press", snapshot=sid, node=2)["ok"]
    assert "Nothing on screen" in ask(d, "device.find", look_for="checkout")["text"]


def test_wait_returns_when_the_text_shows_or_says_what_is_there(phone, monkeypatch):
    d, p = make(phone)
    sleeps = []

    async def no_sleep(s):
        sleeps.append(s)
        p.screen["nodes"][1]["text"] = "Order sent"

    monkeypatch.setattr(dev.asyncio, "sleep", no_sleep)
    out = ask(d, "device.wait", look_for="order sent", within=5)
    assert out["ok"] and "There after waiting" in out["text"] and "Order sent" in out["text"] and len(sleeps) == 1
    clock = iter(range(0, 1000, 3))
    monkeypatch.setattr(dev.time, "monotonic", lambda: next(clock))
    out = ask(d, "device.wait", look_for="never there", within=4)
    assert "Not there after 4 s: on top is com.wolt.android" in out["text"]
    assert not ask(d, "device.wait", within=4)["ok"]  # waits for something
    assert not ask(d, "device.wait", look_for="x", within=99)["ok"]


def test_wake_is_free_in_the_owners_chat_only(phone):
    d, p = make(phone)
    assert ask(d, "device.wake")["text"] == "The screen is on."
    assert not ask(d, "device.wake", pid=601)["ok"]


def test_settings_always_ask_and_are_checked_first(phone):
    d, p = make(phone)
    out = ask(d, "device.settings", setting="brightness", level=70)
    assert out["approval"] and "Change a setting on Ampi's phone: brightness to 70" in items(d)[0]["summary"]
    for setting, level in (("brightness", "300"), ("wifi", "maybe"), ("screen_timeout", "45"), ("bluetooth", "on")):
        assert not ask(d, "device.settings", setting=setting, level=level)["ok"], setting
    off = make(phone, rules={"apps": {SETTINGS: "off"}})[0]
    assert "off for Ampi" in ask(off, "device.settings", setting="sound", level="off")["error"]


def test_an_approved_setting_reaches_the_phone(phone):
    d, p = make(phone, rules={"apps": {WOLT: "full"}})  # (no fingerprint on the owner's phone here)
    ask(d, "device.settings", setting="screen_timeout", level="300")
    (item,) = items(d)
    run(d.handle({"cmd": "approvals.notified", "id": item["id"], "message_id": 9}, BRIDGE))
    out = run(d.handle({"cmd": "approvals.decide", "id": item["id"], "approve": True, "nonce": item["nonce"],
                        "message_id": 9}, BRIDGE))
    assert out["status"] == "done", out
    assert {"cmd": "settings", "setting": "screen_timeout", "level": "300", "app": SETTINGS}.items() <= p.calls[-1].items()


def test_clearing_and_permissions_always_ask_even_in_full_apps(phone):
    d, p = make(phone)
    assert ask(d, "device.clear", app=WOLT)["approval"]
    assert ask(d, "device.permission", app=WOLT, perm="location")["approval"]
    texts = [i["summary"] for i in items(d)]
    assert any("CLEAR ALL DATA of com.wolt.android" in t for t in texts)
    assert any("Give com.wolt.android the location permission" in t for t in texts)
    assert "never touched" in ask(d, "device.clear", app="app.ampi.device")["error"]
    assert not ask(d, "device.permission", app=WOLT, perm="sms")["ok"]
    assert "off" in ask(d, "device.clear", app="com.bank.app")["error"]


def test_watchers_may_change_settings_but_never_clear_or_grant():
    assert ws.is_write("device.settings") and "device.settings" not in ws.NOT_FOR_WATCHERS
    assert {"device.clear", "device.permission"} <= ws.NOT_FOR_WATCHERS
    assert not ws.is_write("device.find") and not ws.is_write("device.wait")


def test_the_device_command():
    p = cli.device_parser()
    assert cli.device_ops(p.parse_args(["info"])) == [{"op": "device.info", "args": {}}]
    assert cli.device_ops(p.parse_args(["find", "Pay"])) == [{"op": "device.find", "args": {"look_for": "Pay"}}]
    assert cli.device_ops(p.parse_args(["wait", "Done", "--app", WOLT, "--seconds", "20"])) == [
        {"op": "device.wait", "args": {"look_for": "Done", "app": WOLT, "within": 20}}]
    assert cli.device_ops(p.parse_args(["settings", "wifi", "off"])) == [
        {"op": "device.settings", "args": {"setting": "wifi", "level": "off"}}]
    assert cli.device_ops(p.parse_args(["permission", WOLT, "camera", "deny"])) == [
        {"op": "device.permission", "args": {"app": WOLT, "perm": "camera", "grant": "deny"}}]
    assert cli.device_ops(p.parse_args(["clear", WOLT])) == [{"op": "device.clear", "args": {"app": WOLT}}]


def test_setting_values():
    assert dev.setting_value("brightness", "auto") == "auto"
    assert dev.setting_value("volume_ring", "007") == "7"
