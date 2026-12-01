"""Adopting a freshly reset phone as Ampi's phone (src/ampi_hub): a fixed list of adb steps, each checked first, and
`device phones` / `device adopt` in ampi-tools (always the owner's chat, always asks)."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json

import pytest
from test_device import BRIDGE, FakePhone, ask, items, phone  # noqa: F401  (phone: the fixture)

from ampi_hub import adopt as ad
from ampi_hub.service import handle
from ampi_tools import client as cli
from ampi_tools import ops_device as dev
from ampi_tools import watch_spec as ws
from ampi_tools.todoist import ToolError

SERIAL, MODEL = "28A1XY0042", "Pixel 6"
APK = b"the ampi device build"


class FakeAdb(ad.Adb):
    """adb and a phone behind it: freshly reset unless told otherwise."""

    def __init__(self, accounts=0, owner="", model=MODEL, state="device", sdk=36, patch="2026-10-05", refuse_owner=""):
        super().__init__(["adb"])
        self.accounts, self.owner, self.model, self.state, self.sdk, self.patch = accounts, owner, model, state, sdk, patch
        self.refuse_owner = refuse_owner
        self.installed = owner == ad.PACKAGE
        self.installed_sha = hashlib.sha256(APK).hexdigest() if self.installed else ""
        self.hands = ""
        self.listed = ""  # adb forward --list
        self.forwards: list[tuple[str, str]] = []
        self.calls: list[tuple] = []

    async def run(self, *args, serial=None, timeout=30.0):
        self.calls.append(args)
        if args[:2] == ("devices", "-l"):
            return 0, f"List of devices attached\n{SERIAL}  {self.state} usb:1-1 product:oriole model:{self.model.replace(' ', '_')} device:oriole transport_id:3\n"
        if args == ("forward", "--list"):
            return 0, self.listed
        assert serial == SERIAL
        if args[0] == "install":
            self.installed = True
            self.installed_sha = hashlib.sha256(APK).hexdigest()
            return 0, "Performing Streamed Install\nSuccess\n"
        if args[0] == "forward":
            self.forwards.append((args[1], args[2]))
            self.listed = f"{SERIAL} {args[1]} {args[2]}\n"
            return 0, ""
        assert args[0] == "shell" and len(args) == 2
        cmd = args[1]
        if cmd.startswith("getprop"):
            return 0, f"Google\n{self.model}\n16\n{self.sdk}\n{self.patch}\n"
        if cmd == "dumpsys account":
            return 0, f"User UserInfo{{0:Owner:4c13}}:\n  Accounts: {self.accounts}\n"
        if cmd == "dumpsys device_policy":
            return 0, (f"  Device Owner: \n    admin=ComponentInfo{{{self.owner}/{self.owner}.Admin}}\n" if self.owner else
                       "Current Device Policy Manager state:\n")
        if cmd == f"pm path {ad.PACKAGE}":
            return 0, "package:/data/app/~~Bm==/app.ampi.device-OD==/base.apk\n" if self.installed else ""
        if cmd == "sha256sum /data/app/~~Bm==/app.ampi.device-OD==/base.apk":
            return 0, f"{self.installed_sha}  /data/app/~~Bm==/app.ampi.device-OD==/base.apk\n"
        if cmd == f"dpm set-device-owner {ad.ADMIN}":
            if self.refuse_owner:
                return 255, self.refuse_owner
            self.owner = ad.PACKAGE
            return 0, "Success: Device owner set to package app.ampi.device\n"
        if cmd.startswith("settings put secure enabled_accessibility_services "):
            self.hands = cmd.rsplit(" ", 1)[1]
            return 0, ""
        if cmd == "settings put secure accessibility_enabled 1":
            return 0, ""
        if cmd == "settings get secure enabled_accessibility_services":
            return 0, self.hands + "\n"
        raise AssertionError(cmd)

    def changed(self):
        return [c for c in self.calls if c[0] in ("install", "forward") or (c[0] == "shell" and
                                                                           c[1].startswith(("dpm", "settings put")))]


async def serve_phone(answers):
    """The Ampi Device app through the forward."""
    async def conn(rd, wr):
        req = json.loads(await rd.readline())
        wr.write(json.dumps(answers(req)).encode() + b"\n")
        await wr.drain()
        wr.close()

    server = await asyncio.start_server(conn, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


def good_app(req):
    if req["cmd"] == "state":
        return {"ok": True, "data": {"owner": True}}
    if req["cmd"] == "layout":
        return {"ok": True, "data": {"windows": [{"i": 0}], "nodes": []}}
    return {"ok": True, "data": {"jpeg": base64.b64encode(b"\xff\xd8\xff\xe0jpeg").decode()}}


def make_hub(tmp_path, adb, port=7310, apk=APK, sha=None):
    (tmp_path / "ampi-device.apk").write_bytes(apk)
    conf = ad.HubConfig.parse({"adb": "adb", "apk": str(tmp_path / "ampi-device.apk"),
                               "apk_sha256": sha or hashlib.sha256(APK).hexdigest(), "forward": f"tcp:{port}"},
                              tmp_path / "phone.json")
    return ad.Hub(conf, adb)


def adopt(tmp_path, adb, app=good_app, **kw):
    async def go():
        server, port = await serve_phone(app)
        async with server:
            hub = make_hub(tmp_path, adb, port, **kw)
            hub.start(SERIAL, MODEL)
            await hub._task
            return hub, await hub.phones()

    return asyncio.run(go())


# --- parsing what adb says ---------------------------------------------------------------------------------

def test_adb_output_is_read():
    rows = ad.parse_devices("* daemon started successfully\nList of devices attached\n"
                            "emulator-5554          device product:sdk model:sdk_gphone64 device:emu64xa transport_id:5\n"
                            "28A1XY0042 unauthorized usb:1-1 transport_id:2\n0123 no permissions (user in plugdev); see\n"
                            "bad;serial device\n")
    assert [(r["serial"], r["state"]) for r in rows] == [("emulator-5554", "device"), ("28A1XY0042", "unauthorized"),
                                                         ("0123", "no permissions")]
    assert ad.parse_accounts("User UserInfo{0:Owner:4c13}:\n  Accounts: 0\nUser UserInfo{10:Work}:\n  Accounts: 2\n") == 2
    assert ad.parse_accounts("can't find service") is None
    assert ad.parse_owner("x\n  Device Owner: \n    admin=ComponentInfo{app.ampi.device/app.ampi.device.Admin}\n") == ad.PACKAGE
    assert ad.parse_owner("Current Device Policy Manager state:\n  Profile Owner (User 10):\n") == ""


# --- adopting --------------------------------------------------------------------------------------------

def test_a_fresh_phone_is_adopted_step_by_step(tmp_path):
    adb = FakeAdb()
    hub, got = adopt(tmp_path, adb)
    a = got["adoption"]
    assert a["done"] and not a["error"] and [s["step"] for s in a["steps"]] == list(ad.STEPS)
    assert adb.installed and adb.owner == ad.PACKAGE and adb.hands == ad.HANDS
    assert adb.forwards[-1] == (hub.conf.forward, ad.ON_PHONE)
    assert got["adopted"]["serial"] == SERIAL and got["phones"][0]["adopted"]
    text = ad.view_text(got)
    assert "Ampi's phone: Pixel 6" in text and "Google account" in text and "✗" not in text


def test_a_phone_with_accounts_is_never_changed(tmp_path):
    adb = FakeAdb(accounts=1)
    _, got = adopt(tmp_path, adb)
    assert "accounts on it" in got["adoption"]["error"] and "Nothing was changed" in got["adoption"]["error"]
    assert adb.changed() == [] and not adb.installed and got["adopted"] is None
    assert "can't be adopted" in ad.view_text(got)


def test_uncountable_accounts_count_as_accounts(tmp_path):
    adb = FakeAdb()

    async def no_accounts(*args, serial=None, timeout=30.0):
        if args == ("shell", "dumpsys account"):
            return 0, "Can't find service: account\n"
        return await FakeAdb.run(adb, *args, serial=serial, timeout=timeout)

    adb.run = no_accounts
    _, got = adopt(tmp_path, adb)
    assert got["adoption"]["error"] and adb.changed() == []


def test_another_phone_under_that_serial_or_another_administrator_is_refused(tmp_path):
    adb = FakeAdb(model="Pixel 8")
    _, got = adopt(tmp_path, adb)
    assert "not the Pixel 6 that was approved" in got["adoption"]["error"] and adb.changed() == []
    adb = FakeAdb(owner="com.corp.mdm")
    _, got = adopt(tmp_path, adb)
    assert "another app (com.corp.mdm)" in got["adoption"]["error"] and adb.changed() == []


def test_an_unknown_build_isnt_installed(tmp_path):
    adb = FakeAdb()
    _, got = adopt(tmp_path, adb, sha="0" * 64)
    assert "isn't the one in hub.toml" in got["adoption"]["error"] and adb.changed() == []


def test_androids_refusal_is_explained_and_a_second_run_carries_on(tmp_path):
    adb = FakeAdb(refuse_owner="java.lang.IllegalStateException: Not allowed to set the device owner because there are "
                               "already several users on the device.")
    _, got = adopt(tmp_path, adb)
    assert "refused" in got["adoption"]["error"] and "reset it" in got["adoption"]["error"]
    adb.refuse_owner = ""
    _, got = adopt(tmp_path, adb)
    a = got["adoption"]
    assert a["done"] and not a["error"] and a["steps"][1]["note"].startswith("Ampi Device was installed already")
    assert sum(c[0] == "install" for c in adb.calls) == 1


def test_an_adopted_phone_is_only_checked_again(tmp_path):
    adb = FakeAdb(owner=ad.PACKAGE)
    adb.hands = ad.HANDS
    _, got = adopt(tmp_path, adb)
    assert not got["adoption"]["error"]
    assert not any(c[0] == "install" or (c[0] == "shell" and c[1].startswith("dpm")) for c in adb.calls)


def test_an_app_that_doesnt_answer_fails_the_self_test(tmp_path, monkeypatch):
    monkeypatch.setattr(ad, "SELF_TEST_S", 0.2)
    _, got = adopt(tmp_path, FakeAdb(), app=lambda req: {"ok": True, "data": {"owner": False}})
    assert "doesn't answer as the administrator" in got["adoption"]["error"] and got["adopted"] is None


def test_an_unauthorized_phone_gets_the_owners_checklist(tmp_path):
    adb = FakeAdb(state="unauthorized")
    got = asyncio.run(make_hub(tmp_path, adb).phones())
    assert "tap Allow" in ad.view_text(got)
    adb = FakeAdb()
    adb.run_orig = adb.run

    async def nothing(*args, serial=None, timeout=30.0):
        return 0, "List of devices attached\n\n"

    adb.run = nothing
    got = asyncio.run(make_hub(tmp_path, adb).phones())
    assert "factory resets it" in ad.view_text(got)


def test_old_security_updates_are_pointed_out(tmp_path):
    got = asyncio.run(make_hub(tmp_path, FakeAdb(patch="2025-01-05")).phones())
    assert "security updates are" in ad.view_text(got)


def test_one_adoption_at_a_time_and_only_known_requests(tmp_path):
    async def go():
        hub = make_hub(tmp_path, FakeAdb())
        hub.current = ad.Adoption(SERIAL, MODEL)
        with pytest.raises(ad.AdoptError):
            hub.start(SERIAL, MODEL)
        assert (await handle(hub, {"cmd": "shell", "args": "rm -rf /"}))["ok"] is False
        assert (await handle(hub, {"cmd": "adopt", "serial": "x; reboot", "model": MODEL}))["ok"] is False

    asyncio.run(go())


def test_the_config_is_checked(tmp_path):
    with pytest.raises(ValueError):
        ad.HubConfig.parse({"apk_sha256": "abc"})
    with pytest.raises(ValueError):
        ad.HubConfig.parse({"apk_sha256": "0" * 64, "forward": "tcp:0.0.0.0:7310"})
    with pytest.raises(ValueError):
        ad.HubConfig.parse({"apk_sha256": "0" * 64, "shell": "x"})


# --- in ampi-tools ----------------------------------------------------------------------------------------

class FakeHub:
    def __init__(self, phones):
        self.phones = phones
        self.asked: list[dict] = []

    async def call(self, req):
        self.asked.append(req)
        if req["cmd"] == "phones":
            return {"phones": self.phones, "adoption": None, "adopted": None}
        return {"started": True}


READY = {"serial": SERIAL, "state": "device", "model": MODEL, "maker": "Google", "android": "16", "patch": "2026-10-05",
         "accounts": 0, "owner": "", "installed": False}


def test_adopting_always_asks_and_names_the_phone(phone):  # noqa: F811
    d, _ = phone(rules={"apps": {}, "guard": ["Ampi"]})
    d.services.device_side.hub = hub = FakeHub([READY])
    assert "ready to adopt" in ask(d, "device.phones")["text"]
    out = ask(d, "device.adopt", serial=SERIAL)
    assert out["ok"] and out["approval"] and not [r for r in hub.asked if r["cmd"] == "adopt"]
    (item,) = items(d)
    assert "Pixel 6 (serial 28A1XY0042" in item["summary"] and "factory reset" in item["summary"]


def test_adopting_is_only_for_the_owners_chat(phone):  # noqa: F811
    d, _ = phone()
    d.services.device_side.hub = hub = FakeHub([READY])
    for op, args in (("device.adopt", {"serial": SERIAL}), ("device.phones", {})):
        out = ask(d, op, pid=601, **args)
        assert not out["ok"] and "owner's own chat" in out["error"]
    assert hub.asked == []
    assert {"device.adopt", "device.phones"} <= ws.NOT_FOR_WATCHERS


def test_a_phone_that_cant_be_adopted_isnt_even_asked_about(phone):  # noqa: F811
    d, _ = phone()
    d.services.device_side.hub = FakeHub([{**READY, "accounts": 2}])
    out = ask(d, "device.adopt", serial=SERIAL)
    assert not out["ok"] and "freshly reset" in out["error"] and items(d) == []
    out = ask(d, "device.adopt", serial="NOPE")
    assert not out["ok"] and "no phone with that serial" in out["error"]


def test_the_command_and_the_config():
    assert cli.device_ops(cli.device_parser().parse_args(["adopt", SERIAL])) == \
        [{"op": "device.adopt", "args": {"serial": SERIAL}}]
    assert cli.device_ops(cli.device_parser().parse_args(["phones"]))[0]["op"] == "device.phones"
    assert dev.DeviceRules.parse({"hub": "unix:/run/x/hub.sock"}).hub == "unix:/run/x/hub.sock"
    with pytest.raises(ValueError):
        dev.DeviceRules.parse({"hub": "tcp:0.0.0.0:1"})
    with pytest.raises(ToolError):
        dev._serial("a b")


def test_another_build_already_on_the_phone_is_replaced_not_trusted(tmp_path):
    adb = FakeAdb()
    adb.installed, adb.installed_sha = True, "f" * 64  # an old debug build, or one somebody put there
    _, got = adopt(tmp_path, adb)
    assert not got["adoption"]["error"] and "replaced" in got["adoption"]["steps"][1]["note"]
    assert sum(c[0] == "install" for c in adb.calls) == 1 and adb.installed_sha == hashlib.sha256(APK).hexdigest()


def test_phones_answers_while_an_adoption_holds_adb(tmp_path):
    async def go():
        hub = make_hub(tmp_path, FakeAdb())
        first = await hub.phones()
        await hub.lock.acquire()  # an install in progress
        hub.current = ad.Adoption(SERIAL, MODEL)
        got = await hub.phones()
        hub.lock.release()
        return first, got

    first, got = asyncio.run(go())
    assert got["busy"] and got["phones"] == first["phones"] and "busy with an adoption" in ad.view_text(got)


def test_the_forward_goes_back_only_to_the_adopted_phone(tmp_path):
    async def go(adb):
        hub = make_hub(tmp_path, adb)
        hub._remember(SERIAL, MODEL)
        await hub.keep_forward()
        return adb

    adb = asyncio.run(go(FakeAdb(owner=ad.PACKAGE)))
    assert adb.forwards == [(f"tcp:7310", ad.ON_PHONE)]
    adb = asyncio.run(go(FakeAdb(owner=ad.PACKAGE, model="Pixel 8")))  # the same serial, another device
    assert adb.forwards == []
    adb = FakeAdb(owner=ad.PACKAGE)
    adb.listed = f"{SERIAL} tcp:7310 {ad.ON_PHONE}\n"  # still there: nothing to do
    assert asyncio.run(go(adb)).forwards == []


def test_screen_access_is_added_to_what_is_there(tmp_path):
    adb = FakeAdb()
    adb.hands = "com.example.reader/.Service"
    _, got = adopt(tmp_path, adb)
    assert not got["adoption"]["error"] and adb.hands == f"com.example.reader/.Service:{ad.HANDS}"


def test_a_phones_own_words_are_cut_and_cleaned(tmp_path):
    got = asyncio.run(make_hub(tmp_path, FakeAdb(model="Pixel\u202e 6" + "x" * 100)).phones())
    assert "\u202e" not in ad.view_text(got) and len(got["phones"][0]["model"]) <= 60
    assert ad.parse_devices("-s device usb:1\n") == []
