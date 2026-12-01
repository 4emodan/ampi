"""The box's side of the Ampi relay (docs/RELAY.md): connects out to the relay and stays connected; for each phone the
relay announces, opens a second connection and joins it to the phone gateway's relay socket.

    python3 -I /usr/local/lib/ampi-relay/run.py box --config /etc/ampi-relay/box.toml     (ampi-relay-box.service)

It holds the box's relay key, which only lets the box be reached. It can neither read nor make the phone's TLS: that
runs between the phone and the gateway, as it does without a relay.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import random
import re
import ssl
import time
import tomllib
from dataclasses import dataclass
from pathlib import Path

from .relay import BOX_RE, KEY_RE, TICKET_RE, Bucket, splice

log = logging.getLogger("ampi-relay-box")
JOINS = 8  # phone connections at once


class Refused(Exception):
    """The relay doesn't know this box's key."""
SILENT = 200.0  # the relay pings every 60 s


@dataclass(frozen=True)
class BoxConfig:
    host: str
    port: int
    box: str
    key: str
    gateway: str  # the gateway's relay socket (a path; "tcp:127.0.0.1:PORT" only for tests)
    cafile: str = ""  # only for tests: trust this certificate instead of the system's
    pair: str = "/run/ampi-phone-pair/pair.sock"  # `ampi-phone pair`, while it runs (pairing by QR code)

    @staticmethod
    def load(path: Path) -> "BoxConfig":
        with open(path, "rb") as f:
            raw = tomllib.load(f)
        if set(raw) - {"relay", "box", "key_file", "gateway", "cafile", "pair"}:
            raise ValueError("box.toml takes relay, box, key_file, gateway, pair and cafile")
        m = re.fullmatch(r"([A-Za-z0-9.-]{1,253}):(\d{1,5})", str(raw.get("relay", "")))
        if not m:
            raise ValueError('relay: "relay.example.net:443"')
        if not BOX_RE.fullmatch(str(raw.get("box", ""))):
            raise ValueError("box: the id `ampi-relay add` printed")
        key = Path(str(raw.get("key_file", "/etc/ampi-relay/box.key"))).read_text().strip()
        if not KEY_RE.fullmatch(key):
            raise ValueError("key_file: holds the key `ampi-relay add` printed")
        return BoxConfig(m[1], int(m[2]), raw["box"], key, str(raw.get("gateway", "/run/ampi-phone-relay.sock")),
                         str(raw.get("cafile", "")), str(raw.get("pair", "/run/ampi-phone-pair/pair.sock")))

    def context(self) -> ssl.SSLContext:
        ctx = ssl.create_default_context(cafile=self.cafile or None)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        return ctx


class BoxLink:
    def __init__(self, conf: BoxConfig):
        self.conf = conf
        self.ctx = conf.context()
        self.joins = 0
        self.up_since = 0.0  # when the control connection last got the relay's ok
        self._tasks: set[asyncio.Task] = set()

    async def _open(self, hello: dict) -> tuple[asyncio.StreamReader, asyncio.StreamWriter, dict]:
        r, w = await asyncio.wait_for(asyncio.open_connection(self.conf.host, self.conf.port, ssl=self.ctx,
                                                              server_hostname=self.conf.host, limit=64 * 1024), 20)
        try:
            w.write(json.dumps({"v": 1, **hello}).encode() + b"\n")
            await w.drain()
            answer = json.loads(await asyncio.wait_for(r.readline(), 15) or b"null")
        except BaseException:
            w.transport.abort()
            raise
        if not isinstance(answer, dict):
            w.transport.abort()
            raise ConnectionError("the relay didn't answer")
        return r, w, answer

    async def run(self) -> None:
        wait = 5.0
        while True:
            self.up_since = 0.0
            try:
                await self.control()
            except Refused:
                log.error("the relay doesn't know this box's key (ampi-relay add); trying again in an hour")
                wait = 3600.0
            except (OSError, asyncio.TimeoutError, ConnectionError, ValueError, ssl.SSLError, RuntimeError) as e:
                log.info("relay connection ended (%s)", type(e).__name__)
            if self.up_since and time.monotonic() - self.up_since > 60:
                wait = 5.0  # it was up for a while: a fresh start, not a failing one
            await asyncio.sleep(wait * random.uniform(0.8, 1.2))
            wait = min(wait * 2, 300.0) if wait < 3600 else 5.0

    async def control(self) -> None:
        r, w, answer = await self._open({"box": self.conf.box, "key": self.conf.key})
        try:
            if not answer.get("ok"):
                raise Refused(answer.get("code"))
            log.info("connected to the relay")
            self.up_since = time.monotonic()
            while True:
                line = await asyncio.wait_for(r.readline(), SILENT)
                if not line:
                    raise ConnectionError("closed")
                msg = json.loads(line)
                if not isinstance(msg, dict):
                    continue
                if "ping" in msg:
                    w.write(json.dumps({"pong": int(time.time())}).encode() + b"\n")
                    await w.drain()
                ticket = msg.get("open")
                if isinstance(ticket, str) and TICKET_RE.fullmatch(ticket) and self.joins < JOINS:
                    self.joins += 1  # now: several "open" lines can come in one read
                    task = asyncio.create_task(self.join(ticket, msg.get("pair") is True))
                    self._tasks.add(task)
                    task.add_done_callback(self._tasks.discard)
        finally:
            w.transport.abort()

    async def join(self, ticket: str, pair: bool = False) -> None:
        """(self.joins was counted for it by control().) pair: to `ampi-phone pair`'s socket (there only while it runs)."""
        rw = gw = None
        try:
            r, rw, answer = await self._open({"box": self.conf.box, "key": self.conf.key, "ticket": ticket})
            if not answer.get("ok"):
                return
            to = self.conf.pair if pair else self.conf.gateway
            if to.startswith("tcp:127.0.0.1:"):
                opening = asyncio.open_connection("127.0.0.1", int(to.rsplit(":", 1)[1]), limit=64 * 1024)
            else:
                opening = asyncio.open_unix_connection(to, limit=64 * 1024)
            gr, gw = await asyncio.wait_for(opening, 5)
            await splice(r, rw, gr, gw, Bucket(rate=1e9, burst=1e9))
        except (OSError, asyncio.TimeoutError, ConnectionError, ValueError, ssl.SSLError, RuntimeError):
            pass
        finally:
            self.joins -= 1
            for w in (rw, gw):
                if w is not None:
                    w.transport.abort()


def main(config: str) -> int:
    logging.basicConfig(level=logging.INFO, format="%(name)s: %(message)s")
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(BoxLink(BoxConfig.load(Path(config))).run())
    return 0
