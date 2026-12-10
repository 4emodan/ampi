"""The link between the rules (the front) and the integrations (the executor), when they are two processes.

One socketpair, both directions, frames of one JSON header line (at most `HEADER_MAX` bytes) and then, when the header has
`"body": N`, N raw bytes. A call is `{"id": n, "call": name, "args": {...}}`; its answer `{"re": n, "ok": true, "result":
{...}}` or `{"re": n, "ok": false, "kind": "tool" | "busy" | "crash", "error": text}`; `{"cancel": n}` cancels a call the
other side is still serving, and that side says `{"re": n, "ok": false, "kind": "stopped"}` when it has stopped. The
executor's first message is `{"hello": {...}}` (see `Executor.hello`).

What is large goes in the body, never in the header: one argument of a call that carries a whole request (`RAW_ARG`: the
request line of `validate`, the stored ops of `execute`) is the body as it is (`"raw": name`); any other `args`, `result`
or `hello` whose JSON is over `INLINE` bytes is the body (`"in_body": "args"`). A frame whose body is over `MAX_FRAME`
fails that one call (a `ToolError`; an answer that is too big becomes an error answer), never the link.

Nothing here decides anything: it carries calls and answers. A closed link is the end of the front (exit 1) once the
answers that had already arrived were handled; it is never turned into an error value for a rule to read. A write that
fails stops the writing only: the reading goes on to the end of what the other side sent, and only then do the calls
still waiting fail.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import socket
from typing import Any, Awaitable, Callable

from .executor import CALLS, Busy, Executor, ExecutorCrash
from .ops import ToolError

log = logging.getLogger("ampi-tools")

MAX_FRAME = 64 * 1024 * 1024  # a frame's body
HEADER_MAX = 1024 * 1024  # a frame's header line
INLINE = 256 * 1024  # larger arguments, results and hellos go in the body
LIMIT = HEADER_MAX  # (the stream reader's line limit)
FRONT_CALLS = frozenset({"allowed", "asked"})  # what the executor may ask the front
# The one argument of a call that carries a whole request (or stored ops), sent as the body as it is.
RAW_ARG = {"validate": "line", "execute": "stored", "busy": "stored", "device_check": "stored", "drop": "stored"}
SPILL = ("args", "result", "hello")


class LinkClosed(Exception):
    """The other side went away."""


class FrameError(Exception):
    """A frame that isn't one (the reason is fixed text, never what was in it): the link is closed."""


class Stopped(Exception):
    """The other side said a cancelled call has stopped."""


def encode_parts(msg: dict) -> tuple[bytes, bytes | None]:
    """(header line, body). Raises `ToolError` when the body is over `MAX_FRAME`."""
    head = {k: v for k, v in msg.items() if k != "body"}
    body = msg.get("body")
    if body is None:
        for key in SPILL:
            if key in head:
                data = json.dumps(head[key], separators=(",", ":"), ensure_ascii=False).encode("utf-8", "surrogatepass")
                if len(data) > INLINE:  # (bytes, not characters: so does the header's own limit)
                    body = data
                    del head[key]
                    head["in_body"] = key
                break
    elif not isinstance(body, bytes):
        body = bytes(body)
    if body is not None:
        if len(body) > MAX_FRAME:
            raise ToolError("too much for the link between the rules and the integrations "
                            f"({len(body) // (1024 * 1024)} MB; at most {MAX_FRAME // (1024 * 1024)} MB)")
        head["body"] = len(body)
    line = json.dumps(head, separators=(",", ":"), ensure_ascii=False).encode("utf-8", "surrogatepass") + b"\n"
    if len(line) > HEADER_MAX:
        raise ToolError("too much for the link between the rules and the integrations")
    return line, body


def encode(msg: dict) -> bytes:
    """The whole frame as bytes (the tests read it; the link writes the parts)."""
    line, body = encode_parts(msg)
    return line + (body or b"")


