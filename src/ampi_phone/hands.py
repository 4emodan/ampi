"""The sign-in channel from ampi-signin to Ampi Device on Ampi's own phone (docs/COMPANION.md, "Signing in to an app on
Ampi's phone"; standard library).

Ampi's phone is reached through the hub computer, over adb (on the home Wi-Fi: plain text) and an SSH forward
(/run/ampi-device/device.sock). A login must cross none of that readable: here TLS 1.3 runs between ampi-signin and
Ampi Device, both certificates pinned (ampi-signin's own, fixed by `ampi-phone hands-pair`; Ampi Device's key is in the
phone's keystore). Its records travel inside ordinary device requests ({"cmd":"vault","ch","tls"}), so whoever carries them
can only delay or drop them. Ampi Device is the TLS client, ampi-signin the server (as with the owner's phone).

Inside, one request per channel: {"op":"fill","app","user","secret","press"} or {"op":"code","app","code","press"}; Ampi
Device checks for itself which app is in front (package and signing certificate) and which fields it fills.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import json
import secrets
import socket
import ssl
import struct
import time
from collections.abc import Callable
from pathlib import Path

from . import trust

DEVICE = "/run/ampi-device/device.sock"
# The apps a saved login may be typed into, and the site it is saved for (companion Hosts.APPS, Ampi Device Vault.APPS).
APPS = {"instagram": ("com.instagram.android", "instagram.com"), "threads": ("com.instagram.barcelona", "instagram.com")}
APP_SITES = frozenset(site for _, site in APPS.values())
MAX_TLS = 16_384  # bytes of TLS records in one request or answer (a whole handshake fits)
MAX_FRAME = 4096
CODES = frozenset({"stopped", "late", "no_pin", "no_channel", "untrusted", "not_front", "not_genuine", "covered", "form", "no_field",
                   "too_late", "danger", "not_set", "busy", "bad_request", "failed", "listeners"})


class Refused(Exception):
    """Ampi Device or the link said no; `code` is one of CODES (or "offline")."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def pair_code(signin: bytes, device: bytes) -> str:
    """What the owner compares with Ampi's phone's own screen (Vault.code in Ampi Device): over both certificates."""
    text = "ampi-hands-v1\n" + hashlib.sha256(signin).hexdigest() + "\n" + hashlib.sha256(device).hexdigest() + "\n"
    code = base64.b32encode(hashlib.sha256(text.encode()).digest()).decode()[:20]
    return " ".join(code[i:i + 5] for i in range(0, 20, 5))


def pinned(conf: Path) -> bytes:
    """Ampi Device's certificate, fixed by `ampi-phone hands-pair` (raises OSError/ValueError when there is none)."""
    return trust.parse_cert(json.loads((conf / "hands.json").read_text(encoding="utf-8"))["cert"])


def context(conf: Path, device: bytes) -> ssl.SSLContext:
    """TLS 1.3, ampi-signin's own key; only Ampi Device's pinned certificate gets in."""
    c = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    c.minimum_version = ssl.TLSVersion.TLSv1_3
    c.verify_mode = ssl.CERT_REQUIRED
    c.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
    c.num_tickets = 0
    c.load_cert_chain(conf / "server.crt", conf / "server.key")
    c.load_verify_locations(cadata=device)
    return c


def device_call(req: dict, deadline: float, address: str = DEVICE) -> dict:
    """One JSON line to Ampi Device through the hub's forward, one back."""
    left = deadline - time.monotonic()
    if left <= 0:
        raise Refused("late")
    try:
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(min(5, left))
            s.connect(address)
            s.settimeout(max(0.1, deadline - time.monotonic()))
            s.sendall(json.dumps({**req, "until": int((time.time() + max(1, deadline - time.monotonic())) * 1000)}).encode() + b"\n")
            out = b""
            while not out.endswith(b"\n"):
                part = s.recv(65536)
                if not part or len(out) > 4 * MAX_TLS:
                    raise Refused("offline")
                out += part
    except (OSError, TimeoutError):
        raise Refused("offline") from None
    try:
        r = json.loads(out)
    except ValueError:
        raise Refused("failed") from None
    if not isinstance(r, dict):
        raise Refused("failed")
    if r.get("ok") is not True:
        code = r.get("error")
        raise Refused(code if isinstance(code, str) and code in CODES else "failed")
    return r.get("data") if isinstance(r.get("data"), dict) else {}


