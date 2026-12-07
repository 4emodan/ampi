#!/usr/bin/env python3
"""Memory of the Rust dashboard under a hostile reply (docs/rust/stage1b-dashboard.md, P18). On Linux or WSL:

    scripts/rust-memory.py BINARY [--bytes N] [--item JSON] [--clients 12] [--limit 96M|none] [--page /log]

A fake tools daemon answers every `hub.activity` with a reply of N bytes made of many tiny items (the
field the busiest page, the log, parses), the dashboard is started the way systemd starts it (a socket on
fd 3), and CLIENTS concurrent requests are made. Inside `systemd-run --user --scope -p MemoryMax=LIMIT`
when that works, else plain. Prints the idle RSS and the peak (VmHWM) of the dashboard process.
"""
import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time

HOST = "ampi.test"
URL = "https://ampi.test"
SESSION = "Aa1_-" * 8 + "Aa1"


def status_kb(pid: int, field: str) -> int:
    try:
        for line in open(f"/proc/{pid}/status"):
            if line.startswith(field + ":"):
                return int(line.split()[1])
    except OSError:
        pass
    return -1


def reply_bytes(size: int, item: str) -> bytes:
    head, tail = b'{"ok":true,"watchers":[', b'],"chat":[],"changes":[],"pending":[]}\n'
    body = (item + ",").encode()
    n = max(0, (size - len(head) - len(tail) - len(body)) // len(body))
    return head + body * n + item.encode() + tail


def daemon(path: str, big: bytes, stop: threading.Event) -> None:
    srv = socket.socket(socket.AF_UNIX)
    srv.bind(path)
    srv.listen(64)
    srv.settimeout(0.2)
    small = b'{"ok":true,"watchers":[]}\n'

    def serve(c: socket.socket) -> None:
        with c:
            buf = b""
            while b"\n" not in buf:
                d = c.recv(65536)
                if not d:
                    return
                buf += d
            cmd = json.loads(buf)["cmd"]
            try:
                c.sendall(big if cmd == "hub.activity" else small)
            except OSError:
                pass

    while not stop.is_set():
        try:
            c, _ = srv.accept()
        except OSError:
            continue
        threading.Thread(target=serve, args=(c,), daemon=True).start()


def get(path: str, target: str) -> int:
    s = socket.socket(socket.AF_UNIX)
    s.settimeout(90)
    s.connect(path)
    s.sendall(f"GET {target} HTTP/1.1\r\nHost: {HOST}\r\nCookie: __Host-ampi={SESSION}\r\nConnection: close\r\n\r\n".encode())
    data = b""
    while d := s.recv(65536):
        data += d
    s.close()
    return int(data.split(b" ", 2)[1]) if data else 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("binary")
    ap.add_argument("--bytes", type=int, default=4 * 1024 * 1024)
    ap.add_argument("--item", default='{"id":1}')
    ap.add_argument("--clients", type=int, default=12)
    ap.add_argument("--limit", default="96M")
    ap.add_argument("--page", default="/log")
    a = ap.parse_args()

    tmp = tempfile.mkdtemp(prefix="ampi-mem-")
    tools, dash_path = f"{tmp}/tools.sock", f"{tmp}/dash.sock"
    big = reply_bytes(a.bytes, a.item)
    stop = threading.Event()
    threading.Thread(target=daemon, args=(tools, big, stop), daemon=True).start()
    listener = socket.socket(socket.AF_UNIX)
    listener.bind(dash_path)
    listener.listen(64)

    def child_setup() -> None:
        os.dup2(listener.fileno(), 3)
        os.set_inheritable(3, True)

    run = ["bash", "-c", 'LISTEN_PID=$$ LISTEN_FDS=1 exec "$0"', a.binary]
    env = {**os.environ, "AMPI_DASH_URL": URL, "AMPI_TOOLS_SOCKET": tools}
    scoped = False
    if a.limit != "none" and shutil.which("systemd-run"):
        probe = subprocess.run(["systemd-run", "--user", "--scope", "-q", "-p", "MemoryMax=" + a.limit, "true"], capture_output=True)
        scoped = probe.returncode == 0
    cmd = ["systemd-run", "--user", "--scope", "-q", "-p", "MemoryMax=" + a.limit, *run] if scoped else run
    proc = subprocess.Popen(cmd, env=env, preexec_fn=child_setup, pass_fds=(3,))
    try:
        time.sleep(0.5)
        pid = proc.pid
        # a small read first, so the idle number is of a dashboard that has served
        assert get(dash_path, "/setup") in (200, 502, 503), "the dashboard does not answer"
        time.sleep(0.3)
        idle, idle_hwm = status_kb(pid, "VmRSS"), status_kb(pid, "VmHWM")
        codes: list[int] = []
        lock = threading.Lock()

        def one() -> None:
            try:
                c = get(dash_path, a.page)
            except OSError:
                c = 0  # (no answer in a minute)
            with lock:
                codes.append(c)

        ts = [threading.Thread(target=one) for _ in range(a.clients)]
        t0 = time.time()
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        took = time.time() - t0
        alive = proc.poll() is None
        peak, rss = status_kb(pid, "VmHWM"), status_kb(pid, "VmRSS")
        print(json.dumps({
            "reply_bytes": len(big), "item": a.item, "clients": a.clients, "page": a.page,
            "cgroup_limit": a.limit if scoped else None, "survived": alive,
            "statuses": sorted(codes), "seconds": round(took, 2),
            "idle_rss_mb": round(idle / 1024, 1), "idle_hwm_mb": round(idle_hwm / 1024, 1),
            "peak_hwm_mb": round(peak / 1024, 1), "after_rss_mb": round(rss / 1024, 1),
        }))
        return 0 if alive else 1
    finally:
        proc.terminate()
        stop.set()
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