async def read_frame(reader: asyncio.StreamReader) -> dict | None:
    """One frame, normalised: a body that was an argument, a result or a hello is back in its place. None at a clean end."""
    try:
        line = await reader.readline()
    except ValueError:
        raise FrameError("the header is too long") from None
    if not line:
        return None
    if not line.endswith(b"\n"):
        raise asyncio.IncompleteReadError(line, None)  # (closed in the middle of a frame: not a malformed one)
    try:
        msg = json.loads(line)
    except ValueError:
        raise FrameError("the header is not JSON") from None
    if not isinstance(msg, dict):
        raise FrameError("the header is not an object")
    n = msg.pop("body", None)
    raw, in_body = msg.pop("raw", None), msg.pop("in_body", None)
    if n is None:
        if raw is not None or in_body is not None:
            raise FrameError("a body is named but there is none")
        return msg
    if not isinstance(n, int) or isinstance(n, bool) or not 0 <= n <= MAX_FRAME:
        raise FrameError("the body's length is not valid")
    body = await reader.readexactly(n)
    if in_body is not None:
        if in_body not in SPILL or raw is not None:
            raise FrameError("the body is named wrongly")
        try:
            msg[in_body] = json.loads(body)
        except ValueError:
            raise FrameError("the body is not JSON") from None
    elif raw is not None:
        args = msg.get("args")
        if not isinstance(raw, str) or not isinstance(args, dict):
            raise FrameError("the body is named wrongly")
        args[raw] = body
    else:
        msg["body"] = body
    return msg


def _id(v: Any) -> int:
    if not isinstance(v, int) or isinstance(v, bool):
        raise FrameError("an id is not a number")
    return v


