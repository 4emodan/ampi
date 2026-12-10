"""The link between the rules (the front) and the integrations (the executor), when they are two processes.

One socketpair, both directions, frames of one JSON header line and then, when the header has `"body": N`, N raw
bytes. A call is `{"id": n, "call": name, "args": {...}}`; its answer `{"re": n, "ok": true, "result": {...}}` or
`{"re": n, "ok": false, "kind": "tool" | "busy" | "crash", "error": text}`; `{"cancel": n}` cancels a call the other
side is still serving. The executor's first message is `{"hello": {...}}` (see `Executor.hello`).

Nothing here decides anything: it carries calls and answers. A closed link is the end of the front (exit 1) once the
answers that had already arrived were handled; it is never turned into an error value for a rule to read.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import socket
import stat
from typing import Any, Awaitable, Callable

from .executor import CALLS, Busy, Executor, ExecutorCrash
from .ops import ToolError

log = logging.getLogger("ampi-tools")

MAX_FRAME = 64 * 1024 * 1024
LIMIT = MAX_FRAME + 4096  # (the stream reader's line limit: a frame is a header line, which may carry a whole upload)
FRONT_CALLS = frozenset({"allowed", "asked"})  # what the executor may ask the front


class LinkClosed(Exception):
    """The other side went away."""


def encode(msg: dict) -> bytes:
    body = msg.get("body")
    head = {k: v for k, v in msg.items() if k != "body"}
    if body is not None:
        head["body"] = len(body)
    line = json.dumps(head, separators=(",", ":"), ensure_ascii=True).encode("ascii") + b"\n"
    return line + (bytes(body) if body is not None else b"")


async def read_frame(reader: asyncio.StreamReader) -> dict | None:
    line = await reader.readline()
    if not line:
        return None
    if not line.endswith(b"\n"):
        raise LinkClosed("the link closed in the middle of a frame")
    msg = json.loads(line)
    if not isinstance(msg, dict):
        raise ToolError("bad frame")
    n = msg.get("body")
    if n is not None:
        if not isinstance(n, int) or isinstance(n, bool) or not 0 <= n <= MAX_FRAME:
            raise ToolError("bad frame")
        msg["body"] = await reader.readexactly(n)
    return msg


class Link:
    """Both ends are the same: each can call the other and serve its calls (`handler(name, args)` -> a dict)."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                 handler: Callable[[str, dict], Awaitable[dict]] | None = None):
        self.reader, self.writer, self.handler = reader, writer, handler
        self._out: asyncio.Queue[bytes | None] = asyncio.Queue()
        self._pending: dict[int, asyncio.Future] = {}
        self._serving: dict[int, asyncio.Task] = {}
        self._next = 0
        self.closed = asyncio.Event()
        self._tasks: list[asyncio.Task] = []
        self.hello: dict | None = None

    def start(self) -> None:
        # (The reader and the writer are two tasks: a slow peer never stops the reading, nor the other way round.)
        self._tasks = [asyncio.create_task(self._write_loop()), asyncio.create_task(self._read_loop())]

    async def _write_loop(self) -> None:
        try:
            while True:
                frame = await self._out.get()
                if frame is None:
                    break
                self.writer.write(frame)
                await self.writer.drain()
        except (ConnectionError, OSError):
            pass
        finally:
            self._close()

    async def _read_loop(self) -> None:
        try:
            while True:
                msg = await read_frame(self.reader)
                if msg is None:
                    break
                self._dispatch(msg)
        except (ConnectionError, OSError, LinkClosed, asyncio.IncompleteReadError, ValueError):
            pass
        finally:
            self._close()

    def _close(self) -> None:
        if self.closed.is_set():
            return
        self.closed.set()
        self._out.put_nowait(None)
        for fut in self._pending.values():
            if not fut.done():
                fut.set_exception(LinkClosed("the link to the other side closed"))
        self._pending.clear()
        for task in list(self._serving.values()):
            task.cancel()
        try:
            self.writer.close()
        except Exception:  # noqa: BLE001
            pass

    def _dispatch(self, msg: dict) -> None:
        if "re" in msg:
            fut = self._pending.pop(msg["re"], None)
            if fut is None or fut.done():
                return  # (cancelled meanwhile)
            if msg.get("ok"):
                fut.set_result(msg.get("result") or {})
            else:
                kind, text = msg.get("kind"), str(msg.get("error") or "")
                fut.set_exception(Busy(text) if kind == "busy" else ToolError(text) if kind == "tool"
                                  else ExecutorCrash(text))
        elif "cancel" in msg:
            task = self._serving.get(msg["cancel"])
            if task is not None:
                task.cancel()
        elif "call" in msg and "id" in msg:
            self._serving[msg["id"]] = asyncio.create_task(self._serve_one(msg))

    async def _serve_one(self, msg: dict) -> None:
        n = msg["id"]
        try:
            try:
                if self.handler is None:
                    raise ToolError("no such call")
                result = await self.handler(str(msg["call"]), msg.get("args") or {})
                self.send({"re": n, "ok": True, "result": result})
            except asyncio.CancelledError:
                raise
            except Busy as e:
                self.send({"re": n, "ok": False, "kind": "busy", "error": str(e)})
            except ToolError as e:
                self.send({"re": n, "ok": False, "kind": "tool", "error": str(e)})
            except Exception as e:  # noqa: BLE001
                log.exception("call %s crashed", msg.get("call"))
                self.send({"re": n, "ok": False, "kind": "crash", "error": f"{type(e).__name__}: {e}"})
        except asyncio.CancelledError:
            pass
        finally:
            self._serving.pop(n, None)

    def send(self, msg: dict) -> None:
        """Queued at once, with nothing awaited: the order of the calls is the order of the sends."""
        if not self.closed.is_set():
            self._out.put_nowait(encode(msg))

    async def call(self, name: str, /, **args: Any) -> dict:
        if self.closed.is_set():
            raise LinkClosed("the link to the other side closed")
        self._next += 1
        n = self._next
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[n] = fut
        self.send({"id": n, "call": name, "args": args})  # (before the first await: R4's order holds)
        try:
            return await fut
        except asyncio.CancelledError:
            self._pending.pop(n, None)
            self.send({"cancel": n})
            raise

    async def aclose(self) -> None:
        self._close()
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)


