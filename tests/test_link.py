"""The link between the tools front and the executor (src/ampi_tools/link.py): frames, bodies and the size rule, answers,
cancelling, a failing write, malformed frames, and the executor's end taking its socketpair from fd 0."""
import asyncio
import json
import logging
import os
import socket
import subprocess
import sys
import tempfile

import pytest

from ampi_tools import link
from ampi_tools.executor import Busy, Executor, ExecutorCrash
from ampi_tools.ops import Policy, Services, ToolError


def go(coro):
    return asyncio.run(coro)


# --- frames ---------------------------------------------------------------------------------------------------------

def reader_of(data: bytes) -> asyncio.StreamReader:
    r = asyncio.StreamReader(limit=link.LIMIT)
    r.feed_data(data)
    r.feed_eof()
    return r


def read_one(data: bytes):
    async def main():
        return await link.read_frame(reader_of(data))
    return go(main())


def test_frames_with_and_without_a_body():
    plain = link.encode({"id": 1, "call": "now", "args": {"a": "é"}})
    assert plain.endswith(b"\n") and plain.count(b"\n") == 1
    assert read_one(plain) == {"id": 1, "call": "now", "args": {"a": "é"}}
    framed = link.encode({"re": 1, "ok": True, "body": b"raw\nbytes"})
    head, _, rest = framed.partition(b"\n")
    assert json.loads(head) == {"re": 1, "ok": True, "body": 9} and rest == b"raw\nbytes"
    assert read_one(framed) == {"re": 1, "ok": True, "body": b"raw\nbytes"}


def test_large_arguments_results_and_a_raw_request_go_in_the_body_not_the_header():
    big = "Привет, мир " * 40_000  # (480 000 characters, about 900 KB as UTF-8)
    line, body = link.encode_parts({"id": 3, "call": "finalize", "args": {"job": 1, "ops": big}})
    assert len(line) < 200 and body is not None and json.loads(line)["in_body"] == "args"
    assert read_one(line + body) == {"id": 3, "call": "finalize", "args": {"job": 1, "ops": big}}
    line, body = link.encode_parts({"re": 3, "ok": True, "result": {"ops": big}})
    assert json.loads(line)["in_body"] == "result" and read_one(line + body)["result"] == {"ops": big}
    # what counts is bytes: just under INLINE characters of emoji are four times that, more than a header may have
    emoji = "😀" * (link.INLINE - 20)
    line, body = link.encode_parts({"re": 3, "ok": True, "result": {"text": emoji}})
    assert json.loads(line)["in_body"] == "result" and read_one(line + body)["result"] == {"text": emoji}
    # the request line of `validate` is the body as it is (no second encoding), and comes back as the argument
    raw = ('{"cmd": "run", "ops": "' + big + '"}').encode("utf-8")
    line, body = link.encode_parts({"id": 4, "call": "validate", "args": {"job": 9}, "raw": "line", "body": raw})
    assert body == raw and json.loads(line)["raw"] == "line"
    assert read_one(line + body) == {"id": 4, "call": "validate", "args": {"job": 9, "line": raw}}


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


def test_a_frame_that_is_too_big_fails_that_call_and_never_the_link(monkeypatch):
    monkeypatch.setattr(link, "MAX_FRAME", 1_000_000)
    big = "я" * 600_000  # 1.2 MB as UTF-8

    async def handler(name, args):
        if name == "big_answer":
            return {"text": big}
        return {"echo": len(args.get("text", ""))}

    async def main():
        front, back = await pair()(None, handler)
        with pytest.raises(ToolError, match="too much for the link"):
            await front.call("anything", text=big)  # (the request: nothing was sent)
        with pytest.raises(ToolError, match="too much for the link"):
            await front.call("big_answer")  # (the answer: an error answer instead)
        assert await front.call("any", text="small") == {"echo": 5}  # the link is as it was
        assert not front.closed.is_set() and not back.closed.is_set()

    go(main())


