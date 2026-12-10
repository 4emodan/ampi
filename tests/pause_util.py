"""Pause tests (docs/rust/stage3-tools-front.md, section 3): the test holds ONE named call of the executor open, lets a
conflicting request or answer arrive, then lets go. A call to the executor can suspend the front, so the stretches of
the rules that were atomic when the integrations were called directly are no longer; these tests show what the rules do
about each such split. They run the same way in one process and over the link (AMPI_TEST_LINK=1)."""
from __future__ import annotations

import asyncio
from typing import Any


def executor_of(d) -> Any:
    """The executor object that answers the Daemon's calls (the one at the other end of the link, when there is one)."""
    return getattr(d.x, "local", d.x)


class Hold:
    """`Hold(d, "finalize")`: the nth call of that executor call waits until `release.set()`. `entered` is set when it is
    held. Create it inside the running loop of the test."""

    def __init__(self, d, name: str, nth: int = 1, after: bool = False):
        """`after`: the call is made, and its answer is held back (the executor has done what it does; the front hasn't
        heard yet), instead of the call itself."""
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.count = 0
        x = executor_of(d)
        original = getattr(x, name)

        async def held(*args: Any, **kw: Any) -> Any:
            self.count += 1
            mine = self.count == nth
            if mine and not after:
                self.entered.set()
                await self.release.wait()
            result = await original(*args, **kw)
            if mine and after:
                self.entered.set()
                await self.release.wait()
            return result

        setattr(x, name, held)

    async def held(self) -> None:
        await asyncio.wait_for(self.entered.wait(), 10)

    def let_go(self) -> None:
        self.release.set()


class Calls:
    """Records the calls of one executor call, in order (`Calls(d, "execute")`)."""

    def __init__(self, d, name: str):
        self.seen: list[tuple[tuple, dict]] = []
        x = executor_of(d)
        original = getattr(x, name)

        async def recording(*args: Any, **kw: Any) -> Any:
            self.seen.append((args, kw))
            return await original(*args, **kw)

        setattr(x, name, recording)

    def __len__(self) -> int:
        return len(self.seen)
