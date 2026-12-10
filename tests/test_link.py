"""The link between the tools front and the executor (src/ampi_tools/link.py): frames, answers, cancelling, the
executor's end taking its socketpair from fd 0."""
import asyncio
import json
import socket
import subprocess
import sys

import pytest

from ampi_tools import link
from ampi_tools.executor import Busy, ExecutorCrash
from ampi_tools.ops import ToolError


def test_frames_with_and_without_a_body():
    plain = link.encode({"id": 1, "call": "now", "args": {"a": "é"}})
    assert plain.endswith(b"\n") and plain.count(b"\n") == 1 and b"\\u00e9" in plain
    framed = link.encode({"re": 1, "ok": True, "body": b"raw\nbytes"})
    head, _, rest = framed.partition(b"\n")
    assert json.loads(head) == {"re": 1, "ok": True, "body": 9} and rest == b"raw\nbytes"


def pair():
    async def build(handler_a, handler_b):
        a, b = socket.socketpair()
        ra, wa = await asyncio.open_unix_connection(sock=a, limit=link.LIMIT)
        rb, wb = await asyncio.open_unix_connection(sock=b, limit=link.LIMIT)
        one, two = link.Link(ra, wa, handler_a), link.Link(rb, wb, handler_b)
        one.start()
        two.start()
        return one, two
    return build


def test_answers_errors_and_kinds():
    async def handler(name, args):
        if name == "tool":
            raise ToolError("no way")
        if name == "busy":
            raise Busy("later")
        if name == "crash":
            raise KeyError("x")
        return {"echo": args}

    async def go():
        front, back = await pair()(None, handler)
        assert await front.call("any", a=1) == {"echo": {"a": 1}}
        with pytest.raises(ToolError, match="no way"):
            await front.call("tool")
        with pytest.raises(Busy, match="later"):
            await front.call("busy")
        with pytest.raises(ExecutorCrash, match="KeyError"):
            await front.call("crash")
        # closed: a call fails with LinkClosed, never an error value
        await back.aclose()
        await asyncio.sleep(0.05)
        with pytest.raises(link.LinkClosed):
            await front.call("any")

    asyncio.run(go())


def test_a_cancelled_call_is_cancelled_at_the_other_end():
    seen = {}

    async def handler(name, args):
        seen["started"] = True
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            seen["cancelled"] = True
            raise

    async def go():
        front, back = await pair()(None, handler)
        task = asyncio.create_task(front.call("slow"))
        await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.1)
        assert seen == {"started": True, "cancelled": True}

    asyncio.run(go())


def test_the_call_is_queued_before_the_first_await():
    """R4's order: what is called first is sent first (Link.call puts its frame on the queue at once)."""
    async def handler(name, args):
        return {}

    async def go():
        front, back = await pair()(None, handler)
        c1 = front.call("one")
        c2 = front.call("two")  # (nothing awaited yet: the coroutines haven't started)
        t1, t2 = asyncio.ensure_future(c1), asyncio.ensure_future(c2)
        await asyncio.gather(t1, t2)
        assert front._next == 2

    asyncio.run(go())


CHILD = r"""
import os, stat, sys
from ampi_tools import link
sock = link.take_link_socket()
fd = sock.fileno()
print(os.get_inheritable(fd), os.readlink("/proc/self/fd/0"), stat.S_ISSOCK(os.fstat(fd).st_mode))
"""


def test_the_executor_moves_its_socketpair_off_fd_0_and_closes_it_on_exec():
    mine, theirs = socket.socketpair()
    out = subprocess.run([sys.executable, "-c", CHILD], stdin=theirs.fileno(), capture_output=True, text=True, timeout=60)
    theirs.close()
    mine.close()
    assert out.returncode == 0, out.stderr
    inheritable, zero, is_socket = out.stdout.split()
    assert (inheritable, zero, is_socket) == ("False", "/dev/null", "True")


def test_the_executor_refuses_to_run_without_a_socketpair():
    out = subprocess.run([sys.executable, "-c", "from ampi_tools import link; link.take_link_socket()"],
                         stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
    assert out.returncode != 0 and "socketpair" in out.stderr
    pipe = subprocess.run([sys.executable, "-c", "from ampi_tools import link; link.take_link_socket()"],
                          input="", capture_output=True, text=True, timeout=60)
    assert pipe.returncode != 0 and "socketpair" in pipe.stderr
