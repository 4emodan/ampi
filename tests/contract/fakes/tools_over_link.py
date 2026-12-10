"""Test-only front for the tools daemon: the rules (the Python Daemon) in this process, the integrations in a child
`ampi-tools execute` started on a socketpair (the link of docs/rust/stage3-tools-front.md, section 5).

Point AMPI_CT_TOOLS at `python tests/contract/fakes/tools_over_link.py serve` to run the stage 0 contract tests of the
tools daemon over the link. It is a test peer, not a production setting: nothing in the product starts it.
"""
from __future__ import annotations

import asyncio
import os
import shlex
import socket
import subprocess
import sys
from pathlib import Path


async def main() -> None:
    from ampi_tools import link, server

    home = Path(os.environ.get("AMPI_TOOLS_HOME") or Path.home())
    mine, theirs = socket.socketpair()
    cmd = shlex.split(os.environ.get("CT_EXECUTE_CMD") or "") or [sys.executable, "-m", "ampi_tools.server", "execute"]
    child = subprocess.Popen(cmd, stdin=theirs.fileno(),
                             env=os.environ.copy())
    theirs.close()
    mine.setblocking(False)
    reader, writer = await asyncio.open_unix_connection(sock=mine, limit=link.LIMIT)
    lnk, proxy, hello = await link.connect_front(reader, writer)

    def ready(daemon) -> None:
        lnk.handler = link.front_handler(daemon)  # (the executor's questions: allowed, asked)
        lnk.start()

    async def watch() -> None:
        await lnk.closed.wait()
        await asyncio.sleep(0.2)  # (the answers that arrived before the link closed are handled first)
        os._exit(1)  # the executor is gone: nothing left to serve

    asyncio.create_task(watch())
    await server.run_front(home, proxy, hello, on_ready=ready)


if __name__ == "__main__":
    if sys.argv[1:] != ["serve"]:
        sys.exit("usage: tools_over_link.py serve")
    asyncio.run(main())
