"""Adopting a freshly reset phone as Ampi's phone: a fixed list of adb commands (docs/DEVICE.md, "Adopting a phone").

Nothing here runs a command that came from outside. ampi-tools may only ask which phones are plugged in, and ask to
adopt one of them, named by serial and model as the owner approved it. Every step checks first and can run again, so
a half-done adoption carries on where it stopped.

Android itself refuses to make an app device owner on a phone with accounts on it. Adoption checks that before it
installs anything: a personal phone that happens to be plugged in is only looked at, never changed.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

log = logging.getLogger("ampi-adb")
PACKAGE = "app.ampi.device"
ADMIN = "app.ampi.device/.Admin"
HANDS = "app.ampi.device/app.ampi.device.Hands"
ON_PHONE = "localabstract:ampi-device"
MIN_SDK = 30  # the app's own minimum (Android 11)
SERIAL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}")
INSTALLED_RE = re.compile(r"package:(/data/app/[A-Za-z0-9_~=.+/-]{1,200}/base\.apk)")
MAX_OUT = 4 * 1024 * 1024  # what one adb command may say (dumpsys is tens of KB)
PROPS = ("ro.product.manufacturer", "ro.product.model", "ro.build.version.release", "ro.build.version.sdk",
         "ro.build.version.security_patch")
STATES = ("device", "unauthorized", "offline", "no permissions", "authorizing", "connecting", "recovery", "sideload",
          "bootloader", "rescue", "host")
DEVICE_LINE = re.compile(r"(\S+)\s+(" + "|".join(re.escape(s) for s in STATES) + r")\b(.*)")
SELF_TEST_S = 90  # after an install Android keeps the new app's setup off for a while; the app retries (Hands.setUp)
STEPS = ("check", "install", "owner", "hands", "forward", "test")
STEP_WORDS = {"check": "checked the phone", "install": "installed Ampi Device", "owner": "made it the phone's administrator",
              "hands": "turned on its screen access", "forward": "connected it to Ampi", "test": "tested it"}


class AdoptError(Exception):
    """A step that can't go on; its text is for the owner (fixed words, plus at most a short line from the phone)."""


def _printable(v: str, n: int = 60) -> str:
    return "".join(c for c in v if c.isprintable()).strip()[:n]


def _short(text: str, n: int = 160) -> str:
    """The line that says why (Java's exception message when there is one)."""
    m = re.search(r"\b\w+(?:Exception|Error): *(\S.*)", text)
    line = m[1] if m else next((x.strip() for x in text.splitlines() if x.strip()), "")
    return "".join(c for c in line if c.isprintable()).strip()[:n]


@dataclass
class Adb:
    """adb with a fixed binary and its own server socket (on the box: a Unix socket only the hub's user can open)."""

    cmd: list[str]
    server: str = ""

    async def run(self, *args: str, serial: str | None = None, timeout: float = 30.0) -> tuple[int, str]:
        argv = [*self.cmd, *(["-s", serial] if serial else []), *args]
        env = dict(os.environ)
        if self.server:
            env["ADB_SERVER_SOCKET"] = self.server
        try:
            proc = await asyncio.create_subprocess_exec(*argv, stdin=asyncio.subprocess.DEVNULL,
                                                        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
                                                        env=env)
        except OSError as e:
            return -1, f"adb couldn't start: {e.strerror or e}"
        try:
            out = await asyncio.wait_for(_read_capped(proc.stdout), timeout)
            if out is None:
                _kill(proc)
                await proc.wait()
                return -1, "adb said too much"
            await asyncio.wait_for(proc.wait(), 5)
        except asyncio.TimeoutError:
            _kill(proc)
            await proc.wait()
            return -1, "adb didn't finish in time"
        except BaseException:  # cancelled: the adb client mustn't outlive the request
            _kill(proc)
            raise
        return proc.returncode or 0, out.decode("utf-8", "replace").replace("\r", "")


def _kill(proc) -> None:
    try:
        proc.kill()
    except ProcessLookupError:
        pass