def test_a_request_line_of_the_largest_size_gets_through():
    """32 MB of Cyrillic (what the daemon's socket takes in one line) crosses the link as one body. The executor refuses
    it for what it is, as a ToolError that is the request's own answer: the link is not touched."""
    from ampi_tools.server import MAX_REQUEST
    content = "я" * ((MAX_REQUEST - 200) // 2)
    line = json.dumps({"cmd": "run", "ops": [{"op": "todoist.add", "args": {"content": content}}]},
                      ensure_ascii=False).encode("utf-8")
    assert len(line) <= MAX_REQUEST and len(line) > 30_000_000
    x = Executor(Services(), Policy())

    async def main():
        front, back = await pair()(None, link.executor_handler(x))
        proxy = link.ExecutorProxy(front)
        with pytest.raises(ToolError) as e:
            await proxy.validate(1, line=line)
        assert "link" not in str(e.value)
        ok = await proxy.validate(2, line=b'{"cmd": "run", "ops": [{"op": "todoist.add", "args": {"content": "x"}}]}')
        assert ok["job"] == 2 and not front.closed.is_set()

    go(main())


def test_answers_errors_and_kinds():
    async def handler(name, args):
        if name == "tool":
            raise ToolError("no way")
        if name == "busy":
            raise Busy("later")
        if name == "crash":
            raise KeyError("x")
        return {"echo": args}

    async def main():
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

    go(main())


# --- cancelling -----------------------------------------------------------------------------------------------------

def test_a_cancelled_call_waits_until_the_other_end_has_stopped():
    seen = {}

    async def handler(name, args):
        seen["started"] = True
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            await asyncio.sleep(0.2)  # (cleaning up takes a while)
            seen["cleaned"] = True
            raise

    async def main():
        front, back = await pair()(None, handler)
        task = asyncio.create_task(front.call("slow"))
        await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)
        assert seen == {"started": True, "cleaned": True}  # (no sleep: the cancelled call came back only when it had stopped)

    go(main())


def test_a_cancelled_call_is_released_when_the_link_closes_without_an_answer():
    async def main():
        a, b = socket.socketpair()
        b.setblocking(False)
        ra, wa = await asyncio.open_unix_connection(sock=a, limit=link.LIMIT)
        front = link.Link(ra, wa)
        front.start()
        task = asyncio.create_task(front.call("slow"))
        await asyncio.sleep(0.1)
        task.cancel()
        await asyncio.sleep(0.3)
        assert not task.done()  # (the other end never says it has stopped)
        b.close()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 5)

    go(main())


def test_the_call_is_queued_before_the_first_await():
    """R4's order: what is called first is sent first, and a call has put its frame on the queue before it first waits."""
    order = []

    async def handler(name, args):
        order.append(name)
        return {}

    async def main():
        front, back = await pair()(None, handler)
        queued = []
        original = front._out.put_nowait
        front._out.put_nowait = lambda parts: (queued.append(json.loads(parts[0])["call"]), original(parts))[1]
        t1 = asyncio.ensure_future(front.call("one"))
        await asyncio.sleep(0)  # (one step of the loop: the task runs to its first wait)
        after_first_step = list(queued)
        t2 = asyncio.ensure_future(front.call("two"))
        t3 = asyncio.ensure_future(front.call("three"))
        await asyncio.gather(t1, t2, t3)
        assert after_first_step == ["one"]  # (queued with nothing awaited before it)
        assert queued == ["one", "two", "three"] and order == ["one", "two", "three"]

    go(main())


# --- a write that fails ---------------------------------------------------------------------------------------------

def test_an_answer_that_has_arrived_is_not_lost_when_a_write_fails():
    async def main():
        a, b = socket.socketpair()
        ra, wa = await asyncio.open_unix_connection(sock=a, limit=link.LIMIT)
        front = link.Link(ra, wa)
        front.start()
        loop = asyncio.get_running_loop()
        b.setblocking(False)
        first = asyncio.create_task(front.call("one"))
        await asyncio.sleep(0.05)
        await loop.sock_recv(b, 4096)

        async def broken(*_):
            raise BrokenPipeError("the other end stopped listening")

        wa.drain = broken  # the next write fails (a unix socket whose peer stopped listening ends the reading too)
        second = asyncio.create_task(front.call("two"))
        for _ in range(100):
            if front.write_failed:
                break
            await asyncio.sleep(0.02)
        assert front.write_failed and not front.closed.is_set()  # (writing stopped; reading goes on)
        with pytest.raises(link.LinkClosed):
            await front.call("three")  # (no new call after a failed write)
        await loop.sock_sendall(b, b'{"re":1,"ok":true,"result":{"v":1}}\n')  # the answer that was on its way
        b.close()
        assert await asyncio.wait_for(first, 5) == {"v": 1}  # handled before the calls still waiting fail
        with pytest.raises(link.LinkClosed):
            await asyncio.wait_for(second, 5)
        assert front.closed.is_set()

    go(main())


