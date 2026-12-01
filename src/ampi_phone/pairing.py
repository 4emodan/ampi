"""Pairing by QR code, through the Ampi relay (docs/COMPANION.md, "Pairing by QR code").

`ampi-phone pair NAME` (root) shows a QR code: the relay, the box's id there, a SHA-256 of the gateway's certificate and a
one-time ticket. The companion scans it, reaches this box through the relay (it says "pair", and the box's relay link joins
it to the socket here instead of the gateway's), checks the certificate against the QR and sends the ticket with its own
certificate. The phone then shows a short code, worked out from all three certificates; the owner types it on the box
(the box never shows it: a "yes" to a code shown by the box could be given to someone else's phone) and confirms on
the phone. Only then is the phone added, as `ampi-phone add` does.

The ticket works once (a second phone gets nothing), for 10 minutes; five wrong tickets end the pairing. The QR holds no
secret beyond the ticket: someone who photographs it can at most start a pairing the owner then refuses (the codes
differ, or the owner's phone finds the ticket used).

Inside the pairing TLS (the gateway's own key; the phone pins it by the QR), JSON lines:
    phone: {"v": 3, "t": TICKET, "cert": BASE64 DER}   box: {"ok": true, "signin": BASE64 DER or ""}
    phone: {"confirm": true | false}                   box: {"paired": true} or {"paired": false, "error": TEXT}
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import hmac
import json
import os
import secrets
import ssl
from collections.abc import Awaitable, Callable
from pathlib import Path

from . import trust

PAIR_DIR = Path("/run/ampi-phone-pair")  # root:ampirelay 0750: only the box's relay link reaches the socket
PAIR_SOCKET = PAIR_DIR / "pair.sock"
LIFE = 600.0
WRONG_TICKETS = 5
SHORT = 11  # "ABCDE FGHIJ": 50 bits of the code; the ticket already limits it to one phone


def b64url(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def qr_text(relay: str, box: str, server_der: bytes, ticket: str) -> str:
    return f"AMPI3|{relay}|{box}|{b64url(hashlib.sha256(server_der).digest())}|{ticket}"


def short(code: str) -> str:
    return code[:SHORT]


def server_context(conf: Path) -> ssl.SSLContext:
    c = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    c.minimum_version = ssl.TLSVersion.TLSv1_3
    c.num_tickets = 0
    c.load_cert_chain(conf / "server.crt", conf / "server.key")
    return c


class Pairing:
    """One pairing: the first phone with the right ticket, and the owner's yes on both sides."""

    def __init__(self, conf: Path, signin: bytes, ticket: str,
                 owner_types: Callable[[], Awaitable[str]],
                 add: Callable[[bytes, str], None],
                 say: Callable[[str], None] = print):
        self.conf, self.signin, self.ticket = conf, signin, ticket
        self.server = trust.server_der(conf)
        self.owner_types, self.add, self.say = owner_types, add, say
        self.wrong = 0
        self.used = False
        self.done = asyncio.Event()
        self.result: str | None = None  # "paired", or why not

    def finish(self, result: str) -> None:
        if self.result is None:
            self.result = result
        self.done.set()

    async def handle(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> None:
        mine = False
        try:
            mine = await self._handle(r, w)
        except (OSError, ValueError, asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, ssl.SSLError):
            mine = True
        except Exception as e:  # anything else ends this pairing too, rather than leaving it waiting
            self.say(f"Pairing failed: {type(e).__name__}")
            mine = True
        finally:
            if mine and self.used and not self.done.is_set():
                self.finish("the phone's connection ended")
            w.transport.abort()

    async def _line(self, r: asyncio.StreamReader, timeout: float) -> dict:
        raw = await asyncio.wait_for(r.readline(), timeout)
        msg = json.loads(raw) if raw else None
        if not isinstance(msg, dict):
            raise ValueError("closed")
        return msg

    async def _send(self, w: asyncio.StreamWriter, msg: dict) -> None:
        w.write(json.dumps(msg).encode() + b"\n")
        await w.drain()

    async def _used(self, w: asyncio.StreamWriter) -> bool:
        """Another phone after the first: told so (the owner's own phone then knows someone was quicker)."""
        await self._send(w, {"paired": False, "error": "this code was already used by another phone: refuse it on the "
                                                       "box and start again"})
        self.say("ANOTHER phone came with the same code after the first one: if you weren't expecting two, refuse.")
        return False

    async def _handle(self, r: asyncio.StreamReader, w: asyncio.StreamWriter) -> bool:
        """True when this was the pairing's phone (its connection ending ends the pairing)."""
        if self.done.is_set():
            return False
        if self.used:
            return await self._used(w)
        hello = await self._line(r, 30)
        if self.done.is_set():
            return False
        if self.used:
            return await self._used(w)
        if hello.get("v") != 3 or not isinstance(hello.get("t"), str) or not hmac.compare_digest(
                hello["t"].encode(), self.ticket.encode()):
            self.wrong += 1
            self.say("A phone came with a wrong ticket.")
            if self.wrong >= WRONG_TICKETS:
                self.finish("too many wrong tickets: start again")
            return False
        self.used = True  # one phone only, whatever happens next
        der = trust.parse_cert(hello.get("cert"))
        if any(d.der == der for d in trust.load_devices(self.conf)):
            await self._send(w, {"paired": False, "error": "this phone is already paired"})
            self.finish("that phone is already paired")
            return True
        code = trust.pair_code(self.server, der, self.signin)
        await self._send(w, {"ok": True, "signin": base64.b64encode(self.signin).decode()})
        phone = asyncio.create_task(self._line(r, LIFE))
        owner = asyncio.create_task(self.owner_types())
        try:
            await asyncio.wait({phone, owner}, return_when=asyncio.FIRST_COMPLETED)
            if phone.done() and (phone.exception() is not None or phone.result().get("confirm") is not True):
                self.finish("cancelled on the phone")
                return True
            typed = "".join((await owner).split()).upper()
            if typed != "".join(short(code).split()):
                await self._send(w, {"paired": False, "error": "refused on the box"})
                self.finish("refused" if typed in ("", "NO", "N") else "the code typed isn't this phone's: not paired")
                return True
            self.say("Now press “The codes match” on the phone.")
            answer = await phone
            if answer.get("confirm") is not True:
                self.finish("cancelled on the phone")
                return True
            try:
                await asyncio.to_thread(self.add, der, code)
            except Exception as e:  # (a service that wouldn't restart, too: add() takes the phone out again)
                await self._send(w, {"paired": False, "error": str(e)[:200] or type(e).__name__})
                self.finish(f"not paired: {e or type(e).__name__}")
                return True
            await self._send(w, {"paired": True})
            self.finish("paired")
            return True
        finally:
            for t in (phone, owner):
                t.cancel()

    async def serve(self, where: str) -> str:
        """`where`: a Unix socket path, or "tcp:127.0.0.1:PORT" (tests). Returns the result."""
        ctx = server_context(self.conf)
        if where.startswith("tcp:127.0.0.1:"):
            server = await asyncio.start_server(self.handle, "127.0.0.1", int(where.rsplit(":", 1)[1]), ssl=ctx,
                                                limit=16 * 1024, ssl_handshake_timeout=20)
        else:
            server = await asyncio.start_unix_server(self.handle, where, ssl=ctx, limit=16 * 1024, ssl_handshake_timeout=20)
            os.chmod(where, 0o660)
        try:
            await asyncio.wait_for(self.done.wait(), LIFE)
            await asyncio.sleep(0.2)  # the last answer on its way out
        except asyncio.TimeoutError:
            self.finish("10 minutes passed: start again")
        finally:
            server.close()
        return self.result or "ended"


def prepare_dir(path: Path = PAIR_DIR):
    """The socket's folder: root and the relay link's group only. Returns its lock (one pairing at a time)."""
    import fcntl  # (neither is on Windows, where the tests run too)
    import grp

    path.mkdir(mode=0o750, exist_ok=True)
    lock = open(path / ".lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        lock.close()
        raise ValueError("another `ampi-phone pair` is running") from None
    with contextlib.suppress(KeyError):
        os.chown(path, 0, grp.getgrnam("ampirelay").gr_gid)
    os.chmod(path, 0o2750)  # setgid: the socket gets the group too
    (path / "pair.sock").unlink(missing_ok=True)
    return lock


def new_ticket() -> str:
    return b64url(secrets.token_bytes(16))