class Proxy:
    """`self.x` of the front: the executor's calls, by name, over the link (positional arguments by their names)."""

    def __init__(self, link: Link, names: frozenset[str], cls: type):
        self._link, self._names, self._cls = link, names, cls

    def __getattr__(self, name: str) -> Callable[..., Awaitable[dict]]:
        if name not in self._names:
            raise AttributeError(name)
        sig = inspect.signature(getattr(self._cls, name))
        link = self._link

        def call(*args: Any, **kw: Any) -> Awaitable[dict]:
            bound = sig.bind(None, *args, **kw)
            return link.call(name, **dict(list(bound.arguments.items())[1:]))

        return call



class ExecutorProxy(Proxy):
    def __init__(self, link: Link):
        super().__init__(link, CALLS, Executor)


class FrontProxy:
    """What the executor asks the front over the link (`allowed`, `asked`)."""

    def __init__(self, link: Link):
        self._link = link

    async def allowed(self, approval: int) -> None:
        await self._link.call("allowed", approval=approval)

    async def asked(self, approval: int) -> float:
        return float((await self._link.call("asked", approval=approval))["value"])


def executor_handler(x: Executor) -> Callable[[str, dict], Awaitable[dict]]:
    async def handle(name: str, args: dict) -> dict:
        if name not in CALLS:
            raise ToolError("no such call")
        result = getattr(x, name)(**args)
        if inspect.isawaitable(result):
            result = await result
        return result if result is not None else {}
    return handle


def front_handler(front: Any) -> Callable[[str, dict], Awaitable[dict]]:
    async def handle(name: str, args: dict) -> dict:
        if name not in FRONT_CALLS:
            raise ToolError("no such call")
        value = await getattr(front, name)(**args)
        return {"value": value}
    return handle


# --- the executor's end (`ampi-tools execute`) ------------------------------------------------------------------

def take_link_socket() -> socket.socket:
    """The link is the socketpair the front started this process with, on fd 0. It is moved to a close-on-exec fd and
    /dev/null put on 0, so nothing this process starts (a browser, a script) can inherit the link."""
    try:
        mode = os.fstat(0).st_mode
    except OSError:
        mode = 0
    if not stat.S_ISSOCK(mode):
        raise SystemExit("ampi-tools execute: fd 0 must be the socketpair of the process that starts it; refusing to run")
    fd = os.dup(0)
    os.set_inheritable(fd, False)
    null = os.open(os.devnull, os.O_RDWR)
    os.dup2(null, 0)
    os.close(null)
    sock = socket.socket(fileno=fd)
    sock.setblocking(False)
    return sock


async def serve_link(x: Executor, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """The executor's side: hello first, then the calls, until the front goes away."""
    link = Link(reader, writer, executor_handler(x))
    link.send({"hello": x.hello()})
    link.start()
    x.wire_front(FrontProxy(link))
    await link.closed.wait()
    await link.aclose()


async def connect_front(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> tuple[Link, ExecutorProxy, dict]:
    """The front's side: waits for hello, then gives the proxy that stands for the executor."""
    first = await read_frame(reader)
    if first is None or "hello" not in first:
        raise LinkClosed("the executor did not say hello")
    hello = first["hello"]
    link = Link(reader, writer)
    link.hello = hello
    return link, ExecutorProxy(link), hello
