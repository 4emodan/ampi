"""Test-only wrapper: points the tools daemon's Gmail and Todoist address constants at a local fake server, then runs the
real program (`serve`, `execute`, or the test front `serve-over-link`).

The address comes from CT_FAKE_API, which only this file reads. The product has no setting that could send a token
anywhere else, and this file is not installed.
"""
from __future__ import annotations

import os
import sys

from ampi_tools import gmail, todoist


def main() -> None:
    base = os.environ["CT_FAKE_API"]
    gmail.Gmail.__init__.__defaults__ = (base + "/gmail/users/me",)
    gmail.TOKEN_URL = base + "/token"
    todoist.Todoist.__init__.__defaults__ = (base + "/todoist",)
    mode = sys.argv[1]
    if mode == "serve-over-link":
        import asyncio
        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
        os.environ["CT_EXECUTE_CMD"] = f"{sys.executable} {os.path.abspath(__file__)} execute"
        import tools_over_link
        asyncio.run(tools_over_link.main())
        return
    from ampi_tools import server
    server.main([mode])


if __name__ == "__main__":
    main()
