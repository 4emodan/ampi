"""The Ampi relay: one public service that joins a phone's connection to its box's (docs/RELAY.md).

    ampi-relay serve --cert fullchain.pem --key privkey.pem [--port 443] [--boxes /etc/ampi-relay/boxes]
    ampi-relay add NAME        a new box: prints its id and key once (only a hash of the key is kept)
    ampi-relay remove ID       a lost box: its key stops working at once
    ampi-relay list
    ampi-relay box [--config /etc/ampi-relay/box.toml]     on the box: its side (box.py)

Boxes connect out and stay connected. A phone names a box; the relay asks that box for a second connection and passes
bytes between the two. Inside runs the phone's own mutual TLS with its box (both pinned at pairing): the relay can't
read, change or fake anything, only refuse or delay. It keeps nothing but the list of box ids with a hash of each key,
and its log has counts, never addresses.

Protocol: TLS, then one JSON line from the client, one back, then (for a phone and a box's data connection) raw bytes.
    box:        {"v": 1, "box": ID, "key": KEY}               -> {"ok": true}, then {"open": TICKET} / {"ping": T}
                (the box answers anything, e.g. {"pong": T}, at least every 200 s)
    box data:   {"v": 1, "box": ID, "key": KEY, "ticket": T}  -> {"ok": true}, then the phone's bytes
    phone:      {"v": 1, "phone": ID[, "pair": true]}         -> {"ok": true}, then the box's bytes; or
                {"ok": false, "code": "offline"}               (also for an id that doesn't exist: nobody learns which do)
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import ssl
import sys
import time
from collections import Counter, OrderedDict, deque
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger("ampi-relay")

BOX_RE = re.compile(r"[a-z2-7]{20}")
KEY_RE = re.compile(r"[A-Za-z0-9_-]{43}")
TICKET_RE = re.compile(r"[A-Za-z0-9_-]{22}")
HELLO_MAX, HELLO_WAIT = 512, 10.0
HANDSHAKE_S = 10.0
OPEN_WAIT = 10.0  # how long a phone waits for its box's second connection
PING_EVERY, BOX_SILENT = 60.0, 200.0
IDLE = 900.0  # a joined pair with no bytes either way this long ends (the companion pings every 170 s)
PAIRS_PER_BOX, WAITING_PER_BOX = 8, 4
CONNECTIONS = 1024  # all at once
PER_ADDR, PER_ADDR_PER_MINUTE = 8, 60  # TLS handshakes and hellos: at once, and a minute, per address (/56 for IPv6)
# Addresses a box signed in from in the last day: slots nobody else can take, so a flood can't keep boxes out.
RESERVED, KNOWN_S, KNOWN_MAX, RECENT_MAX = 128, 24 * 3600, 20000, 20000
RATE, BURST = 256 * 1024, 2 * 1024 * 1024  # bytes a second per box, both ways together (approvals and logins are tiny)
CHUNK = 64 * 1024
DEFAULT_BOXES = Path("/etc/ampi-relay/boxes")


# --- the boxes -------------------------------------------------------------------------------------------------

def key_hash(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


class Boxes:
    """`ID SHA256(KEY) NAME` lines, root's. Read again whenever the file changes."""

    def __init__(self, path: Path = DEFAULT_BOXES):
        self.path = path
        self.stamp: tuple | None = None
        self.hashes: dict[str, str] = {}

    def _load(self) -> None:
        try:
            st = self.path.stat()
        except OSError:
            self.hashes, self.stamp = {}, None
            return
        stamp = (st.st_mtime_ns, st.st_size, st.st_ino)
        if stamp == self.stamp:
            return
        hashes = {}
        try:
            text = self.path.read_text(encoding="utf-8")
        except OSError:
            log.error("can't read %s", self.path)
            return
        for line in text.splitlines():
            parts = line.split(maxsplit=2)
            if len(parts) >= 2 and BOX_RE.fullmatch(parts[0]) and re.fullmatch(r"[0-9a-f]{64}", parts[1]):
                hashes[parts[0]] = parts[1]
        self.hashes, self.stamp = hashes, stamp

    def check(self, box: object, key: object) -> bool:
        if not isinstance(box, str) or not isinstance(key, str) or not BOX_RE.fullmatch(box) or not KEY_RE.fullmatch(key):
            return False
        self._load()
        want = self.hashes.get(box)
        return want is not None and hmac.compare_digest(want, key_hash(key))


# --- limits ----------------------------------------------------------------------------------------------------

