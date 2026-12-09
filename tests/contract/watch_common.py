"""Small helpers shared by the watcher contract tests (on top of watch_util)."""

from __future__ import annotations

import base64

from contract.bridge_util import bridge_env, make_config, query_db, sends, start_bridge
from contract.watch_util import Chat, wait_rows


def boot(ct, tg, targets, **kw):
    """The bridge with [tools] approvals (the engine needs the tools daemon) and claude in script mode."""
    return start_bridge(ct, targets, tg, make_config(ct, tg, approvals=True, **kw), bridge_env(ct, script=True))


def run_calls(tools_sock, name: str | None = None) -> list[dict]:
    """The watch.run requests (a watcher's adapter steps), optionally of one watcher."""
    return [s.request for s in tools_sock.seen("watch.run")
            if name is None or s.request["origin"].startswith(f"watcher:main/{name}@")]


def owner_texts(tg) -> list[str]:
    """The text of every message sent to the owner's chat, in order."""
    return [c.params["text"] for c in sends(tg)]


def b64(data: bytes | str) -> str:
    return base64.b64encode(data.encode() if isinstance(data, str) else data).decode()


def run_and_wait(chat: Chat, bridge, ct, n: int, name: str = "w", text: str | None = None) -> None:
    """`watchers run NAME` through the owner's chat, then until the n-th run in the database has ended ok."""
    (reply,) = chat.run({"cmd": "run", "name": name})
    assert reply == {"ok": True, "text": text or f"Queued a run of {name}."}
    wait_rows(bridge, ct, "SELECT status FROM wt_runs ORDER BY started, rowid",
              lambda rows: len(rows) == n and rows[-1] == ("ok",))


def lines(text: str) -> list[str]:
    """A text as its lines: comparing two of them shows which line differs."""
    return text.split("\n")


def runs_table(ct, where: str = "1=1", cols: str = "name, status") -> list[tuple]:
    return query_db(ct, f"SELECT {cols} FROM wt_runs WHERE {where} ORDER BY started, rowid")