async def _read_capped(stream) -> bytes | None:
    out = bytearray()
    while chunk := await stream.read(65536):
        out += chunk
        if len(out) > MAX_OUT:
            return None
    return bytes(out)


def parse_devices(out: str) -> list[dict]:
    rows = []
    for line in out.splitlines():
        m = DEVICE_LINE.fullmatch(line.strip())
        if not m or not SERIAL_RE.fullmatch(m[1]):
            continue
        extra = dict(kv.split(":", 1) for kv in m[3].split() if ":" in kv)
        rows.append({"serial": m[1], "state": m[2], "model": _printable(extra.get("model", "").replace("_", " "))})
    return rows


def parse_accounts(out: str) -> int | None:
    counts = [int(n) for n in re.findall(r"^\s*Accounts:\s*(\d+)\s*$", out, re.MULTILINE)]
    return sum(counts) if counts else None


def parse_owner(out: str) -> str:
    """The device owner's package, "" when there is none."""
    lines = out.splitlines()
    for i, line in enumerate(lines):
        if line.strip() == "Device Owner:":
            for nxt in lines[i + 1:i + 4]:
                m = re.search(r"admin=ComponentInfo\{([^}/]+)/", nxt)
                if m:
                    return m[1]
            return "?"
    return ""


async def phone_info(adb: Adb, serial: str) -> dict:
    """What adoption needs to know, read only."""
    code, out = await adb.run("shell", "; ".join(f"getprop {p}" for p in PROPS), serial=serial)
    if code != 0:
        raise AdoptError(f"couldn't read the phone: {_short(out)}")
    vals = (out.split("\n") + [""] * len(PROPS))[:len(PROPS)]
    maker, model, release, sdk, patch = (_printable(v) for v in vals)  # a phone's own words: short, nothing hidden
    _, acc = await adb.run("shell", "dumpsys account", serial=serial)
    _, pol = await adb.run("shell", "dumpsys device_policy", serial=serial)
    _, path = await adb.run("shell", f"pm path {PACKAGE}", serial=serial)
    return {"maker": maker, "model": model, "android": release, "sdk": int(sdk) if sdk.isdigit() else 0,
            "patch": patch if re.fullmatch(r"\d{4}-\d{2}-\d{2}", patch) else "", "accounts": parse_accounts(acc),
            "owner": parse_owner(pol), "installed": path.strip().startswith("package:")}


def patch_age_days(patch: str, now: float | None = None) -> int | None:
    try:
        t = time.mktime(time.strptime(patch, "%Y-%m-%d"))
    except ValueError:
        return None
    return int(((now or time.time()) - t) // 86400)


@dataclass
class HubConfig:
    adb: list[str]
    apk: Path
    apk_sha256: str
    forward: str  # where the phone's app is offered on the box: "localfilesystem:/run/ampi-device/device.sock"
    server: str = ""  # ADB_SERVER_SOCKET
    state: Path = Path("/var/lib/ampi-hub/phone.json")

    @staticmethod
    def parse(raw: dict, state: Path | None = None) -> "HubConfig":
        if not isinstance(raw, dict) or set(raw) - {"adb", "apk", "apk_sha256", "forward", "adb_server"}:
            raise ValueError("hub.toml takes adb, apk, apk_sha256, forward and adb_server")
        adb = raw.get("adb", "adb")
        adb = [adb] if isinstance(adb, str) else adb
        if not isinstance(adb, list) or not adb or not all(isinstance(x, str) and x for x in adb):
            raise ValueError("adb: the path of adb")
        sha = raw.get("apk_sha256", "")
        if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha):
            raise ValueError("apk_sha256: the SHA-256 of the Ampi Device build to install (64 hex digits)")
        fwd = raw.get("forward", "localfilesystem:/run/ampi-device/device.sock")
        if not isinstance(fwd, str) or not re.fullmatch(r"localfilesystem:/[\w./-]+|tcp:\d{2,5}", fwd):
            raise ValueError('forward: "localfilesystem:/path" (or "tcp:PORT" for tests on one computer)')
        server = raw.get("adb_server", "")
        if not isinstance(server, str) or (server and not re.fullmatch(r"localfilesystem:/[\w./-]+|tcp:\d{2,5}", server)):
            raise ValueError('adb_server: "localfilesystem:/run/ampi-adb/adb.sock"')
        return HubConfig(adb, Path(str(raw.get("apk", "/usr/local/lib/ampi-hub/ampi-device.apk"))), sha, fwd, server,
                         state or HubConfig.state)


