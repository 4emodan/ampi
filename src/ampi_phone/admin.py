"""`ampi-phone` (root, over the owner's SSH): pairing and removing phones, for the gateway and for the sign-in service.
See docs/COMPANION.md.

    ampi-phone offer                    what the phone needs to know (public data), for scripts/companion.ps1
    ampi-phone pair NAME                pairing by QR code, through the Ampi relay (shows the code here)
    ampi-phone code   < certificate     the code to compare with the phone's screen
    ampi-phone add NAME --code CODE < certificate
    ampi-phone devices | remove NAME | status
    ampi-phone update APK --code N --name X   offer a new companion app to the phone (companion/publish.ps1)
    ampi-phone hands-pair               pin the sign-in service and Ampi Device on Ampi's own phone to each other
                                        (the owner compares a code with that phone's screen and taps there)
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import hashlib
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from . import hands, pairing, qr, trust

SOCKET = "/run/ampi-phone.sock"
SIGNIN = Path("/etc/ampi-signin")


def run(*cmd: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, check=check, capture_output=True, text=True)


def read_cert() -> bytes:
    return trust.parse_cert(sys.stdin.read(3 * trust.MAX_CERT).lstrip("\ufeff"))  # (PowerShell may add a BOM)


def signin_der(signin: Path) -> bytes:
    """The sign-in service's certificate; empty when it isn't installed."""
    return trust.server_der(signin) if (signin / "server.crt").exists() else b""


def write_device(conf: Path, name: str, der: bytes, code: str, signin: bytes) -> None:
    folder = conf / "devices"
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=".new-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"name": name, "cert": base64.b64encode(der).decode(), "added": time.strftime("%Y-%m-%d %H:%M"),
                       "code": code, "signin": hashlib.sha256(signin).hexdigest() if signin else ""}, f)
        if hasattr(os, "chown"):
            os.chown(tmp, 0, folder.stat().st_gid)
        os.chmod(tmp, 0o640)
        os.replace(tmp, folder / f"{name}.json")
    except BaseException:
        os.unlink(tmp)
        raise


def add(conf: Path, name: str, der: bytes, code: str, signin: Path = SIGNIN) -> None:
    if not trust.NAME_RE.fullmatch(name):
        raise ValueError("the name may have a-z, 0-9 and -")
    key = signin_der(signin)
    right = trust.pair_code(trust.server_der(conf), der, key)
    if not trust.same_code(code, right):
        raise ValueError("the code doesn't match this certificate: nothing was added")
    devices = trust.load_devices(conf)
    if any(d.name == name for d in devices):
        raise ValueError(f"{name} is already paired (ampi-phone remove {name})")
    if any(d.der == der for d in devices):
        raise ValueError("that phone is already paired")
    places = [conf, signin] if key else [conf]
    try:
        for c in places:
            write_device(c, name, der, right, key)
            trust.make_context(trust.load_devices(c), c)  # it must be usable, or say so now
        apply(conf)
    except BaseException:
        # Either paired and running, or not paired at all.
        for c in places:
            (c / "devices" / f"{name}.json").unlink(missing_ok=True)
        with contextlib.suppress(Exception):
            apply(conf)
        raise


def remove(conf: Path, name: str, signin: Path = SIGNIN) -> None:
    files = [c / "devices" / f"{name}.json" for c in (conf, signin)]
    if not trust.NAME_RE.fullmatch(name) or not any(f.exists() for f in files):
        raise ValueError(f"no phone {name}")
    # First the connection: whatever goes wrong after this, a lost phone isn't connected any more.
    try:
        run("systemctl", "stop", "ampi-phone.service")
    finally:
        for f in files:
            f.unlink(missing_ok=True)
        try:
            apply(conf)
        finally:  # after the file is gone: it reads the list for every request
            run("systemctl", "stop", "ampi-signin.service", check=False)


def apply(conf: Path) -> None:
    """Restarting the service drops every connection and reads the list again (the socket stays, so nobody else can take
    the port meanwhile); without a phone the port closes."""
    if trust.load_devices(conf):
        run("systemctl", "enable", "--now", "ampi-phone.socket")
        run("systemctl", "restart", "ampi-phone.service")
        time.sleep(1)
        run("systemctl", "is-active", "ampi-phone.service")
        firewall(conf, True)
    else:
        firewall(conf, False)
        run("systemctl", "disable", "--now", "ampi-phone.socket")
        run("systemctl", "stop", "ampi-phone.service")


def firewall(conf: Path, opened: bool) -> None:
    port = f"{trust.load_config(conf)['port']}/tcp"
    try:
        if opened:
            run("ufw", "allow", port, "comment", "ampi-phone")
        else:
            run("ufw", "--force", "delete", "allow", port, check=False)
    except FileNotFoundError:
        pass  # no ufw: the port is open as soon as systemd listens


def put_update(conf: Path, apk: Path, code: int, name: str) -> dict:
    """The new app where the gateway offers it from (readable by its group only), then the phones are told."""
    data = apk.read_bytes()
    if not data.startswith(b"PK\x03\x04") or not 0 < len(data) <= 64 * 1024 * 1024:
        raise ValueError("that isn't an APK")
    if not 0 < code < 2**31 or not 0 < len(name) <= 20 or not name.isprintable():
        raise ValueError("--code: the app's versionCode, --name: its versionName")
    folder = conf / "update"
    folder.mkdir(mode=0o750, exist_ok=True)
    if hasattr(os, "chown"):
        os.chown(folder, 0, conf.stat().st_gid)
    meta = {"code": code, "name": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
    for fname, body in (("app.apk", data), ("app.json", json.dumps(meta).encode())):
        fd, tmp = tempfile.mkstemp(dir=folder, prefix=".new-")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(body)
            if hasattr(os, "chown"):
                os.chown(tmp, 0, conf.stat().st_gid)
            os.chmod(tmp, 0o640)
            os.replace(tmp, folder / fname)
        except BaseException:
            os.unlink(tmp)
            raise
    return meta


def tell_gateway() -> dict:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(10)
        s.connect(SOCKET)
        s.sendall(b'{"cmd": "update"}\n')
        return json.loads(s.makefile().readline())


def status() -> dict:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(10)
        s.connect(SOCKET)
        s.sendall(b'{"cmd": "status"}\n')
        return json.loads(s.makefile().readline())


def describe(f: Path, conf: Path, signin: Path) -> str:
    d = json.loads(f.read_text(encoding="utf-8"))
    code = d.get("code") or trust.pair_code(trust.server_der(conf), trust.parse_cert(d["cert"]), version=1)
    key = signin_der(signin)
    with_signin = key and d.get("signin") == hashlib.sha256(key).hexdigest() and (signin / "devices" / f.name).exists()
    return f"{d['name']}  added {d['added']}  {code}  saved logins: {'yes' if with_signin else 'no (pair again to use them)'}"


async def ask_owner() -> str:
    """The code the owner types from their phone (a thread of its own: the pairing may end while it waits)."""
    loop = asyncio.get_running_loop()
    answer = loop.create_future()

    def read() -> None:
        try:
            line = sys.stdin.readline()
        except (OSError, ValueError):
            line = ""
        loop.call_soon_threadsafe(lambda: answer.done() or answer.set_result(line))

    print("\nA phone scanned the code. Type the code YOUR phone shows now (or no): ", end="", flush=True)
    threading.Thread(target=read, daemon=True).start()
    return await answer


def pair(conf: Path, name: str, signin: Path = SIGNIN) -> str:
    if not trust.NAME_RE.fullmatch(name):
        raise ValueError("the name may have a-z, 0-9 and -")
    c = trust.load_config(conf)
    if not c.get("relay"):
        raise ValueError("pairing by QR code goes through the Ampi relay: set \"relay\" and \"box\" in config.json "
                         "(docs/RELAY.md), or pair over the USB cable (scripts/companion.ps1 -Pair)")
    if any(d.name == name for d in trust.load_devices(conf)):
        raise ValueError(f"{name} is already paired (ampi-phone remove {name})")
    ticket = pairing.new_ticket()
    text = pairing.qr_text(c["relay"], c["box"], trust.server_der(conf), ticket)
    print()
    for line in qr.terminal(qr.matrix(text.encode())):
        print(line)
    print(f"\n{text}")
    print("\nIn the Ampi app on your phone: Pair with a QR code, and point it at this code. It works once, for 10 minutes.\n"
          "Only you should see it: close this window if you walk away.", flush=True)
    lock = pairing.prepare_dir()
    p = pairing.Pairing(conf, signin_der(signin), ticket, ask_owner, lambda der, code: add(conf, name, der, code, signin),
                        say=lambda s: print(s, flush=True))
    try:
        return asyncio.run(p.serve(str(pairing.PAIR_SOCKET)))
    finally:
        pairing.PAIR_SOCKET.unlink(missing_ok=True)
        lock.close()


def hands_pair(signin: Path = SIGNIN, call=hands.device_call, ask=input) -> str:
    """ampi-signin and Ampi Device (on Ampi's own phone, through the hub) learn each other's certificate. The hub and the
    Wi-Fi in between could swap both: so the owner compares the code printed here with the one Ampi Device shows on that
    phone's own screen, taps "It matches" there, and says so here. Returns "paired" or why not."""
    me = signin_der(signin)
    if not me:
        return "the sign-in service isn't installed (deploy/install-phone.sh)"
    try:
        device = trust.parse_cert(call({"cmd": "vault_cert"}, time.monotonic() + 20).get("cert", ""))
        shown = call({"cmd": "vault_pin", "cert": base64.b64encode(me).decode()}, time.monotonic() + 20).get("code")
    except hands.Refused as e:
        return f"Ampi's phone said {e.code} (is Ampi Device updated, and the hub connected?)"
    code = hands.pair_code(me, device)
    if shown != code:
        return "the phone works out another code: something between this server and the phone changed what was sent. Nothing was pinned"
    print(f"\nAmpi's phone now shows a code. It must be exactly:\n\n    {code}\n")
    print("If it is, tap \"It matches\" on Ampi's phone; if not, tap \"It doesn't match\".")
    if ask("Did it match, and did you tap \"It matches\" there? (yes/no) ").strip().lower() not in ("y", "yes"):
        return "not confirmed: nothing was pinned here (tap \"It doesn't match\" on the phone if it still asks)"
    try:
        if call({"cmd": "vault_cert"}, time.monotonic() + 20).get("pinned") is not True:
            return "the phone hasn't pinned it (\"It matches\" wasn't tapped there): run this again"
    except hands.Refused as e:
        return f"Ampi's phone said {e.code}"
    fd, tmp = tempfile.mkstemp(dir=signin, prefix=".new-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"cert": base64.b64encode(device).decode(), "added": time.strftime("%Y-%m-%d %H:%M"), "code": code}, f)
        if hasattr(os, "chown"):
            os.chown(tmp, 0, signin.stat().st_gid)
        os.chmod(tmp, 0o640)
        os.replace(tmp, signin / "hands.json")
    except BaseException:
        os.unlink(tmp)
        raise
    return "paired"


def main(argv: list[str] | None = None, conf: Path = trust.CONF, signin: Path = SIGNIN) -> int:
    p = argparse.ArgumentParser(prog="ampi-phone", description="Pair and remove the owner's phone (root).")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("offer")
    sub.add_parser("code")
    sub.add_parser("pair").add_argument("name")
    s = sub.add_parser("add")
    s.add_argument("name")
    s.add_argument("--code", required=True)
    sub.add_parser("devices")
    sub.add_parser("remove").add_argument("name")
    sub.add_parser("status")
    u = sub.add_parser("update")
    u.add_argument("apk", type=Path)
    u.add_argument("--code", type=int, required=True)
    u.add_argument("--name", required=True)
    sub.add_parser("hands-pair")
    a = p.parse_args(argv)
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        print("run me as root", file=sys.stderr)
        return 1
    try:
        if a.cmd == "offer":
            c = trust.load_config(conf)
            offer = {"v": 2, "host": c["host"], "port": c["port"],
                     "cert": base64.b64encode(trust.server_der(conf)).decode(),
                     "signin": base64.b64encode(signin_der(signin)).decode()}
            if c.get("relay"):  # the phone reaches this box through the Ampi relay (docs/RELAY.md)
                offer.update(relay=c["relay"], box=c["box"])
            print(json.dumps(offer))
        elif a.cmd == "pair":
            result = pair(conf, a.name, signin)
            print(f"\n{a.name} is paired" if result == "paired" else f"\nNot paired: {result}")
            return 0 if result == "paired" else 1
        elif a.cmd == "code":
            print(trust.pair_code(trust.server_der(conf), read_cert(), signin_der(signin)))
        elif a.cmd == "add":
            add(conf, a.name, read_cert(), a.code, signin)
            print(f"{a.name} is paired")
        elif a.cmd == "devices":
            for f in sorted((conf / "devices").glob("*.json")):
                print(describe(f, conf, signin))
            for f in sorted((signin / "devices").glob("*.json")):
                if not (conf / "devices" / f.name).exists():
                    print(f"{f.stem}  only known to the sign-in service: ampi-phone remove {f.stem}")
        elif a.cmd == "remove":
            remove(conf, a.name, signin)
            print(f"{a.name} was removed and disconnected")
        elif a.cmd == "update":
            meta = put_update(conf, a.apk, a.code, a.name)
            print(f"app {meta['name']} ({meta['code']}, {meta['size']} bytes, sha256 {meta['sha256'][:16]}…) is offered")
            try:
                told = tell_gateway().get("offered") or []
                print("told now: " + (", ".join(told) if told else "no phone that can update itself is connected; "
                                      "it is told when it connects"))
            except (FileNotFoundError, ConnectionRefusedError):
                print("the gateway isn't running: phones are told when they connect")
        elif a.cmd == "hands-pair":
            result = hands_pair(signin)
            print("\nAmpi's phone and the sign-in service are paired" if result == "paired" else f"\nNot paired: {result}")
            return 0 if result == "paired" else 1
        elif a.cmd == "status":
            try:
                print(json.dumps(status(), indent=2))
            except (FileNotFoundError, ConnectionRefusedError):
                print("nothing is running: no phone is paired")
    except (ValueError, OSError) as e:
        print(f"ampi-phone: {e}", file=sys.stderr)
        return 1
    except subprocess.CalledProcessError as e:
        print(f"ampi-phone: {' '.join(e.cmd)} failed: {(e.stderr or e.stdout or '').strip()[:300]}", file=sys.stderr)
        return 1
    return 0