class Gate:
    """Per address: how many at once before the hello is done, and how many a minute. Addresses boxes come from keep
    reserved slots; when too many addresses were seen, the oldest are forgotten (never: everyone refused)."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.running: Counter = Counter()
        self.recent: OrderedDict[str, deque] = OrderedDict()
        self.known: OrderedDict[str, float] = OrderedDict()
        self.total = 0

    def boxed(self, key: str) -> None:
        self.known[key] = self.clock()
        self.known.move_to_end(key)
        while len(self.known) > KNOWN_MAX:
            self.known.popitem(last=False)

    @staticmethod
    def key(address: str) -> str:
        try:
            ip = ipaddress.ip_address(address.split("%", 1)[0])
        except ValueError:
            return "?"
        if isinstance(ip, ipaddress.IPv6Address):
            if ip.ipv4_mapped:
                return str(ip.ipv4_mapped)
            return str(ipaddress.ip_network((ip, 56), strict=False))  # what one customer usually gets
        return str(ip)

    def enter(self, key: str) -> bool:
        now = self.clock()
        known = now - self.known.get(key, -1e18) < KNOWN_S
        if self.total >= CONNECTIONS - (0 if known else RESERVED) or self.running[key] >= PER_ADDR:
            return False
        q = self.recent.get(key)
        if q is None:
            while len(self.recent) >= RECENT_MAX:
                self.recent.popitem(last=False)
            q = self.recent[key] = deque()
        else:
            self.recent.move_to_end(key)
        while q and q[0] <= now - 60:
            q.popleft()
        if len(q) >= PER_ADDR_PER_MINUTE:
            return False
        q.append(now)
        self.total += 1
        self.running[key] += 1
        return True

    def leave(self, key: str) -> None:
        self.total -= 1
        self.running[key] -= 1
        if self.running[key] <= 0:
            del self.running[key]


class Bucket:
    def __init__(self, rate: float = RATE, burst: float = BURST, clock=time.monotonic):
        self.rate, self.burst, self.clock = rate, burst, clock
        self.tokens, self.at = burst, clock()

    async def take(self, n: int) -> None:
        now = self.clock()
        self.tokens = min(self.burst, self.tokens + (now - self.at) * self.rate)
        self.at = now
        self.tokens -= n
        if self.tokens < 0:
            await asyncio.sleep(-self.tokens / self.rate)


# --- the relay -------------------------------------------------------------------------------------------------

@dataclass
class Box:
    id: str
    writer: asyncio.StreamWriter
    pairs: int = 0
    waiting: dict = field(default_factory=dict)  # ticket -> future of (reader, writer, over)
    bucket: Bucket = field(default_factory=Bucket)

    def send(self, msg: dict) -> None:
        if self.writer.is_closing() or self.writer.transport.get_write_buffer_size() > 64 * 1024:
            self.writer.transport.abort()
            raise ConnectionError("the box doesn't read")
        self.writer.write(json.dumps(msg).encode() + b"\n")


def _say(writer: asyncio.StreamWriter, msg: dict) -> None:
    writer.write(json.dumps(msg).encode() + b"\n")


class Relay:
    def __init__(self, boxes: Boxes, ctx: ssl.SSLContext | None = None):
        self.boxes, self.ctx = boxes, ctx
        self.online: dict[str, Box] = {}
        self.gate = Gate()
        self.counts: Counter = Counter()
        self._tasks: set[asyncio.Task] = set()

    async def accept(self, sock: socket.socket) -> None:
        loop = asyncio.get_running_loop()
        while True:
            try:
                conn, addr = await loop.sock_accept(sock)
            except OSError:
                await asyncio.sleep(0.5)
                continue
            key = self.gate.key(str(addr[0]) if addr else "?")
            if not self.gate.enter(key):
                self.counts["refused"] += 1
                conn.close()
                continue
            task = loop.create_task(self._connection(conn, key))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)

    async def _connection(self, conn: socket.socket, key: str) -> None:
        loop = asyncio.get_running_loop()
        writer = None
        entered = True
        try:
            try:
                conn.setblocking(False)
                with contextlib.suppress(OSError):
                    conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                    conn.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                reader = asyncio.StreamReader(limit=HELLO_MAX + 2)
                protocol = asyncio.StreamReaderProtocol(reader)
                transport, _ = await loop.connect_accepted_socket(
                    lambda: protocol, conn, ssl=self.ctx, ssl_handshake_timeout=HANDSHAKE_S if self.ctx else None)
                writer = asyncio.StreamWriter(transport, protocol, reader, loop)
                line = await asyncio.wait_for(reader.readline(), HELLO_WAIT)
                hello = json.loads(line) if line.endswith(b"\n") and len(line) <= HELLO_MAX else None
            except (OSError, ssl.SSLError, asyncio.TimeoutError, ConnectionError, ValueError, asyncio.LimitOverrunError):
                if writer is None:
                    conn.close()  # (with a transport, it closes the socket itself: below)
                return
            finally:
                self.gate.leave(key)
                entered = False
            if not isinstance(hello, dict) or type(hello.get("v")) is not int or hello["v"] != 1:
                return
            await self.handle(hello, reader, writer, key)
        except Exception:
            log.exception("connection failed")
        finally:
            if entered:
                self.gate.leave(key)
            if writer is not None:
                if not writer.is_closing():  # the last answer still goes out (abort() would drop it)
                    writer.close()
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(writer.wait_closed(), 3)
                writer.transport.abort()

    async def handle(self, hello: dict, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, key: str = "?") -> None:
        if "phone" in hello:
            await self._phone(hello, reader, writer)
        elif "ticket" in hello:
            await self._box_data(hello, reader, writer)
        elif "box" in hello:
            await self._box(hello, reader, writer, key)

    async def _box(self, hello: dict, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, key: str = "?") -> None:
        if not self.boxes.check(hello.get("box"), hello.get("key")):
            self.counts["bad key"] += 1
            _say(writer, {"ok": False, "code": "unknown"})
            await writer.drain()
            return
        bid = hello["box"]
        self.gate.boxed(key)
        old = self.online.get(bid)
        if old is not None:
            old.writer.transport.abort()
        box = self.online[bid] = Box(bid, writer)
        _say(writer, {"ok": True})
        self.counts["box connected"] += 1
        pinger = asyncio.create_task(self._ping(box))
        try:
            while True:
                line = await asyncio.wait_for(reader.readline(), BOX_SILENT)
                if not line:
                    break
        except (asyncio.TimeoutError, OSError, ValueError, asyncio.LimitOverrunError):
            pass
        finally:
            pinger.cancel()
            if self.online.get(bid) is box:
                del self.online[bid]
            for fut in box.waiting.values():
                if not fut.done():
                    fut.cancel()

    async def _ping(self, box: Box) -> None:
        with contextlib.suppress(ConnectionError):
            while True:
                await asyncio.sleep(PING_EVERY)
                box.send({"ping": int(time.time())})

    async def _box_data(self, hello: dict, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        ticket = hello.get("ticket")
        if not isinstance(ticket, str) or not TICKET_RE.fullmatch(ticket) or not self.boxes.check(hello.get("box"), hello.get("key")):
            return
        box = self.online.get(hello["box"])
        fut = box.waiting.pop(ticket, None) if box is not None else None
        if fut is None or fut.done():
            return
        over = asyncio.Event()
        _say(writer, {"ok": True})
        fut.set_result((reader, writer, over))
        await over.wait()

    async def _phone(self, hello: dict, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        bid = hello.get("phone")
        box = self.online.get(bid) if isinstance(bid, str) else None
        if box is None or box.pairs + len(box.waiting) >= PAIRS_PER_BOX or len(box.waiting) >= WAITING_PER_BOX:
            self.counts["phone refused"] += 1
            _say(writer, {"ok": False, "code": "offline" if box is None else "busy"})
            await writer.drain()
            return
        ticket = secrets.token_urlsafe(16)
        fut = asyncio.get_running_loop().create_future()
        box.waiting[ticket] = fut
        try:
            # "pair": a phone pairing by QR code (the box joins it to its pairing socket, not the gateway's).
            box.send({"open": ticket, "pair": True} if hello.get("pair") is True else {"open": ticket})
            await asyncio.wait({fut}, timeout=OPEN_WAIT)  # (not wait_for: the box going away cancels fut, not this task)
        except ConnectionError:
            pass
        finally:
            box.waiting.pop(ticket, None)
        if not fut.done() or fut.cancelled():
            fut.cancel()
            _say(writer, {"ok": False, "code": "offline"})
            with contextlib.suppress(OSError):
                await writer.drain()
            return
        other_reader, other_writer, over = fut.result()
        box.pairs += 1
        self.counts["joined"] += 1
        try:
            _say(writer, {"ok": True})
            await splice(reader, writer, other_reader, other_writer, box.bucket)
        finally:
            box.pairs -= 1
            other_writer.transport.abort()
            over.set()

    async def report(self) -> None:
        while True:
            await asyncio.sleep(3600)
            log.info("boxes online %d; last hour: %s", len(self.online), dict(self.counts) or "nothing")
            self.counts.clear()


async def _pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter, bucket: Bucket, seen: list) -> None:
    while True:
        data = await src.read(CHUNK)
        if not data:
            return
        await bucket.take(len(data))
        seen[0] = time.monotonic()
        dst.write(data)
        await dst.drain()


async def splice(ar: asyncio.StreamReader, aw: asyncio.StreamWriter, br: asyncio.StreamReader, bw: asyncio.StreamWriter,
                 bucket: Bucket, idle: float | None = None) -> None:
    """Bytes both ways until either side ends or nothing moves for `idle` seconds."""
    idle = IDLE if idle is None else idle
    seen = [time.monotonic()]

    async def quiet() -> None:
        while time.monotonic() - seen[0] < idle:
            await asyncio.sleep(min(60.0, idle / 4))

    tasks = [asyncio.create_task(_pipe(ar, bw, bucket, seen)), asyncio.create_task(_pipe(br, aw, bucket, seen)),
             asyncio.create_task(quiet())]
    try:
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for t in tasks:
            t.cancel()
        for w in (aw, bw):
            with contextlib.suppress(Exception):
                if not w.is_closing():
                    await asyncio.wait_for(w.drain(), 2)
            w.transport.abort()
        await asyncio.gather(*tasks, return_exceptions=True)


# --- running it ------------------------------------------------------------------------------------------------

def tls_context(cert: str, key: str) -> ssl.SSLContext:
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(cert, key)
    return ctx


async def serve(port: int, cert: str, key: str, boxes: Path, host: str = "") -> None:
    relay = Relay(Boxes(boxes), tls_context(cert, key))
    socks = []
    for fam, addr in ((socket.AF_INET6, "::"), (socket.AF_INET, "0.0.0.0")) if not host else ((socket.AF_INET, host),):
        try:
            s = socket.socket(fam, socket.SOCK_STREAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if fam == socket.AF_INET6:
                s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
            s.bind((addr, port))
            s.listen(256)
            s.setblocking(False)
            socks.append(s)
            break
        except OSError:
            continue
    if not socks:
        raise SystemExit(f"can't listen on port {port}")

    async def reload_tls() -> None:  # certbot renews the files: new connections get the new ones
        stamp = None
        while True:
            with contextlib.suppress(OSError):
                now = (os.stat(cert).st_mtime_ns, os.stat(key).st_mtime_ns)
                if stamp is not None and now != stamp:
                    with contextlib.suppress(ssl.SSLError, OSError):
                        relay.ctx = tls_context(cert, key)
                        log.info("certificate reloaded")
                stamp = now
            await asyncio.sleep(3600)

    log.info("ready on port %d", port)
    await asyncio.gather(*(relay.accept(s) for s in socks), relay.report(), reload_tls())


def add(path: Path, name: str) -> tuple[str, str]:
    box = "".join(secrets.choice("abcdefghijklmnopqrstuvwxyz234567") for _ in range(20))
    key = secrets.token_urlsafe(32)
    name = re.sub(r"[^\w .@-]", "", name)[:60] or "box"
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        os.chmod(path, 0o644)  # only hashes: the relay's own user must read it
        f.write(f"{box} {key_hash(key)} {name}\n")
    return box, key


def remove(path: Path, box: str) -> bool:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return False
    keep = [x for x in lines if x.split(maxsplit=1)[:1] != [box]]
    if len(keep) == len(lines):
        return False
    tmp = path.with_suffix(".tmp")
    tmp.write_text("".join(x + "\n" for x in keep), encoding="utf-8")
    os.chmod(tmp, 0o644)
    tmp.replace(path)
    return True


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="ampi-relay")
    p.add_argument("--boxes", type=Path, default=DEFAULT_BOXES)
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve")
    s.add_argument("--port", type=int, default=443)
    s.add_argument("--cert", required=True)
    s.add_argument("--key", required=True)
    sub.add_parser("add").add_argument("name")
    sub.add_parser("remove").add_argument("id")
    sub.add_parser("list")
    sub.add_parser("box", help="the box's side (ampi-relay-box.service)").add_argument(
        "--config", default="/etc/ampi-relay/box.toml")
    a = p.parse_args(argv)
    if a.cmd == "box":
        from .box import main as box_main
        return box_main(a.config)
    logging.basicConfig(level=logging.INFO, format="%(name)s: %(message)s", stream=sys.stderr)
    if a.cmd == "serve":
        asyncio.run(serve(a.port, a.cert, a.key, a.boxes))
    elif a.cmd == "add":
        box, key = add(a.boxes, a.name)
        print(f"box id:  {box}\nbox key: {key}\n(the key is shown only now: put it in the box's relay.toml)")
    elif a.cmd == "remove":
        print("removed" if remove(a.boxes, a.id) else "no such box")
    else:
        with contextlib.suppress(OSError):
            for line in a.boxes.read_text(encoding="utf-8").splitlines():
                parts = line.split(maxsplit=2)
                print(f"{parts[0]}  {parts[2] if len(parts) > 2 else ''}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