async def call_phone(forward: str, req: dict, timeout: float = 20.0) -> dict | None:
    """One request to the Ampi Device app through the forward (what ampi-tools does, for the self-test)."""
    kind, _, where = forward.partition(":")
    try:
        if kind == "localfilesystem":
            rd, wr = await asyncio.wait_for(asyncio.open_unix_connection(where, limit=16 * 1024 * 1024), 5)
        else:
            rd, wr = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", int(where), limit=16 * 1024 * 1024), 5)
    except (OSError, asyncio.TimeoutError, ValueError):
        return None
    try:
        wr.write(json.dumps({**req, "until": int((time.time() + 15) * 1000)}).encode() + b"\n")
        await wr.drain()
        line = await asyncio.wait_for(rd.readline(), timeout)
        resp = json.loads(line) if line else None
    except (OSError, asyncio.TimeoutError, ValueError):
        resp = None
    finally:
        wr.close()
    return resp if isinstance(resp, dict) else None


@dataclass
class Adoption:
    serial: str
    model: str
    steps: list[dict] = field(default_factory=list)
    done: bool = False
    error: str = ""
    started: float = field(default_factory=time.time)

    def view(self) -> dict:
        return {"serial": self.serial, "model": self.model, "steps": list(self.steps), "done": self.done,
                "error": self.error, "started": self.started}


