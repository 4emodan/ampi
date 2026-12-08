"""A stand-in for what a claude run does with the `watchers` command: sends requests to the bridge's watchers socket.

Run by fake claude's script mode as {"run": [python, this_file, PLAN]} so it is a child process of the run (the bridge decides who
calls from the process tree). PLAN is a JSON file: {"roles": {ROLE: [STEP, ...]}}, STEP = {"send": OBJECT_OR_STRING, "depth": N}.
It picks its ROLE from what it descends from, so one script serves every kind of run:

    social      AMPI_ORIGIN is forwarded:social
    forwarded   AMPI_ORIGIN starts with forwarded:
    group       AMPI_ORIGIN starts with group:
    watcher     AMPI_ORIGIN starts with watcher:
    builder     no origin, and the run's claude was started with `--model opus` (only the watcher builder is)
    private     no origin, any other model

Each STEP is sent from a process N forks below this one (a chain of N processes, each the child of the one before), so the
caller is a deep descendant of the run. Prints {"role": ROLE, "replies": [REPLY, ...]} on one line; a reply is the parsed JSON
line the socket answered, or {"error": "..."} if there was none.
"""

import json
import os
import socket
import sys
import time


def role() -> str:
    origin = os.environ.get("AMPI_ORIGIN")
    if origin == "forwarded:social":
        return "social"
    if origin:
        return origin.split(":", 1)[0]
    try:
        with open(f"/proc/{os.getppid()}/cmdline", "rb") as f:
            argv = f.read().split(b"\0")
    except OSError:
        return "private"
    return "builder" if b"--model" in argv and argv[argv.index(b"--model") + 1] == b"opus" else "private"


def ask(sent) -> dict:
    path = os.environ["AMPI_WATCHERS_SOCKET"]
    try:
        with socket.socket(socket.AF_UNIX) as s:
            s.settimeout(120)
            s.connect(path)
            s.sendall((sent if isinstance(sent, str) else json.dumps(sent)).encode() + b"\n")
            raw = b""
            while not raw.endswith(b"\n"):
                part = s.recv(65536)
                if not part:
                    break
                raw += part
        if not raw.strip():
            return {"error": "no reply"}
        return json.loads(raw)
    except (OSError, ValueError) as e:
        return {"error": f"{type(e).__name__}: {e}"}


def ask_at_depth(sent, depth: int) -> dict:
    """The answer to `sent`, asked by a process `depth` generations below this one."""
    if depth <= 0:
        return ask(sent)
    r, w = os.pipe()
    pid = os.fork()
    if pid == 0:
        os.close(r)
        code = 0
        try:
            reply = ask_at_depth(sent, depth - 1)
            os.write(w, json.dumps(reply).encode())
        except BaseException:  # noqa: BLE001
            code = 1
        os._exit(code)
    os.close(w)
    raw = b""
    while True:
        part = os.read(r, 65536)
        if not part:
            break
        raw += part
    os.close(r)
    os.waitpid(pid, 0)
    return json.loads(raw) if raw else {"error": "no answer from the child"}


def main() -> None:
    with open(sys.argv[1], encoding="utf-8") as f:
        plan = json.load(f)
    me = role()
    replies = []
    for step in plan.get("roles", {}).get(me, []):
        reply = ask_at_depth(step["send"], int(step.get("depth", 0)))
        for _ in range(120 if step.get("retry_while") else 0):  # (asks again, after half a second, while the answer starts so)
            if not str(reply.get("text", "")).startswith(step["retry_while"]):
                break
            time.sleep(0.5)
            reply = ask_at_depth(step["send"], int(step.get("depth", 0)))
        replies.append(reply)
    print(json.dumps({"role": me, "replies": replies}))


if __name__ == "__main__":
    main()
