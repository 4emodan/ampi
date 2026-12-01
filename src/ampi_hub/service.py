"""ampi-adb: the only process on Ampi's box that uses adb (deploy/ampi-adb.service, user ampihub).

    ampi-adb --config /etc/ampi-hub/hub.toml --socket /run/ampi-device/hub.sock --caller ampitools

- Keeps the adopted phone's app offered on the box (adb forward to a Unix socket that only ampi-tools may open), and
  puts that back every 15 s: unplugging the phone or restarting it drops it.
- Answers ampi-tools (and nobody else: the caller's uid is checked) on its socket, one JSON line each way:
  {"cmd": "phones"} and {"cmd": "adopt", "serial", "model"}. That is all: no shell, no other adb command.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import socket
import struct
import sys
import tomllib
from pathlib import Path

from .adopt import AdoptError, Hub, HubConfig

log = logging.getLogger("ampi-adb")
FORWARD_EVERY = 15.0
MAX_LINE = 4096


def peer_uid(writer: asyncio.StreamWriter) -> int | None:
    sock = writer.get_extra_info("socket")
    if sock is None or not hasattr(socket, "SO_PEERCRED"):
        return None
    try:
        raw = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    except OSError:
        return None
    return struct.unpack("3i", raw)[1]


async def handle(hub: Hub, req: object) -> dict:
    if not isinstance(req, dict):
        return {"ok": False, "error": "bad request"}
    try:
        if req.get("cmd") == "phones":
            return {"ok": True, "data": await hub.phones()}
        if req.get("cmd") == "adopt":
            return {"ok": True, "data": hub.start(str(req.get("serial") or ""), str(req.get("model") or ""))}
    except AdoptError as e:
        return {"ok": False, "error": str(e)}
    return {"ok": False, "error": "bad request"}


class Service:
    def __init__(self, hub: Hub, callers: frozenset[int]):
        self.hub, self.callers = hub, callers
        self.busy = 0

    async def connection(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.busy += 1
        try:
            if peer_uid(writer) not in self.callers or self.busy > 4:
                return
            line = await asyncio.wait_for(reader.readline(), 10)
            try:
                req = json.loads(line) if line and len(line) <= MAX_LINE else None
            except ValueError:
                req = None
            resp = await asyncio.wait_for(handle(self.hub, req), 80)  # (ampi-tools waits 90 s)
            writer.write(json.dumps(resp).encode() + b"\n")
            await writer.drain()
        except (OSError, asyncio.TimeoutError, ValueError):
            pass
        except Exception:
            log.exception("request failed")
        finally:
            self.busy -= 1
            writer.close()

    async def forwarding(self) -> None:
        while True:
            with contextlib.suppress(Exception):
                await self.hub.keep_forward()
            await asyncio.sleep(FORWARD_EVERY)


async def serve(conf: HubConfig, path: str, callers: frozenset[int]) -> None:
    svc = Service(Hub(conf), callers)
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path)
    old = os.umask(0o117)
    try:
        server = await asyncio.start_unix_server(svc.connection, path, limit=MAX_LINE + 2)
    finally:
        os.umask(old)
    log.info("ready")
    fwd = asyncio.create_task(svc.forwarding())
    try:
        async with server:
            await server.serve_forever()
    finally:
        fwd.cancel()


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="ampi-adb")
    p.add_argument("--config", default="/etc/ampi-hub/hub.toml")
    p.add_argument("--socket", default="/run/ampi-device/hub.sock")
    p.add_argument("--state", default="/var/lib/ampi-hub/phone.json")
    p.add_argument("--caller", action="append", default=[], help="a user that may ask (ampi-tools' user)")
    a = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(name)s: %(message)s", stream=sys.stderr)
    import pwd  # (Linux only)
    callers = frozenset(pwd.getpwnam(u).pw_uid for u in a.caller)
    if not callers:
        p.error("--caller: ampi-tools' user")
    with open(a.config, "rb") as f:
        conf = HubConfig.parse(tomllib.load(f), Path(a.state))
    asyncio.run(serve(conf, a.socket, callers))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