class Hub:
    def __init__(self, conf: HubConfig, adb: Adb | None = None):
        self.conf = conf
        self.adb = adb or Adb(conf.adb, conf.server)
        self.current: Adoption | None = None
        self._task: asyncio.Task | None = None
        self.lock = asyncio.Lock()  # one adb conversation with a phone at a time
        self.last_phones: list[dict] = []  # shown while an adoption step holds adb

    # --- the adopted phone ----------------------------------------------------------------------------------

    def adopted(self) -> dict | None:
        try:
            got = json.loads(self.conf.state.read_text())
        except (OSError, ValueError):
            return None
        return got if isinstance(got, dict) and SERIAL_RE.fullmatch(str(got.get("serial", ""))) else None

    def _remember(self, serial: str, model: str) -> None:
        self.conf.state.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.conf.state.with_suffix(".tmp")
        tmp.write_text(json.dumps({"serial": serial, "model": model, "adopted": time.time()}))
        tmp.replace(self.conf.state)

    async def keep_forward(self) -> None:
        """adb drops its forward when the phone is unplugged or restarts: put it back, but only to the adopted phone (the
        same model, with Ampi Device as its administrator: another device can claim the same serial)."""
        if (self.current is not None and not self.current.done) or self.lock.locked():
            return  # adoption sets it itself
        got = self.adopted()
        if got is None:
            return
        async with self.lock:
            _, listed = await self.adb.run("forward", "--list", timeout=10)
            if any(line.split()[:3] == [got["serial"], self.conf.forward, ON_PHONE] for line in listed.splitlines()):
                return
            code, out = await self.adb.run("devices", "-l", timeout=15)
            if not any(r["serial"] == got["serial"] and r["state"] == "device" for r in parse_devices(out)):
                return  # unplugged: nothing to forward to
            info = await phone_info(self.adb, got["serial"])
            if info["model"] != got.get("model") or info["owner"] != PACKAGE:
                log.warning("a device with the adopted phone's serial isn't Ampi's phone; not connected")
                return
            _unlink_socket(self.conf.forward)
            await self.adb.run("forward", self.conf.forward, ON_PHONE, serial=got["serial"], timeout=10)

    # --- reading ---------------------------------------------------------------------------------------------

    async def phones(self) -> dict:
        adopted = self.adopted()
        try:
            await asyncio.wait_for(self.lock.acquire(), 5)
        except asyncio.TimeoutError:  # an adoption step (an install takes up to 2 minutes): its progress, and the list from before
            return {"phones": self.last_phones, "busy": True, "adopted": adopted,
                    "adoption": self.current.view() if self.current else None}
        try:
            code, out = await self.adb.run("devices", "-l", timeout=15)
            if code != 0:
                raise AdoptError(f"adb doesn't answer: {_short(out)}")
            rows = parse_devices(out)
            for r in rows:
                r["adopted"] = bool(adopted and adopted["serial"] == r["serial"])
                if r["state"] == "device":
                    try:
                        r.update(await phone_info(self.adb, r["serial"]))
                        r["patch_age_days"] = patch_age_days(r["patch"])
                    except AdoptError as e:
                        r["error"] = str(e)
            self.last_phones = rows
        finally:
            self.lock.release()
        return {"phones": rows, "adoption": self.current.view() if self.current else None,
                "adopted": adopted}

    # --- adopting --------------------------------------------------------------------------------------------

    def start(self, serial: str, model: str) -> dict:
        if not SERIAL_RE.fullmatch(serial or "") or not isinstance(model, str) or not 0 < len(model) <= 60:
            raise AdoptError("a phone is named by its serial and model, as `device phones` shows them")
        if self.current is not None and not self.current.done:
            raise AdoptError(f"a phone is being adopted already ({self.current.model}); wait for it")
        self.current = Adoption(serial, model)
        self._task = asyncio.get_running_loop().create_task(self._adopt(self.current))
        return {"started": True}

    async def _adopt(self, a: Adoption) -> None:
        try:
            for step in STEPS:
                note = await getattr(self, f"_step_{step}")(a)
                a.steps.append({"step": step, "ok": True, "note": note or STEP_WORDS[step]})
            self._remember(a.serial, a.model)
        except AdoptError as e:
            a.error = str(e)
        except Exception as e:  # noqa: BLE001 - reported, and the service goes on
            a.error = f"unexpected: {type(e).__name__}"
        finally:
            a.done = True

    async def _step_check(self, a: Adoption) -> str:
        async with self.lock:
            code, out = await self.adb.run("devices", "-l", timeout=15)
            row = next((r for r in parse_devices(out) if r["serial"] == a.serial), None)
            if row is None:
                raise AdoptError("that phone isn't plugged in any more")
            if row["state"] == "unauthorized":
                raise AdoptError("the phone hasn't allowed this computer yet: on the phone, tick \"Always allow\" and tap Allow")
            if row["state"] != "device":
                raise AdoptError(f"the phone is {row['state']}; unplug it and plug it in again")
            info = await phone_info(self.adb, a.serial)
        if info["model"] != a.model:
            raise AdoptError(f"that serial is a {info['model'] or 'different phone'} now, not the {a.model} that was approved")
        if info["sdk"] < MIN_SDK:
            raise AdoptError(f"Android {info['android'] or '?'} is too old (Ampi Device needs Android 11 or newer)")
        if info["owner"] not in ("", PACKAGE):
            raise AdoptError(f"another app ({info['owner']}) already administers this phone; it needs a factory reset")
        if info["owner"] != PACKAGE and info["accounts"] != 0:
            raise AdoptError("the phone has accounts on it (or they couldn't be counted). Ampi only adopts a freshly reset "
                             "phone: reset it and skip every account during setup. Nothing was changed")
        age = patch_age_days(info["patch"])
        old = f"; its security patch is from {info['patch']} ({age // 30} months old)" if age and age > 120 else ""
        state = "already Ampi's phone" if info["owner"] == PACKAGE else "no accounts"
        return f"checked: {info['maker']} {info['model']}, Android {info['android']}, {state}{old}"

    async def _step_install(self, a: Adoption) -> str:
        apk = self.conf.apk
        try:
            digest = hashlib.sha256(apk.read_bytes()).hexdigest()
        except OSError:
            raise AdoptError("the Ampi Device build isn't on this computer (hub.toml apk)") from None
        if digest != self.conf.apk_sha256:
            raise AdoptError("the Ampi Device build on this computer isn't the one in hub.toml (apk_sha256); nothing installed")
        async with self.lock:
            _, path = await self.adb.run("shell", f"pm path {PACKAGE}", serial=a.serial)
            path = path.strip()
            replacing = False
            if path:
                m = INSTALLED_RE.fullmatch(path)
                if m is None:
                    raise AdoptError("Ampi Device on the phone is installed oddly; reset the phone")
                _, sums = await self.adb.run("shell", f"sha256sum {m[1]}", serial=a.serial)
                if sums.split()[:1] == [self.conf.apk_sha256]:
                    return "Ampi Device was installed already (the build in hub.toml)"
                replacing = True  # another build of it (older, or not ours): replaced, or refused by Android
            code, out = await self.adb.run("install", "-r", "-t", str(apk), serial=a.serial, timeout=120)
        if code != 0 or "Success" not in out:
            what = "replacing the Ampi Device build on the phone" if replacing else "installing Ampi Device"
            raise AdoptError(f"{what} failed: {_short(out)}")
        return "replaced the Ampi Device build on the phone with the one in hub.toml" if replacing else "installed Ampi Device"

    async def _step_owner(self, a: Adoption) -> str:
        async with self.lock:
            _, pol = await self.adb.run("shell", "dumpsys device_policy", serial=a.serial)
            if parse_owner(pol) == PACKAGE:
                return "Ampi Device was the phone's administrator already"
            code, out = await self.adb.run("shell", f"dpm set-device-owner {ADMIN}", serial=a.serial, timeout=60)
        if "Success" not in out:
            hint = (" Android says there are accounts or users on it: reset it and skip every account during setup."
                    if re.search(r"account|already provisioned|several users", out, re.IGNORECASE) else "")
            raise AdoptError(f"Android refused to make Ampi Device the administrator: {_short(out).rstrip('.')}.{hint}")
        return "made Ampi Device the phone's administrator (only a factory reset undoes it)"

    async def _step_hands(self, a: Adoption) -> str:
        async with self.lock:
            _, now = await self.adb.run("shell", "settings get secure enabled_accessibility_services", serial=a.serial)
            have = [x for x in now.strip().split(":") if re.fullmatch(r"[\w.]+/[\w.$]+", x)]
            if HANDS not in have:  # added to what is there (device owner then allows only Ampi Device's anyway)
                await self.adb.run("shell", "settings put secure enabled_accessibility_services " + ":".join(have + [HANDS]),
                                   serial=a.serial)
            await self.adb.run("shell", "settings put secure accessibility_enabled 1", serial=a.serial)
            _, got = await self.adb.run("shell", "settings get secure enabled_accessibility_services", serial=a.serial)
        if HANDS not in got.strip().split(":"):
            raise AdoptError("Android didn't turn on Ampi Device's screen access")
        return "turned on Ampi Device's screen access"

    async def _step_forward(self, a: Adoption) -> str:
        _unlink_socket(self.conf.forward)
        async with self.lock:
            code, out = await self.adb.run("forward", self.conf.forward, ON_PHONE, serial=a.serial, timeout=15)
        if code != 0:
            raise AdoptError(f"adb couldn't connect the phone's app: {_short(out)}")
        return "connected the phone's app to Ampi"

    async def _step_test(self, a: Adoption) -> str:
        deadline = time.monotonic() + SELF_TEST_S
        state = None
        while time.monotonic() < deadline:
            state = await call_phone(self.conf.forward, {"cmd": "state"})
            if state and state.get("ok") and (state.get("data") or {}).get("owner"):
                break
            await asyncio.sleep(3)
        else:
            raise AdoptError("Ampi Device doesn't answer as the administrator yet; run the adoption again in a minute")
        layout = await call_phone(self.conf.forward, {"cmd": "layout"})
        if not (layout and layout.get("ok") and (layout.get("data") or {}).get("windows")):
            raise AdoptError("Ampi Device couldn't read the screen (is the screen on?)")
        shot = await call_phone(self.conf.forward, {"cmd": "screenshot"})
        jpeg = (shot or {}).get("data", {}).get("jpeg") if (shot or {}).get("ok") else None
        try:
            ok_shot = bool(jpeg) and base64.b64decode(jpeg, validate=True)[:2] == b"\xff\xd8"
        except ValueError:
            ok_shot = False
        if not ok_shot and (shot or {}).get("error") != "secure":
            raise AdoptError("Ampi Device couldn't take a screenshot")
        return "tested: it answers as the administrator, reads the screen and takes screenshots"


