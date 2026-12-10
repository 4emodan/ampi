"""Test-only: the same tests, with the Daemon talking to its executor over the link (frames on a socketpair, both
ends in the test's own event loop) instead of by plain calls. `AMPI_TEST_LINK=1` turns it on (see conftest.py); no
production setting does anything of the kind."""
from __future__ import annotations

import asyncio
import socket
from typing import Any

from ampi_tools import link as _link
from ampi_tools.executor import CALLS, Executor


class LinkedExecutor:
    """What `Daemon.x` is in link mode: the calls of the executor, over a link built in whatever loop is running (the
    tests use many `asyncio.run`s), serving the one local Executor at the other end."""

    takes_lines = True

    def __init__(self, local: Executor):
        self.local = local
        self._tg_lock = local._tg_lock  # (the tests hold it to make a Telegram write wait: it is the executor's own)
        self._loop: Any = None
        self._proxy: Any = None
        self._ends: list[Any] = []

    def hello(self) -> dict:
        return self.local.hello()

    def device_modes_now(self, rows: dict) -> None:
        self.local.device_modes_now(rows)

    async def _ensure(self) -> Any:
        loop = asyncio.get_running_loop()
        if self._loop is loop and self._proxy is not None:
            return self._proxy
        a, b = socket.socketpair()
        ra, wa = await asyncio.open_unix_connection(sock=a, limit=_link.LIMIT)
        rb, wb = await asyncio.open_unix_connection(sock=b, limit=_link.LIMIT)
        executor_end = _link.Link(rb, wb, _link.executor_handler(self.local))
        front_end = _link.Link(ra, wa)
        executor_end.start()
        front_end.start()
        self._ends = [executor_end, front_end]
        self._proxy = _link.ExecutorProxy(front_end)
        self._loop = loop
        return self._proxy

    def __getattr__(self, name: str) -> Any:
        if name not in CALLS:
            raise AttributeError(name)

        async def call(*args: Any, **kw: Any) -> dict:
            proxy = await self._ensure()
            return await getattr(proxy, name)(*args, **kw)

        return call


def install(monkeypatch) -> None:
    """Every Daemon the tests build with `services` gets a LinkedExecutor over a local Executor."""
    from ampi_tools import server

    original = server.Daemon.__init__

    def init(self, services, approvals, policy, trusted, *args: Any, **kw: Any) -> None:
        if kw.get("executor") is None and services is not None:
            local = Executor(services, policy)
            original(self, services, approvals, policy, trusted, *args, executor=LinkedExecutor(local), **kw)
            local.device_modes_now(self._device_rows())
        else:
            original(self, services, approvals, policy, trusted, *args, **kw)

    monkeypatch.setattr(server.Daemon, "__init__", init)