class Channel:
    """TLS over device requests. `call(req, deadline) -> data` is device_call (a fake in tests)."""

    def __init__(self, ctx: ssl.SSLContext, device: bytes, deadline: float,
                 call: Callable[[dict, float], dict] = device_call):
        self.device, self.deadline, self.call = device, deadline, call
        self.ch = secrets.token_hex(8)
        self.inc, self.out = ssl.MemoryBIO(), ssl.MemoryBIO()
        self.tls = ctx.wrap_bio(self.inc, self.out, server_side=True)
        self.sent_first = False

    def _trip(self) -> None:
        """What this side has to say goes to the phone; what it answers comes back."""
        data = self.out.read()
        if len(data) > MAX_TLS:
            raise Refused("failed")
        req = {"cmd": "vault", "ch": self.ch, "tls": base64.b64encode(data).decode()}
        if not self.sent_first:
            req["new"] = True  # the phone starts a new channel (and ends any other)
            self.sent_first = True
        r = self.call(req, self.deadline)
        tls = r.get("tls")
        if not isinstance(tls, str) or len(tls) > MAX_TLS * 4 // 3 + 4:
            raise Refused("failed")
        try:
            got = base64.b64decode(tls, validate=True)
        except (binascii.Error, ValueError):
            raise Refused("failed") from None
        if got:
            self.inc.write(got)
        elif not data:
            raise Refused("failed")  # neither side has anything to say: it would go round for ever

    def open(self) -> None:
        for _ in range(8):
            try:
                self.tls.do_handshake()
                break
            except ssl.SSLWantReadError:
                self._trip()
            except ssl.SSLCertVerificationError:
                raise Refused("untrusted") from None
            except ssl.SSLError:
                raise Refused("failed") from None
        else:
            raise Refused("failed")
        if self.tls.getpeercert(True) != self.device:
            raise Refused("untrusted")

    def request(self, msg: dict) -> dict:
        """One message in, its answer out (4-byte length + JSON, as with the owner's phone)."""
        body = json.dumps(msg).encode()
        try:
            self.tls.write(struct.pack(">I", len(body)) + body)
        except ssl.SSLError:
            raise Refused("failed") from None
        got = b""
        for _ in range(8):
            self._trip()
            try:
                while len(got) <= 4 + MAX_FRAME:
                    part = self.tls.read(MAX_FRAME)
                    if not part:
                        raise ssl.SSLZeroReturnError
                    got += part
            except ssl.SSLWantReadError:
                pass
            except ssl.SSLZeroReturnError:
                break
            except ssl.SSLError:
                raise Refused("failed") from None
            if len(got) >= 4 and len(got) >= 4 + int.from_bytes(got[:4], "big"):
                break
        n = int.from_bytes(got[:4], "big") if len(got) >= 4 else 0
        if not 0 < n <= MAX_FRAME or len(got) < 4 + n:
            raise Refused("failed")
        try:
            r = json.loads(got[4:4 + n])
        except ValueError:
            raise Refused("failed") from None
        if not isinstance(r, dict):
            raise Refused("failed")
        return r

    def close(self) -> None:
        try:
            self.tls.unwrap()
        except (ssl.SSLError, OSError, ValueError):
            pass
        try:
            if self.out.pending:
                self._trip()
        except Refused:
            pass


def fill(conf: Path, app: str, values: dict, deadline: float, call: Callable[[dict, float], dict] = device_call) -> dict:
    """Has Ampi Device type `values` ({"user","secret"} or {"code"}, plus "press") into `app`. Returns its answer
    ({"ok":true,"pressed"} or {"ok":false,"error"}); raises Refused when the channel fails."""
    try:
        device = pinned(conf)
        ctx = context(conf, device)
    except (OSError, ValueError, KeyError, ssl.SSLError):
        raise Refused("no_pin") from None
    ch = Channel(ctx, device, deadline, call)
    try:
        ch.open()
        op = "code" if "code" in values else "fill"
        r = ch.request({"op": op, "app": app, **values})
    finally:
        ch.close()
    if r.get("ok") is True:
        return {"ok": True, "pressed": r.get("pressed") is True}
    code = r.get("error")
    return {"ok": False, "error": code if isinstance(code, str) and code in CODES else "failed"}