def _unlink_socket(forward: str) -> None:
    """A socket file left from before (a restart): binding the forward there again needs it gone."""
    kind, _, where = forward.partition(":")
    if kind == "localfilesystem":
        Path(where).unlink(missing_ok=True)


def view_text(got: dict) -> str:
    """`device phones`, in words for Ampi (and through it, the owner)."""
    lines = []
    adopted = got.get("adopted")
    if adopted:
        lines.append(f"Ampi's phone: {adopted.get('model')} (serial {adopted.get('serial')}).")
    phones = got.get("phones") or []
    if got.get("busy"):
        lines.append("(adb is busy with an adoption step: this list is from before it)")
    if not phones and not got.get("busy"):
        lines.append(NOTHING_PLUGGED)
    for p in phones:
        head = f"- {p.get('model') or '?'} · serial {p['serial']} · "
        if p["state"] == "unauthorized":
            lines.append(head + "waiting: on the phone, tick \"Always allow from this computer\" and tap Allow")
        elif p["state"] != "device":
            lines.append(head + f"{p['state']}: unplug it and plug it in again")
        elif p.get("error"):
            lines.append(head + p["error"])
        else:
            bits = [f"{p.get('maker', '')} {p.get('model', '')}".strip(), f"Android {p.get('android') or '?'}",
                    f"security patch {p.get('patch') or '?'}"]
            if p.get("owner") == PACKAGE:
                bits.append("Ampi Device administers it" + (" (Ampi's phone)" if p.get("adopted") else ""))
            elif p.get("owner"):
                bits.append(f"administered by {p['owner']}: can't be adopted")
            elif p.get("accounts"):
                bits.append(f"{p['accounts']} account(s) on it: can't be adopted (only a freshly reset phone can)")
            elif p.get("accounts") is None:
                bits.append("its accounts couldn't be counted: can't be adopted")
            else:
                bits.append(f"ready to adopt: `device adopt {p['serial']}`")
            age = p.get("patch_age_days")
            if isinstance(age, int) and age > 120:
                bits.append(f"⚠ its security updates are {age // 30} months old")
            lines.append(head + "; ".join(bits))
    a = got.get("adoption")
    if a:
        state = "done" if a["done"] and not a["error"] else "stopped" if a["error"] else "in progress"
        lines.append(f"Adoption of {a['model']} ({a['serial']}): {state}.")
        lines += [f"  ✓ {s['note']}" for s in a["steps"]]
        if a["error"]:
            lines.append(f"  ✗ {a['error']}")
        elif a["done"]:
            lines.append("  Next, for the owner, by hand on the phone: sign in to its own Google account (Settings → "
                         "Passwords & accounts). Ampi never signs in to Google.")
    return "\n".join(lines)


NOTHING_PLUGGED = ("No phone is plugged in. To adopt one, the owner: (1) factory resets it, connects Wi-Fi during setup, "
                   "skips the Google account and sets no screen lock; (2) Settings → About phone → taps Build number 7 "
                   "times, then Developer options → USB debugging on; (3) plugs it into Ampi's box and, on the phone, "
                   "ticks \"Always allow from this computer\" and taps Allow.")