class Link:
    """Both ends are the same: each can call the other and serve its calls (`handler(name, args)` -> a dict)."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                 handler: Callable[[str, dict], Awaitable[dict]] | None = None):
        self.reader, self.writer, self.handler = reader, writer, handler
        self._out: asyncio.Queue[tuple[bytes, bytes | None] | None] = asyncio.Queue()
        self._pending: dict[int, asyncio.Future] = {}
        self._serving: dict[int, asyncio.Task] = {}
        self._cancel_asked: set[int] = set()
        self._next = 0
        self.closed = asyncio.Event()
        self.write_failed = False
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
                head, body = frame
                self.writer.write(head)
                if body is not None:
                    self.writer.write(body)
                await self.writer.drain()
        except (ConnectionError, OSError):
            # Stops the writing only. What the other side sent is still read to its end (an answer that has arrived is not
            # lost), and the calls still waiting fail when that end comes.
            self.write_failed = True
            while not self._out.empty():
                self._out.get_nowait()

    async def _read_loop(self) -> None:
        try:
            while True:
                msg = await read_frame(self.reader)
                if msg is None:
                    break
                self._dispatch(msg)
        except FrameError as e:
            log.error("link: malformed frame (%s); closing the link", e)
        except (ConnectionError, OSError, asyncio.IncompleteReadError):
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
            fut = self._pending.pop(_id(msg["re"]), None)
            if fut is None or fut.done():
                return
            if msg.get("ok"):
                result = msg.get("result")
                fut.set_result(result if isinstance(result, dict) else {})
            else:
                kind, text = msg.get("kind"), str(msg.get("error") or "")
                fut.set_exception(Stopped() if kind == "stopped" else Busy(text) if kind == "busy" else
                                  ToolError(text) if kind == "tool" else ExecutorCrash(text))
        elif "cancel" in msg:
            n = _id(msg["cancel"])
            task = self._serving.get(n)
            if task is not None:  # (not there: it has answered already, and that answer is on its way)
                self._cancel_asked.add(n)
                task.cancel()
        elif "call" in msg and "id" in msg:
            n = _id(msg["id"])
            args = msg.get("args")
            if not isinstance(msg["call"], str) or not (args is None or isinstance(args, dict)):
                raise FrameError("a call is not valid")
            task = asyncio.create_task(self._serve_one(n, msg["call"], args or {}))
            self._serving[n] = task
            task.add_done_callback(lambda t, n=n: self._served(n, t))
        else:
            raise FrameError("a frame of no known kind")

    def _served(self, n: int, task: asyncio.Task) -> None:
        self._serving.pop(n, None)
        if n in self._cancel_asked:
            self._cancel_asked.discard(n)
            if task.cancelled():
                self.send({"re": n, "ok": False, "kind": "stopped"})  # (it has stopped: the caller may go on)

    async def _serve_one(self, n: int, name: str, args: dict) -> None:
        try:
            if self.handler is None:
                raise ToolError("no such call")
            result = await self.handler(name, args)
            self.send({"re": n, "ok": True, "result": result})
        except asyncio.CancelledError:
            raise
        except Busy as e:
            self.send({"re": n, "ok": False, "kind": "busy", "error": str(e)})
        except ToolError as e:  # (also an answer that is too big for the link: that call fails, never the link)
            self.send({"re": n, "ok": False, "kind": "tool", "error": str(e)})
        except Exception as e:  # noqa: BLE001
            log.exception("call %s crashed", name)
            self.send({"re": n, "ok": False, "kind": "crash", "error": f"{type(e).__name__}: {e}"})

    def send(self, msg: dict) -> None:
        """Queued at once, with nothing awaited: the order of the calls is the order of the sends. A message that is too
        big raises `ToolError` and sends nothing."""
        parts = encode_parts(msg)
        if not self.closed.is_set() and not self.write_failed:
            self._out.put_nowait(parts)

    async def call(self, name: str, /, **args: Any) -> dict:
        if self.closed.is_set() or self.write_failed:
            raise LinkClosed("the link to the other side closed")
        self._next += 1
        n = self._next
        msg: dict[str, Any] = {"id": n, "call": name, "args": args}
        raw = RAW_ARG.get(name)
        if raw is not None and isinstance(args.get(raw), (str, bytes)):
            value = args.pop(raw)
            msg["raw"], msg["body"] = raw, value if isinstance(value, bytes) else value.encode("utf-8", "surrogatepass")
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self.send(msg)  # (too big: nothing is registered, the call fails alone)
        self._pending[n] = fut  # (before the first await: R4's order holds)
        try:
            return await asyncio.shield(fut)
        except asyncio.CancelledError:
            # Tell the other side, then wait until it says the call has stopped (or the link closes): what the caller does
            # next (ending its job) can't overtake the call it gave up.
            if not fut.done():
                self.send({"cancel": n})
                while not fut.done():
                    try:
                        await asyncio.wait({fut})
                    except asyncio.CancelledError:
                        break  # (cancelled again, e.g. the loop is shutting down: stop waiting)
            if fut.done() and not fut.cancelled():
                fut.exception()  # (retrieved: nobody reads it)
            self._pending.pop(n, None)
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
    takes_lines = True  # (a request goes over the link as its line, which the executor reads itself)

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
        try:
            result = getattr(x, name)(**args)
        except TypeError:
            raise ToolError("bad arguments") from None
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
    """The link is the socketpair the front started this process with, on fd 0: a connected AF_UNIX stream socket that has
    no name at either end, and nothing else. It is moved to a close-on-exec fd and /dev/null put on 0, so nothing this
    process starts (a browser, a script) can inherit the link."""
    refuse = "ampi-tools execute: fd 0 must be the socketpair of the process that starts it; refusing to run"
    try:
        sock = socket.socket(fileno=os.dup(0))  # (the kind of socket is read from the descriptor itself)
    except OSError:
        raise SystemExit(refuse) from None
    try:
        if sock.family != socket.AF_UNIX or sock.type != socket.SOCK_STREAM:
            raise OSError("kind")
        if sock.getsockname() not in ("", b"") or sock.getpeername() not in ("", b""):  # (a named end isn't a socketpair)
            raise OSError("named")
    except OSError:
        sock.close()
        raise SystemExit(refuse) from None
    os.set_inheritable(sock.fileno(), False)
    null = os.open(os.devnull, os.O_RDWR)
    os.dup2(null, 0)
    os.close(null)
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
    if first is None or not isinstance(first.get("hello"), dict):
        raise LinkClosed("the executor did not say hello")
    hello = first["hello"]
    link = Link(reader, writer)
    link.hello = hello
    return link, ExecutorProxy(link), hello