# --- frames that aren't frames --------------------------------------------------------------------------------------

@pytest.mark.parametrize("data, reason", [
    (b"secret-marker is not json\n", "not JSON"),
    (b'["secret-marker"]\n', "not an object"),
    (b'{"re": "secret-marker", "ok": true}\n', "not a number"),
    (b'{"id": 1, "call": 5}\n', "not valid"),
    (b'{"cancel": ["secret-marker"]}\n', "not a number"),
    (b'{"surprise": "secret-marker"}\n', "no known kind"),
    (b'{"re": 1, "ok": true, "body": -3}\n', "length"),
    (b'{"re": 1, "ok": true, "body": 2, "in_body": "result"}\nxx', "not JSON"),
    (b"a" * (link.HEADER_MAX + 10), "too long"),
])
def test_a_malformed_frame_is_logged_without_its_content_and_closes_the_link(caplog, data, reason):
    async def main():
        a, b = socket.socketpair()
        b.setblocking(False)
        ra, wa = await asyncio.open_unix_connection(sock=a, limit=link.LIMIT)
        front = link.Link(ra, wa)
        front.start()
        await asyncio.get_running_loop().sock_sendall(b, data)
        await asyncio.wait_for(front.closed.wait(), 5)
        b.close()

    with caplog.at_level(logging.WARNING, logger="ampi-tools"):
        go(main())
    assert "malformed frame" in caplog.text and reason in caplog.text and "secret-marker" not in caplog.text


# --- the executor's end ---------------------------------------------------------------------------------------------

CHILD = r"""
import os, stat, sys
from ampi_tools import link
sock = link.take_link_socket()
fd = sock.fileno()
print(os.get_inheritable(fd), os.readlink("/proc/self/fd/0"), stat.S_ISSOCK(os.fstat(fd).st_mode))
"""
REFUSED = "from ampi_tools import link; link.take_link_socket()"


def child(code, stdin):
    return subprocess.run([sys.executable, "-c", code], stdin=stdin, capture_output=True, text=True, timeout=60)


def test_the_executor_moves_its_socketpair_off_fd_0_and_closes_it_on_exec():
    mine, theirs = socket.socketpair()
    out = child(CHILD, theirs.fileno())
    theirs.close()
    mine.close()
    assert out.returncode == 0, out.stderr
    inheritable, zero, is_socket = out.stdout.split()
    assert (inheritable, zero, is_socket) == ("False", "/dev/null", "True")


def test_the_executor_refuses_to_run_without_a_socketpair():
    out = child(REFUSED, subprocess.DEVNULL)
    assert out.returncode != 0 and "socketpair" in out.stderr
    pipe = subprocess.run([sys.executable, "-c", REFUSED], input="", capture_output=True, text=True, timeout=60)
    assert pipe.returncode != 0 and "socketpair" in pipe.stderr


def test_the_executor_refuses_every_socket_that_is_not_an_unnamed_connected_stream_pair():
    refused = []
    with tempfile.TemporaryDirectory() as tmp:
        path = os.path.join(tmp, "named.sock")
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(path)
        srv.listen()
        cli = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        cli.connect(path)
        conn, _ = srv.accept()
        dgram_a, dgram_b = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
        lonely = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        tcp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        tcp.bind(("127.0.0.1", 0))
        tcp.listen()
        tcp_cli = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        tcp_cli.connect(tcp.getsockname())
        cases = {"the connecting end of a named socket": cli, "the accepted end of a named socket": conn,
                 "a datagram pair": dgram_a, "a socket with no peer": lonely, "a listening socket": srv,
                 "a TCP connection": tcp_cli}
        for what, sock in cases.items():
            out = child(REFUSED, sock.fileno())
            if out.returncode == 0 or "socketpair" not in out.stderr:
                refused.append((what, out.returncode, out.stderr[-200:]))
        for s in (srv, cli, conn, dgram_a, dgram_b, lonely, tcp, tcp_cli):
            s.close()
    assert refused == []
