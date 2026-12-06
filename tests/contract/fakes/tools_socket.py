"""A fake ampi-tools daemon socket: one JSON line in, one line out, close (the daemon's framing).

Records every request with the peer's pid, uid and gid (SO_PEERCRED) and answers from a table the test sets. Used where
a process under test is only a client of the daemon (the bridge, the dashboard).

    sock = ToolsSocket(path).start()
    sock.on("runs.register", {"ok": True})
    sock.on("web.login", lambda req, peer: {"ok": True, "data": {"session": "s"}})
    sock.on("hub.state", CLOSE)                      # hangs up without answering
    req = sock.wait_request("runs.register")         # req.request, req.pid, req.uid
"""

from __future__ import annotations

import json
import os
import socket
import socketserver
import struct
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

CLOSE = object()  # a reply: close the connection without answering
HANG = object()  # a reply: say nothing and keep the connection open until the client leaves or the fake stops
MAX_LINE = 4 * 1024 * 1024


@dataclass
class Seen:
    """One connection the fake served."""

    request: Any  # the parsed JSON (None when the line was not JSON)
    raw: bytes  # the line as received, without the newline
    pid: int | None
    uid: int | None
    gid: int | None
    at: float = field(default_factory=time.monotonic)

    @property
    def cmd(self) -> str | None:
        return self.request.get("cmd") if isinstance(self.request, dict) else None


class ToolsSocket:
    def __init__(self, path: Path | str):
        self.path = str(path)
        self.default: Any = {"ok": True}
        self.handlers: dict[str, Any] = {}
        self.requests: list[Seen] = []
        self.cv = threading.Condition()
        self.closing = threading.Event()
        self._server: socketserver.ThreadingUnixStreamServer | None = None
        self._thread: threading.Thread | None = None

    def start(self) -> "ToolsSocket":
        fake = self

        class Handler(socketserver.StreamRequestHandler):
            def handle(self) -> None:
                fake._serve(self.request)

        class Server(socketserver.ThreadingUnixStreamServer):
            daemon_threads = True

            def handle_error(self, request, client_address):
                pass

        if os.path.exists(self.path):
            os.unlink(self.path)
        self._server = Server(self.path, Handler)
        self._thread = threading.Thread(target=self._server.serve_forever, name="fake-tools-socket", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self.closing.set()
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
        if self._thread is not None:
            self._thread.join(5)

    # --- what a test sets up --------------------------------------------------------------------------------

    def on(self, cmd: str, reply: Any) -> None:
        """Answer requests with this "cmd": a dict, a callable(request, seen) -> dict, CLOSE or HANG."""
        self.handlers[cmd] = reply

    # --- what a test reads ----------------------------------------------------------------------------------

    def seen(self, cmd: str | None = None) -> list[Seen]:
        with self.cv:
            return [s for s in self.requests if cmd is None or s.cmd == cmd]

    def wait_request(self, cmd: str | None = None, where: Callable[[Seen], bool] | None = None, nth: int = 1,
                     timeout: float = 10.0) -> Seen:
        deadline = time.monotonic() + timeout

        def found() -> Seen | None:
            hits = [s for s in self.requests if (cmd is None or s.cmd == cmd) and (where is None or where(s))]
            return hits[nth - 1] if len(hits) >= nth else None

        with self.cv:
            while (hit := found()) is None:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise AssertionError(f"the fake tools socket never got request {nth} of {cmd} "
                                         f"(saw {[s.cmd for s in self.requests]})")
                self.cv.wait(left)
            return hit

    # --- serving --------------------------------------------------------------------------------------------

    def _serve(self, conn: socket.socket) -> None:
        pid = uid = gid = None
        if hasattr(socket, "SO_PEERCRED"):
            pid, uid, gid = struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))
        conn.settimeout(30)
        raw = b""
        try:
            while b"\n" not in raw and len(raw) <= MAX_LINE:
                part = conn.recv(65536)
                if not part:
                    break
                raw += part
        except OSError:
            pass
        line = raw.split(b"\n", 1)[0]
        try:
            request = json.loads(line)
        except ValueError:
            request = None
        seen = Seen(request, line, pid, uid, gid)
        with self.cv:
            self.requests.append(seen)
            self.cv.notify_all()
        reply = self.handlers.get(seen.cmd, self.default) if seen.cmd is not None else self.default
        if callable(reply):
            reply = reply(request, seen)
        try:
            if reply is HANG:
                conn.settimeout(0.2)
                while not self.closing.is_set():
                    try:
                        if not conn.recv(1):
                            break
                    except socket.timeout:
                        pass
            elif reply is not CLOSE:
                conn.sendall(json.dumps(reply).encode() + b"\n")
        except OSError:
            pass
