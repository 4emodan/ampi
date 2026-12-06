"""Socket activation without systemd: `python sd_activate.py --socket PATH -- CMD...`.

Binds a listening Unix socket at PATH (or, with --inherit-fd N, takes one that is already listening), puts it on fd 3,
sets LISTEN_FDS=1 and LISTEN_PID to this process's pid, and execs CMD. exec keeps the pid, so LISTEN_PID matches the
target. The target must therefore be started by this wrapper directly (no shell in between).
"""

from __future__ import annotations

import argparse
import os
import socket
import sys


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--socket", help="path to bind and listen on")
    p.add_argument("--inherit-fd", type=int, help="a listening socket this process already holds")
    p.add_argument("--mode", default="0660", help="file mode of the socket (octal)")
    p.add_argument("cmd", nargs=argparse.REMAINDER)
    a = p.parse_args()
    cmd = a.cmd[1:] if a.cmd[:1] == ["--"] else a.cmd
    if not cmd or bool(a.socket) == (a.inherit_fd is not None):
        p.error("give CMD and exactly one of --socket and --inherit-fd")

    if a.socket:
        if os.path.exists(a.socket):
            os.unlink(a.socket)
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.bind(a.socket)
        os.chmod(a.socket, int(a.mode, 8))
        sock.listen(16)
        fd = sock.detach()
    else:
        fd = a.inherit_fd
    if fd != 3:
        os.dup2(fd, 3)
        os.close(fd)
    os.set_inheritable(3, True)
    os.environ["LISTEN_FDS"] = "1"
    os.environ["LISTEN_PID"] = str(os.getpid())
    os.execvp(cmd[0], cmd)


if __name__ == "__main__":
    sys.exit(main())
