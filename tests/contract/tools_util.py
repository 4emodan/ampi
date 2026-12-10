"""Helpers of the tools-daemon contract tests (test_tools_*.py): start `ampi-tools serve`, talk to its socket, and run
helper processes that connect from a known pid (the trusted unit's MainPID, a registered claude run and its children).

    d = start_daemon(ct, targets, config='[web]\\nurl = "https://dash.test"\\n')
    d.call({"cmd": "no.such"})                        # from the test process: an unknown, untrusted pid
    trusted = d.trusted_helper()                      # a process the fake systemctl names as the bridge's MainPID
    trusted.call({"cmd": "approvals.pending"})        # sent from that process's pid
    run = d.helper("run")                             # another process, not trusted
    trusted.call({"cmd": "runs.register", "pid": run.pid, "origin": "private"})
    run.call({"cmd": "run", ...}); run.call(req, depth=1)   # from the helper itself / from its child / grandchild ...
"""

from __future__ import annotations

import json
import os
import socket
import stat
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from contract.harness import ContractEnv, Proc, Targets

UNIT = "ct-trusted.service"
BAD_REQUEST = {"ok": False, "error": "bad request"}
NOT_ADMIN = {"ok": False, "error": "only the owner can answer approval requests (Telegram buttons)"}
# What one round of every refusal that today's daemon gives is in the tests themselves (test_tools_*.py).

HELPER_SOURCE = r'''
"""A process that connects to the daemon's socket from its own pid (the test says what to send over stdin)."""
import json, os, socket, subprocess, sys


def ask(path, line):
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(60)
        s.connect(path)
        s.sendall(line)
        raw = b""
        while True:
            part = s.recv(65536)
            if not part:
                break
            raw += part
    return raw.decode("utf-8", "replace")


def relay(path, line, depth):
    """Sends `line` from this process (depth 0) or from a child that is `depth` processes below it."""
    if depth <= 0:
        return ask(path, line)
    out = subprocess.run([sys.executable, __file__, "--once", path, str(depth - 1)], input=line, capture_output=True, timeout=60)
    return out.stdout.decode("utf-8", "replace")


if sys.argv[1] == "--once":
    sys.stdout.write(relay(sys.argv[2], sys.stdin.buffer.readline(), int(sys.argv[3])))
    sys.exit(0)
path = sys.argv[1]
print(json.dumps({"ready": os.getpid()}), flush=True)
for line in sys.stdin:
    cmd = json.loads(line)
    reply = relay(path, json.dumps(cmd["request"]).encode() + b"\n", cmd.get("depth", 0))
    print(json.dumps({"id": cmd["id"], "reply": reply}), flush=True)
'''


def raw_exchange(path: Path | str, payload: bytes, timeout: float = 15.0, half_close: bool = False) -> bytes:
    """Connects, sends `payload` as it is, and reads until the daemon closes. half_close: shut down the sending side after it
    (an EOF for the daemon, as a client that quits mid-line)."""
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(timeout)
        s.connect(str(path))
        s.sendall(payload)
        if half_close:
            s.shutdown(socket.SHUT_WR)
        raw = b""
        try:
            while part := s.recv(65536):
                raw += part
        except (ConnectionResetError, BrokenPipeError):
            pass
        return raw


def call(path: Path | str, request: Any, timeout: float = 15.0) -> dict:
    """One request as today's clients send it (json.dumps defaults, ", " and ": " separators, then a newline); the answer parsed.
    A port must accept any JSON spacing: the framing tests send other forms."""
    raw = raw_exchange(path, json.dumps(request).encode() + b"\n", timeout)
    assert raw.endswith(b"\n") and raw.count(b"\n") == 1, f"not exactly one line: {raw[:200]!r}"
    return json.loads(raw)


def run_ops(*ops: dict, **extra) -> dict:
    """A `run` request: ops are {"op": name, "args": {...}}."""
    return {"cmd": "run", "ops": list(ops), **extra}


@dataclass
class Helper:
    """A process of the test's (see HELPER_SOURCE) that sends requests from its own pid, or from a child of it."""

    proc: Proc
    pid: int
    _next: int = field(default=0)

    def call(self, request: Any, depth: int = 0, timeout: float = 30.0) -> dict | str:
        """Sends `request` from this process (depth 0), from its child (1), grandchild (2) ...; returns the parsed answer."""
        self._next += 1
        n = self._next
        assert self.proc.popen.stdin is not None
        self.proc.popen.stdin.write(json.dumps({"id": n, "request": request, "depth": depth}).encode() + b"\n")
        self.proc.popen.stdin.flush()

        def answered():
            for line in self.proc.stdout_text().splitlines():
                msg = json.loads(line)
                if msg.get("id") == n:
                    return msg
            return None

        msg = self.proc.wait_for(answered, timeout, f"the helper's answer {n}")
        return json.loads(msg["reply"])


@dataclass
class ToolsDaemon:
    ct: ContractEnv
    proc: Proc
    sock: Path
    home: Path
    helpers: list[Helper] = field(default_factory=list)

    def call(self, request: Any, timeout: float = 15.0) -> dict:
        return call(self.sock, request, timeout)

    def helper(self, name: str = "helper") -> Helper:
        """A new process that connects to this daemon from its own pid (not trusted unless set_trusted() says so)."""
        script = self.ct.root / "helper.py"
        if not script.exists():
            script.write_text(HELPER_SOURCE)
        proc = self.ct.start([sys.executable, str(script), str(self.sock)], name, stdin=True)
        ready = proc.wait_for(lambda: next((json.loads(x) for x in proc.stdout_text().splitlines() if x.startswith('{"ready"')), None),
                              10, "the helper to start")
        h = Helper(proc, ready["ready"])
        self.helpers.append(h)
        return h

    def trusted_helper(self, unit: str = UNIT) -> Helper:
        """A helper that the fake systemctl names as the MainPID of the trusted unit (the bridge's)."""
        h = self.helper("trusted")
        self.ct.set_systemctl({unit: h.pid})
        return h

    def reply_count(self) -> int:
        return len(self.proc.stdout_text().splitlines())


def write_config(home: Path, text: str, unit: str = UNIT) -> None:
    """<home>/config.toml: trusted_unit first (a top-level key), then the tables in `text`."""
    (home / "config.toml").write_text(f'trusted_unit = "{unit}"\n{text}', encoding="utf-8")


def start_daemon(ct: ContractEnv, targets: Targets, config: str = "", wrap: list[str] | None = None, unit: str | None = UNIT,
                 stale_socket: bool = False, command: list[str] | None = None, **env_extra: str | None) -> ToolsDaemon:
    """Starts the daemon with its home and socket under ct.root, no credentials, the fake systemctl first on PATH, and the
    Telegram writer socket pointed at a path that does not exist. `wrap`: a command put in front of the daemon's.
    unit=None: no trusted_unit in config.toml (the daemon's default unit then). stale_socket: a file is in the way.
    command: starts this in place of the target's (the deferred tests start a wrapper that fakes Gmail and Todoist)."""
    home = ct.root / "tools-home"
    home.mkdir()
    if unit is None:
        (home / "config.toml").write_text(config, encoding="utf-8")
    else:
        write_config(home, config, unit)
    sock = ct.sock("tools.sock")
    if stale_socket:
        sock.write_text("left behind by a crashed daemon")
    env = ct.env(AMPI_TOOLS_HOME=home, AMPI_TOOLS_SOCKET=sock, TG_WRITER_SOCKET=ct.root / "no-tg-writer.sock",
                 **ct.fake_tool_env, **env_extra)
    proc = ct.start([*(wrap or []), *(command or targets.tools)], "tools", env=env)
    proc.wait_socket(sock, timeout=30)
    return ToolsDaemon(ct, proc, sock, home)


@pytest.fixture
def tools(ct, targets) -> ToolsDaemon:
    """A daemon with an empty config (trusted_unit = UNIT only)."""
    return start_daemon(ct, targets)


def inet_connections(pid: int) -> list[str]:
    """The TCP/UDP sockets of a process that are not listening, as "proto local remote state" (empty: it reached nobody).
    Read from /proc, so it needs no cooperation from the process."""
    inodes = set()
    for fd in os.listdir(f"/proc/{pid}/fd"):
        try:
            target = os.readlink(f"/proc/{pid}/fd/{fd}")
        except OSError:
            continue
        if target.startswith("socket:["):
            inodes.add(target[8:-1])
    rows = []
    for proto in ("tcp", "tcp6", "udp", "udp6"):
        try:
            lines = Path(f"/proc/{pid}/net/{proto}").read_text().splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            f = line.split()
            if f[9] in inodes and not (proto.startswith("tcp") and f[3] == "0A"):
                rows.append(f"{proto} {f[1]} {f[2]} {f[3]}")
    return rows


def mode_of(path: Path | str) -> int:
    return stat.S_IMODE(Path(path).stat().st_mode)


def pending(d: ToolsDaemon, trusted: Helper) -> list[dict]:
    """The approvals the bridge has not yet shown (approvals.pending, from the trusted pid)."""
    reply = trusted.call({"cmd": "approvals.pending"})
    assert reply["ok"] is True, reply
    return reply["items"]
