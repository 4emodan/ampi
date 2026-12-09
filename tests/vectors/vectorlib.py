"""Vector definitions: for every derived value, its inputs and the function that computes its output.

`gen_vectors.py` (Python 3.12.3 only) runs every input through today's code and writes the result;
`test_vectors.py` reads the files back and runs the *stored* inputs again on whatever Python runs the tests.
A Rust port reads the same files and must produce the same outputs.

Every runner takes the JSON input of one case and returns a JSON-able output. Nothing here reads a clock
or randomness unless it is pinned (see `run_ids`).
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import sqlite3
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

# Importing ops first avoids a circular import between ops and ops_social_session.
import ampi_tools.ops  # noqa: F401
from ampi_tools import ops_social_session, ops_telegram, social_dm, vault, watch_spec as ws
from ampi_tools.keeper import ORIGIN_RE, Keeper, parse_origin
from ampi_tools.ops import Approvals
from ampi_tools.permissions import Permissions
from ampi_tools.server import Daemon
from assistant_bridge import store as bridge_store
from assistant_bridge import text as bridge_text
from assistant_bridge.watch import db as watch_db
from assistant_bridge.watch import pipeline
from tg_reader import writer as tg_writer

HERE = Path(__file__).resolve().parent
PYTHON = "3.12.3"
GENERATOR = "tests/vectors/gen_vectors.py"


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def unb64(files: dict[str, str]) -> dict[str, bytes]:
    return {p: base64.b64decode(d) for p, d in files.items()}


def jsonable(value: Any) -> Any:
    """What a JSON file would hold: tuples become lists, keys stay in order."""
    return json.loads(json.dumps(value, ensure_ascii=True))


# ---------------------------------------------------------------------------------------------- trigger_identity

TRIGGER_INPUTS: list[dict] = [
    {"type": "manual"},
    {"type": "time.every", "minutes": 15.0},
    {"type": "time.every", "minutes": 1440.0, "batch": True},  # the interval is not part of the identity
    {"type": "time.at", "at": ["08:00"], "days": ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]},
    {"type": "time.at", "at": ["07:30", "18:45"], "days": ["mon", "wed", "fri"]},
    {"type": "time.at", "at": ["07:30", "18:45"], "days": ["fri", "wed", "mon"]},  # days order matters
    {"type": "time.at", "at": ["18:45", "07:30"], "days": ["mon", "wed", "fri"]},  # at order matters (parse sorts it)
    {"type": "time.at", "at": ["00:00"], "days": ["sun"]},
    {"type": "time.at", "at": ["23:59"], "days": []},
    {"type": "gmail.new", "query": "in:inbox", "every_minutes": 5.0},
    {"type": "gmail.new", "query": "in:inbox", "every_minutes": 30.0},
    {"type": "gmail.new", "query": "from:(zoë@example.com) subject:\"Grüße\" is:unread"},
    {"type": "gmail.new", "query": "label:\U0001F4E7 after:2026/01/01 é́"},
    {"type": "gmail.new", "query": ""},
    {"type": "todoist.new", "filter": "today | overdue"},
    {"type": "todoist.new", "filter": "#Inbox & !subtask"},
    {"type": "telegram.new", "chat": "@some_channel"},
    {"type": "telegram.new", "chat": 123456789},
    {"type": "telegram.new", "chat": -1001234567890},
    {"type": "telegram.new", "chat": "me"},
    {"type": "youtube.new", "channels": "UC_x5XG1OV2P6uZZ5FSM9Ttw"},
    {"type": "youtube.new", "channels": ["UC_x5XG1OV2P6uZZ5FSM9Ttw", "UCBJycsmduvYEL83R_U4JriQ"]},
    {"type": "youtube.new", "channels": []},
    {"type": "device.notification", "app": "com.wolt.android"},
    {"type": "web.change", "url": "https://example.com/preise?monat=März&x=\U0001F600", "ignore": ["\\d+"]},
    {"type": "web.change", "url": "https://example.com/a b"},
    {"type": "threads.reply"},
    {"type": "instagram.comment"},
]


def run_trigger_identity(inp: dict) -> str:
    return ws.trigger_identity(inp)


# -------------------------------------------------------------------------------------------------- snapshot_hash

def _f(**files: bytes) -> dict[str, str]:
    return {p.replace("__", "/"): b64(d) for p, d in files.items()}


SNAPSHOT_INPUTS: list[dict] = [
    {"files": {}},
    {"files": {"watcher.toml": ""}},
    {"files": _f(**{"watcher.toml": b'name = "x"\n'})},
    {"files": {"watcher.toml": b64(b"a"), "lib/b.py": b64(b"b"), "prompts/c.md": b64(b"c")}},
    # the same files in another insertion order give the same hash (sorted by path)
    {"files": {"prompts/c.md": b64(b"c"), "lib/b.py": b64(b"b"), "watcher.toml": b64(b"a")}},
    {"files": {"watcher.toml": b64("name = \"grüße\"\n# \U0001F600\n".encode("utf-8"))}},
    {"files": {"lib/über.py": b64(b"x"), "lib/zeta.py": b64(b"y"), "lib/Alpha.py": b64(b"z")}},
    # code point order vs UTF-16 order: U+FF5E sorts before U+1F600 by code point and UTF-8, after it by UTF-16
    {"files": {"lib/～.py": b64(b"1"), "lib/\U0001F600.py": b64(b"2")}},
    {"files": {"a": b64(bytes(range(256))), "b/c": b64(b"\x00\x00"), "b.c": b64(b"")}},
    {"files": {"lib/x\x00y": b64(b"nul in name")}},
    {"files": {"watcher.toml": b64(b"line1\r\nline2\r\n"), "lib/t.py": b64(b"line1\nline2\n")}},
    {"files": {"scripts/dir/file.py": b64(b"1"), "scripts/dir.py": b64(b"2"), "scripts/dir-a.py": b64(b"3")}},
]


def run_snapshot_hash(inp: dict) -> str:
    return ws.snapshot_hash(unb64(inp["files"]))


# --------------------------------------------------------------------------------------------------------- origins

HASH64 = "0123456789abcdef" * 4

ORIGIN_STRINGS = [
    "private", "unknown", "group:family", "forwarded:social", "forwarded:chat",
    "watcher:main/pascal-school-mail@0123456789ab",
    "watcher:main/pascal-school-mail@0123456789ab#summary",
    "watcher:p/n@0123456789ab#a",
    "watcher:p/n@0123456789ab#A",                      # step ids are lowercase
    "watcher:p/n@0123456789ab#1x",                     # and start with a letter
    "watcher:p/n@0123456789ab#",
    "watcher:p/n@0123456789ab#a#b",
    "watcher:p/n@0123456789ab#a_b_9",
    "watcher:p/n@0123456789ab#" + "a" * 32,            # 32 chars: too long (max 1 + 31)
    "watcher:p/n@0123456789ab#" + "a" * 31,
    "watcher:p/n@0123456789a",                         # 11 hex
    "watcher:p/n@0123456789abc",                       # 13 hex
    "watcher:p/n@0123456789AB",                        # upper-case hex
    "watcher:p/n@" + HASH64,                           # the full hash is not an origin
    "watcher:-p/n@0123456789ab",                       # must start with a letter or digit
    "watcher:p_q-1/n_2-x@0123456789ab",
    "watcher:" + "p" * 32 + "/n@0123456789ab",
    "watcher:" + "p" * 33 + "/n@0123456789ab",
    "watcher:p/" + "n" * 40 + "@0123456789ab",
    "watcher:p/" + "n" * 41 + "@0123456789ab",
    "watcher:p/n@0123456789ab\n",                      # trailing newline
    "watcher:p/n@0123456789ab#step\n",
    " watcher:p/n@0123456789ab",
    "Watcher:p/n@0123456789ab",
    "watcher:p/n",                                     # no hash
    "watcher:p@0123456789ab",                          # no name
    "watcher:p/n@0123456789ab/extra",
    "watcher:prö/n@0123456789ab",                 # non-ASCII profile
    "watcher:p/n١@0123456789ab",                  # Arabic-Indic digit: \d would match, [0-9] does not
    "watcher:p/n@0123456789ａｂ",              # fullwidth letters
    "watcher:daily-summary",                           # the old style: no slash, no @
    "watcher:",
    "",
    "group:",
    "x" * 201,
]


def watcher_origin(profile: str, name: str, hash_: str) -> str:
    spec = SimpleNamespace(name=name, hash=hash_)
    return pipeline.Active(profile=profile, spec=spec, mode="all", risk="low", status="active").origin


def step_origin(profile: str, name: str, hash_: str, step: str) -> str:
    """The origin a watcher step's claude run is given: what pipeline passes to svc.claude (_agent)."""
    seen: dict[str, Any] = {}

    async def claude(prompt, **kw):
        seen.update(kw)
        return SimpleNamespace(ok=True, text="", error="")

    svc = pipeline.Services(tools=None, sandbox=None, claude=claude, notify=None, browse=None, workspace=Path("."))
    files = {"watcher.toml": b"", "prompts/p.md": b"task"}
    spec = SimpleNamespace(name=name, hash=hash_, files=files, social=False)
    w = pipeline.Active(profile=profile, spec=spec, mode="all", risk="low", status="active")
    st = pipeline.RunState(run_id="r", test=False, ctx={}, space={})
    s = {"id": step, "type": "llm", "mode": "agent", "model": "haiku", "prompt": "prompts/p.md", "input": "x", "tools": []}
    asyncio.run(pipeline.Pipeline(svc, {"agent": asyncio.Semaphore(1)})._agent(w, st, s, {}))
    return seen["origin"]


def _daemon_register(origin: Any) -> dict:
    """The daemon's own check of a claimed origin: the real `runs.register` handler, with a fake /proc."""
    with tempfile.TemporaryDirectory() as tmp:
        proc = Path(tmp)
        (proc / "4242").mkdir()
        (proc / "4242" / "stat").write_text("4242 (claude) S 1 4242 4242 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 777 0 0 0\n")

        async def trusted(pid: int) -> bool:
            return True

        services = ampi_tools.ops.Services()
        daemon = Daemon(services, None, None, trusted, runs=ops_telegram.RunRegistry(proc=proc))
        resp = asyncio.run(daemon.handle({"cmd": "runs.register", "origin": origin, "pid": 4242}, 1))
        resp["registered"] = list(daemon.runs.runs.values())
        return resp


def run_origin(inp: dict) -> Any:
    kind, v = inp["kind"], inp.get("value")
    if kind == "watcher_origin":
        return watcher_origin(v["profile"], v["name"], v["hash"])
    if kind == "step_origin":
        return step_origin(v["profile"], v["name"], v["hash"], v["step"])
    if kind == "origin_re":
        m = ORIGIN_RE.fullmatch(v)
        return {"match": bool(m), "groups": list(m.groups()) if m else None}
    if kind == "parse_origin":
        r = parse_origin(v)
        return list(r) if r else None
    if kind == "daemon_register":
        return _daemon_register(v)
    raise ValueError(kind)


def origin_inputs() -> list[dict]:
    out: list[dict] = []
    for p, n, h in [("main", "pascal-school-mail", HASH64), ("p", "n", "0" * 64), ("a-b_c", "x" * 40, "f" * 64),
                    ("9", "9", "abcdef012345" + "0" * 52)]:
        out.append({"kind": "watcher_origin", "value": {"profile": p, "name": n, "hash": h}})
    for step in ("a", "summary", "send_it", "s" * 32):
        out.append({"kind": "step_origin", "value": {"profile": "main", "name": "pascal-school-mail", "hash": HASH64,
                                                     "step": step}})
    for o in ORIGIN_STRINGS:
        out.append({"kind": "origin_re", "value": o})
        out.append({"kind": "parse_origin", "value": o})
        out.append({"kind": "daemon_register", "value": o})
    out.append({"kind": "parse_origin", "value": None})
    out.append({"kind": "daemon_register", "value": None})
    out.append({"kind": "daemon_register", "value": 5})
    out.append({"kind": "daemon_register", "value": ["private"]})
    return out


# ------------------------------------------------------------------------------------------------------ idem_keys

RUN_ID_REGEX = r"^[0-9]{8}-[0-9]{6}-[0-9a-f]{6}$"


class _FixedNow:
    """Pins watch.db.now() while a case runs."""

    def __init__(self, dt: datetime):
        self.dt, self.old = dt, None

    def __enter__(self):
        self.old = watch_db.now
        watch_db.now = lambda: self.dt

    def __exit__(self, *a):
        watch_db.now = self.old


def idem_request(inp: dict) -> dict:
    """The request the pipeline sends the daemon for one watcher action: what `watch.run` carries."""
    sent: list[dict] = []

    async def tools(req: dict) -> dict:
        sent.append(req)
        return {"ok": True, "text": "done"}

    svc = pipeline.Services(tools=tools, sandbox=None, claude=None, notify=None, browse=None, workspace=Path("."))
    spec = SimpleNamespace(name=inp["name"], hash=inp["hash"], files={}, social=False)
    w = pipeline.Active(profile=inp["profile"], spec=spec, mode="all", risk="low", status="active")
    st = pipeline.RunState(run_id=inp["run_id"], test=False, ctx={}, space={})
    asyncio.run(pipeline.Pipeline(svc, {})._action(
        w, st, inp["step"], inp.get("index", 0), inp["op"], inp["args"], approval_ok=True, sub=inp.get("sub")))
    return {"request": sent[0], "actions_counted": st.actions}


def run_idem(inp: dict) -> Any:
    kind = inp["kind"]
    if kind == "action_request":
        return idem_request(inp)
    if kind == "run_id":
        when = datetime.fromisoformat(inp["now"])
        db = watch_db.WatchDB(":memory:")
        with _FixedNow(when):
            run_id = db.start_run("main", "w", "h" * 64, None, "manual", test=inp.get("test", False))
            row = db.run(run_id)
        return {"prefix": run_id[:16], "length": len(run_id), "regex_ok": re.fullmatch(RUN_ID_REGEX, run_id) is not None,
                "started": row["started"], "test": row["test"], "status": row["status"]}
    raise ValueError(kind)


def idem_inputs() -> list[dict]:
    base = {"profile": "main", "name": "pascal-school-mail", "hash": HASH64, "run_id": "20261207-101500-a1b2c3"}
    out = [
        {"kind": "action_request", **base, "step": "send", "index": 3, "op": "todoist.add",
         "args": {"content": "Buy milk \U0001F95B", "project": "Inbox"}},
        {"kind": "action_request", **base, "step": "send", "index": 3, "sub": 0, "op": "todoist.add", "args": {}},
        {"kind": "action_request", **base, "step": "send", "index": 3, "sub": 2, "op": "todoist.add", "args": {}},
        {"kind": "action_request", **base, "step": "s", "index": 0, "op": "gmail.show", "args": {"ids": ["abc"]}},
        {"kind": "action_request", **base, "run_id": "x", "step": "step_9", "index": 1, "sub": 11, "op": "todoist.add",
         "args": {"content": "café", "nested": {"b": 1, "a": [1.5, None, True]}}},
    ]
    for now in ("2026-12-07T10:15:00+00:00", "2026-01-02T03:04:05+00:00", "2027-12-31T23:59:59+00:00",
                "2026-12-07T10:15:00.987654+00:00"):
        out.append({"kind": "run_id", "now": now})
    out.append({"kind": "run_id", "now": "2026-12-07T10:15:00+00:00", "test": True})
    return out


# ------------------------------------------------------------------------------------------------------ text_hashes

def _msg(m: dict) -> Any:
    ns = SimpleNamespace(id=m["id"], out=m.get("out", False), message=m.get("message"),
                         edit_date=datetime.fromisoformat(m["edit_date"]) if m.get("edit_date") else None)
    for k in ("photo", "voice", "video", "sticker", "document", "web_preview", "media"):
        if k in m:
            setattr(ns, k, m[k])
    if "file_name" in m:
        ns.file = SimpleNamespace(name=m["file_name"])
    if "poll_question" in m:
        ns.poll = SimpleNamespace(poll=SimpleNamespace(question=m["poll_question"]))
    return ns


TEXT_HASH_FUNCS: dict[str, Callable[..., str]] = {
    "store.text_hash": lambda text: bridge_store.text_hash(text),
    "ops_telegram.text_hash": lambda peer, text: ops_telegram.text_hash(peer, text),
    "tg_reader.writer.message_hash": lambda peer, msg: tg_writer.message_hash(peer, _msg(msg)),
    "vault.entry_rev": lambda e: vault.entry_rev(e),
    "ops_social_session._hash": lambda text: ops_social_session._hash(text),
    "social_dm.inbox_key": lambda threads: social_dm.inbox_key(threads),
}

TEXTS = ["", "x", "hello world", "  leading and trailing  ", "tabs\tand\nnewlines\r\n and   runs of spaces",
         "café naïve über", "café (combining accent)", "emoji \U0001F600 \U0001F468‍\U0001F469‍\U0001F467",
         " nbsp and　ideographic space em-space", "line sep and para sep", "RTL שלום",
         "a\x00b nul", "\x1f unit sep \x85 next line", "﻿ bom", "ß STRASSE", "İ dotted I"]


def text_hash_inputs() -> list[dict]:
    out: list[dict] = []
    for t in TEXTS:
        out.append({"fn": "store.text_hash", "args": [t]})
        out.append({"fn": "ops_telegram.text_hash", "args": [111, t]})
        out.append({"fn": "ops_social_session._hash", "args": [t]})
    out.append({"fn": "ops_telegram.text_hash", "args": [-1001234567890, "hi"]})
    out.append({"fn": "ops_telegram.text_hash", "args": [0, ""]})
    for v in (None, 0, 12, 1.5, True, ["a", 1], {"k": "v"}):
        out.append({"fn": "ops_social_session._hash", "args": [v]})
    msgs = [
        {"id": 1, "message": "hi"},
        {"id": 1, "message": "hi", "out": True},
        {"id": 2, "message": None},
        {"id": 3, "message": "café \U0001F600", "edit_date": "2026-01-02T03:04:05+00:00"},
        {"id": 3, "message": "café \U0001F600", "edit_date": "2026-01-02T03:04:05.123456+00:00"},
        {"id": 3, "message": "x", "edit_date": "2026-01-02T03:04:05"},
        {"id": 4, "message": "", "photo": True},
        {"id": 5, "message": "doc", "document": True, "file_name": "résumé.pdf"},
        {"id": 6, "message": "doc", "document": True},
        {"id": 7, "message": "p", "poll_question": "Which?"},
        {"id": 8, "message": "sticker", "sticker": True},
        {"id": 9, "message": "q\"uote\\ and \n newline"},
    ]
    for peer in (777, -100123):
        for m in msgs:
            out.append({"fn": "tg_reader.writer.message_hash", "args": [peer, m]})
    entries = [
        {}, {"type": "login", "name": "x"}, {"name": "x", "type": "login"},
        {"type": "note", "text": "café \U0001F600  "},
        {"type": "card", "number": "4111", "n": 1, "f": 1.0, "g": 0.1, "h": 1e22, "i": 1e-7, "big": 12345678901234567890},
        {"a": {"b": {"c": [1, 2, {"d": None, "e": True, "f": False}]}}, "z": [], "y": {}},
        {"kéy": "v", "\U0001F600": "e", "B": 1, "a": 2, "A": 3},
        {"neg": -0.0, "zero": 0, "float_int": 2.0, "exp": 1.5e300},
        {"text": "quote\" backslash\\ slash/ tab\t nl\n ctl\x01 del\x7f"},
    ]
    for e in entries:
        out.append({"fn": "vault.entry_rev", "args": [e]})
    threads = [
        [],
        [{"thread": "t1", "items": [{"id": "m1"}, {"id": "m2"}]}],
        [{"thread": "t2", "items": [{"id": "9"}]}, {"thread": "t1", "items": [{"id": "10"}]}],
        [{"thread": "t1", "items": [{"id": 10}]}, {"thread": "t10", "items": [{"id": 2}]}, {"thread": "t2", "items": [{"id": 1}]}],
        [{"thread": "é", "items": [{"id": "x"}]}, {"thread": "e", "items": [{"id": "y"}]}, {"thread": "\U0001F600", "items": [{"id": "z"}]}],
        [{"thread": "a:b", "items": [{"id": "1:2"}]}, {"thread": "a", "items": [{"id": "b:1:2"}]}],
        [{"thread": "～", "items": [{"id": "1"}]}, {"thread": "\U0001F600", "items": [{"id": "2"}]}],
    ]
    for t in threads:
        out.append({"fn": "social_dm.inbox_key", "args": [t]})
    return out


def run_text_hash(inp: dict) -> str:
    return TEXT_HASH_FUNCS[inp["fn"]](*inp["args"])


# ------------------------------------------------------------------------------------------------------ text_render

LONG_LINE = "word " * 1500
LONG_CODE = "```python\n" + "\n".join(f"print({i})  # café" for i in range(700)) + "\n```\nafter"
MANY_LINES = "\n".join(f"line {i} — \U0001F600" for i in range(900))

MD_SAMPLES = [
    "", "plain text", "  \n\n  ", "Hello **bold** and *italic* and ~~strike~~ and `code` end",
    "# Heading 1\n## Heading 2 ##\n###### six\n####### seven",
    "---\n***\n___\n- - -\n* * *\n-- -",
    "- item one\n* item two\n+ item three\n  - nested\n    * deeper\n-not a bullet",
    "> quote line\n>no space\n> > nested\n>",
    "```\nraw <b>&</b>\n```\n```python\nprint('x')\n```\n```c++\nint x;\n```\n``` weird lang\nx\n```",
    "```js\nunclosed code",
    "text before ```inline fence``` after",
    "Link [site](https://example.com/a?b=1&c=2) and [bad](javascript:alert(1)) and [x](http://a.b/c(d))",
    "Link with **bold** [**bold link**](https://example.com) and `[not](https://link.com)`",
    "<script>alert(1)</script> & <b>tags</b> &amp; \"quotes\" 'single'",
    "snake_case_word and __dunder__ and _italic_ and 2*3*4 and a * b * c",
    "**unclosed bold and *star",
    "*a**b**c*",
    "mixed **bold *nested italic* bold** end",
    "emoji \U0001F600 — dash é accents 中文 שלום",
    "nul\x00 byte and \x00 marker 0 in text \x000\x00",
    "url https://example.com/path_with_underscores_and*stars* plain",
    "1. numbered\n2. list\n10) paren",
    "| a | b |\n|---|---|\n| 1 | 2 |",
    "line one\nline two\n\n\nline five",
    "# Title\nBody with a [link](https://example.com).\n\n- a\n- b\n\n```sh\nls -la\n```\n\n> done",
    "trailing spaces   \nnext   ",
    "\tindented\n    four spaces\n   - three-space bullet",
    "~~~tilde fence~~~ and ~single~",
    "&lt; already escaped &gt;",
    "![image](https://example.com/x.png)",
    "[ref]: https://example.com\n[ref]",
    "**bold**__bold2__ text__under__score",
]


def md_inputs() -> list[dict]:
    out: list[dict] = []
    for s in MD_SAMPLES:
        out.append({"fn": "markdown_to_html", "text": s, "links": True})
        out.append({"fn": "markdown_to_html", "text": s, "links": False})
    for s in MD_SAMPLES[:12]:
        out.append({"fn": "split_markdown", "text": s})
    out += [
        {"fn": "split_markdown", "text": LONG_LINE},
        {"fn": "split_markdown", "text": LONG_CODE},
        {"fn": "split_markdown", "text": MANY_LINES},
        {"fn": "split_markdown", "text": MANY_LINES, "limit": 500},
        {"fn": "split_markdown", "text": LONG_CODE, "limit": 300},
        {"fn": "split_markdown", "text": "a" * 250, "limit": 140},
        {"fn": "split_markdown", "text": "x" * 120 + "\n" + "y" * 120 + "\n" + "z", "limit": 140},
        {"fn": "split_markdown", "text": "```py\n" + "l\n" * 100 + "```\ntail", "limit": 140},
        {"fn": "split_markdown", "text": "\n".join("café \U0001F600 " * 8 for _ in range(10)), "limit": 140},
        {"fn": "split_markdown", "text": "one\n\n\n\ntwo", "limit": 140},
        {"fn": "split_markdown", "text": "```\nx\n```\n```\ny\n```", "limit": 140},
        {"fn": "split_markdown", "text": "abc def", "limit": 10},
        {"fn": "split_markdown", "text": "  padded  \n", "limit": 140},
    ]
    return out


def run_md(inp: dict) -> Any:
    if inp["fn"] == "markdown_to_html":
        return bridge_text.markdown_to_html(inp["text"], inp["links"])
    if "limit" in inp:
        return bridge_text.split_markdown(inp["text"], inp["limit"])
    return bridge_text.split_markdown(inp["text"])


# ---------------------------------------------------------------------------------------------------- spec_starter

PASCAL = b'''name = "pascal-school-mail"
description = "Summary of every email from Pascal school"

[[triggers]]
type = "gmail.new"
query = "in:inbox"

[[steps]]
id = "from_pascal"
type = "script"
run = "lib/match_sender"
args = { patterns = ["pascal"], list = "pascal-addresses.txt" }

[[steps]]
id = "mail"
type = "adapter"
op = "gmail.show"
args = { ids = ["{{item.id}}"] }

[[steps]]
id = "summary"
type = "llm"
model = "haiku"
prompt = "prompts/summary.md"
input = "{{steps.mail.text}}"
schema = { outcome = ["info", "action_needed", "urgent"], summary = "text:700", due = "text:40?" }

[[steps]]
id = "send"
type = "notify"
template = "templates/summary.txt"
'''

PASCAL_EXTRA = {"lib/match_sender.py": b"print()", "prompts/summary.md": b"Summarize.",
                "templates/summary.txt": b"{{item.subject}}\n{{steps.summary.summary}}"}


def pascal_files(toml: bytes = PASCAL, **extra: bytes) -> dict[str, bytes]:
    f = {"watcher.toml": toml, **PASCAL_EXTRA}
    f.update({k.replace("__", "/"): v for k, v in extra.items()})
    return f


MINIMAL = b'''name = "tick"
description = "Every ten minutes, a note"

[[triggers]]
type = "time.every"
minutes = 10

[[steps]]
id = "n"
type = "notify"
template = "templates/t.txt"
'''

MIN_FILES = {"templates/t.txt": b"tick"}


def _spec_files(toml: bytes, extra: dict[str, bytes] | None = None, base: dict[str, bytes] | None = None) -> dict[str, bytes]:
    f = {"watcher.toml": toml, **(MIN_FILES if base is None else base)}
    f.update(extra or {})
    return f


def spec_inputs() -> list[dict]:
    cases: list[tuple[dict[str, bytes], str | None]] = []
    cases.append((pascal_files(), None))
    cases.append((pascal_files(), "pascal-school-mail"))
    cases.append((pascal_files(), "other-name"))
    cases.append((_spec_files(MINIMAL), None))
    cases.append((_spec_files(MINIMAL.replace(b"minutes = 10", b"minutes = 2.5")), None))
    cases.append((_spec_files(MINIMAL.replace(b'type = "time.every"\nminutes = 10',
                                              b'type = "time.at"\nat = ["18:45", "07:30", "07:30"]\ndays = ["Monday", "FRI"]')), None))
    cases.append((_spec_files(MINIMAL.replace(b'type = "time.every"\nminutes = 10', b'type = "time.at"\nat = ["09:00"]')), None))
    cases.append((_spec_files(MINIMAL.replace(b'type = "time.every"\nminutes = 10', b'type = "manual"')), None))
    cases.append((_spec_files(MINIMAL.replace(b'description = "Every ten minutes, a note"',
                                              'description = "Grüße \U0001F600 café"'.encode())), None))
    cases.append((_spec_files(MINIMAL + b'\n[limits]\nruns_per_day = 10\nllm_calls_per_day = 0\n'), None))
    cases.append((_spec_files(MINIMAL.replace(b"[[triggers]]", b'uses = ["home.location"]\n\n[[triggers]]', 1)), None))
    cases.append((_spec_files(PASCAL.replace(b'query = "in:inbox"', b'query = "from:(zo\xc3\xab) \xf0\x9f\x98\x80"'), PASCAL_EXTRA, base={}), None))
    # refused documents: the first error is part of the contract
    bad = [
        ({}, "no files"),
        ({"watcher.toml": b""}, "empty toml"),
        ({"watcher.toml": b"name = "}, "toml syntax"),
        ({"watcher.toml": b'name = "x"\nname = "y"\n'}, "toml duplicate key"),
        ({"watcher.toml": b"\xff\xfe"}, "not utf-8"),
        ({"lib/x.py": b"1"}, "no watcher.toml"),
        (_spec_files(MINIMAL.replace(b'name = "tick"', b'name = "Tick"')), "bad name"),
        (_spec_files(MINIMAL.replace(b'name = "tick"', b"name = 5")), "name not text"),
        (_spec_files(MINIMAL.replace(b'name = "tick"\n', b"")), "no name"),
        (_spec_files(MINIMAL.replace(b'name = "tick"', b'name = "tick"\nextra = 1')), "unknown field"),
        (_spec_files(MINIMAL.replace(b'description = "Every ten minutes, a note"\n', b"")), "no description"),
        (_spec_files(MINIMAL.replace(b'description = "Every ten minutes, a note"', b'description = "a\\nb"')), "newline in description"),
        (_spec_files(MINIMAL.replace(b'description = "Every ten minutes, a note"', b'description = "zero\\u200bwidth"')), "hidden character"),
        (_spec_files(MINIMAL.replace(b"[[triggers]]\ntype = \"time.every\"\nminutes = 10\n\n", b"")), "no triggers"),
        (_spec_files(MINIMAL.replace(b'type = "time.every"', b'type = "time.sometimes"')), "bad trigger type"),
        (_spec_files(MINIMAL.replace(b"minutes = 10", b"minutes = 0")), "minutes too small"),
        (_spec_files(MINIMAL.replace(b"minutes = 10", b'minutes = "10"')), "minutes text"),
        (_spec_files(MINIMAL.replace(b'type = "time.every"\nminutes = 10', b'type = "time.at"\nat = ["25:00"]')), "bad time"),
        (_spec_files(MINIMAL.replace(b'type = "time.every"\nminutes = 10', b'type = "time.at"\nat = ["09:00"]\ndays = ["xyz"]')), "bad day"),
        (_spec_files(MINIMAL.replace(b'type = "time.every"\nminutes = 10', b'type = "time.at"\nat = []')), "no times"),
        (_spec_files(MINIMAL.replace(b"minutes = 10", b"minutes = 10\nfoo = 1")), "unknown trigger field"),
        (_spec_files(MINIMAL.replace(b'type = "time.every"\nminutes = 10', b'type = "gmail.new"')), "gmail without query"),
        (_spec_files(MINIMAL.replace(b'type = "time.every"\nminutes = 10', b'type = "web.change"\nurl = "http://x.example/"')), "web.change needs https"),
        (_spec_files(MINIMAL.replace(b'type = "time.every"\nminutes = 10', b'type = "device.notification"\napp = "org.telegram.messenger"')), "telegram app refused"),
        (_spec_files(MINIMAL.replace(b'type = "notify"\ntemplate = "templates/t.txt"', b"type = \"nope\"")), "bad step type"),
        (_spec_files(MINIMAL.replace(b'id = "n"', b'id = "N"')), "bad step id"),
        (_spec_files(MINIMAL, {"lib/unused.py": b"1"}), "unused file"),
        (_spec_files(MINIMAL, {"other/x.py": b"1"}), "folder not allowed"),
        (_spec_files(MINIMAL, {"../x": b"1"}), "path with .."),
        (_spec_files(MINIMAL, {"templates/é.txt": b"1"}), "non-ASCII path"),
        (_spec_files(MINIMAL, {"templates/b.txt": b"\xff"}), "file not utf-8"),
        (_spec_files(MINIMAL, {"templates/big.txt": b"x" * (ws.MAX_FILE + 1)}), "file over the size limit"),
        (_spec_files(MINIMAL.replace(b'template = "templates/t.txt"', b'template = "templates/missing.txt"')), "missing template"),
        (pascal_files(PASCAL.replace(b'input = "{{steps.mail.text}}"', b'input = "{{steps.send.text}}"')), "reference to later step"),
        (pascal_files(PASCAL.replace(b'op = "gmail.show"', b'op = "gmail.nonexistent"')), "adapter op names are not checked by parse (accepted)"),
        (pascal_files(PASCAL.replace(b'model = "haiku"', b'model = "gpt"')), "bad model"),
        (_spec_files(MINIMAL + b'\n[limits]\nruns_per_day = 0\n'), "limit out of range"),
        (_spec_files(MINIMAL + b'\n[limits]\nbogus = 1\n'), "unknown limit"),
        (_spec_files(MINIMAL.replace(b"[[triggers]]", b'uses = ["Bad Entry"]\n\n[[triggers]]', 1)), "bad uses"),
    ]
    out = []
    for files, expected in cases:
        out.append({"files": {p: b64(d) for p, d in files.items()}, "expected_name": expected})
    for files, label in bad:
        out.append({"files": {p: b64(d) for p, d in files.items()}, "expected_name": None, "note": label})
    return out


def run_spec(inp: dict) -> dict:
    files = unb64(inp["files"])
    try:
        spec = ws.parse(files, inp.get("expected_name"))
    except ws.SpecError as e:
        return {"ok": False, "error": str(e)}
    entries = ws.manifest(spec)
    level, reasons = ws.risk(entries)
    return jsonable({"ok": True, "name": spec.name, "description": spec.description, "triggers": spec.triggers,
                     "steps": spec.steps, "limits": spec.limits, "uses": spec.uses, "hash": spec.hash,
                     "manifest": entries, "risk": [level, reasons],
                     "trigger_identities": [ws.trigger_identity(t) for t in spec.triggers]})


# ----------------------------------------------------------------------------------------------------- json_text
# R1: the exact json.dumps text the code stores in JSON columns. Each writer builds a fresh in-memory database,
# calls today's API, and returns the raw column text(s) as SQLite holds them.

NESTED = {"op": "telegram.send", "args": {"chat": 123, "text": "café \U0001F600   \"q\" \\ /", "z": 1, "a": [1, 2.5, None, True],
                                          "e": {}, "l": []}}


def _approvals(args: dict) -> dict:
    a = Approvals(":memory:")
    aid = a.add(args["ops"], args.get("summary", "s"), None, args.get("grants"), kind=args.get("kind"),
                choices=args.get("choices"), confirm_keys=args.get("confirm_keys"), meta=args.get("meta"),
                card=args.get("card"))
    row = a.db.execute("SELECT ops, grants, choices, confirm_keys, meta, card FROM approvals WHERE id=?", (aid,)).fetchone()
    like = a.db.execute("SELECT COUNT(*) FROM approvals WHERE ops LIKE '%\"op\": \"telegram.%'").fetchone()[0]
    out = {k: row[k] for k in row.keys()}
    out["matches_like_telegram"] = bool(like)
    return out


def _keeper_spec() -> ws.Spec:
    return ws.parse(pascal_files())


def _keeper(args: dict) -> dict:
    k = Keeper(":memory:", clock=lambda: 1000.5)
    spec = _keeper_spec()
    pid = k.store_proposal("main", spec.name, spec, args.get("entries", []), "low", "req", "owner", "test")
    out: dict[str, Any] = {}
    row = k.db.execute("SELECT manifest FROM proposals WHERE id=?", (pid,)).fetchone()
    out["proposals.manifest"] = row[0]
    out["snapshots.files"] = k.db.execute("SELECT files FROM snapshots WHERE hash=?", (spec.hash,)).fetchone()[0]
    k.activate(pid, args.get("mode", "ask"))
    out["watchers.manifest"] = k.db.execute("SELECT manifest FROM watchers WHERE name=?", (spec.name,)).fetchone()[0]
    for g in args.get("grants", []):
        k.add_grant("main", spec.name, spec.hash, g["step"], g["op"], g["route"])
    if args.get("mode") == "all":
        out["grants"] = [[r["route"], r["limits"]] for r in k.db.execute("SELECT route, limits FROM grants ORDER BY id")]
    else:
        out["grants"] = [[r["route"], r["limits"]] for r in k.db.execute("SELECT route, limits FROM grants ORDER BY id")]
    if "detail" in args:
        k.audit_add("main", spec.name, spec.hash, "run1", "step", "gmail.archive", "summary", "key1", "auto",
                    detail=args["detail"], report=True)
        out["audit.detail"] = k.db.execute("SELECT detail FROM audit").fetchone()[0]
    return out


def _bridge_store(args: dict) -> dict:
    s = bridge_store.Store(":memory:")
    conv = s.get_or_create("main", 1, 2)
    out: dict[str, Any] = {}
    if "skills" in args:
        s.set_skills(conv, args["skills"])
        out["conversations.skills"] = s._db.execute("SELECT skills FROM conversations").fetchone()[0]
    if "state" in args:
        s.set_watch_state("main", "w", args["state"])
        out["watch_state.state"] = s._db.execute("SELECT state FROM watch_state").fetchone()[0]
    return out


def _watchdb(args: dict) -> dict:
    d = watch_db.WatchDB(":memory:")
    out: dict[str, Any] = {}
    if "state" in args:
        d.set_trigger_state("main", "w", "id1", args["state"])
        out["wt_triggers.state"] = d.db.execute("SELECT state FROM wt_triggers").fetchone()[0]
    if "item" in args:
        d.enqueue("main", "w", "id1", "gmail.new", [args["item"]], 60, False)
        out["wt_items.item"] = d.db.execute("SELECT item FROM wt_items").fetchone()[0]
        d.db.execute("UPDATE wt_items SET item=?", (json.dumps({**args["item"], "owner": True}, ensure_ascii=False),))
        d.disown(1)
        out["wt_items.item after disown"] = d.db.execute("SELECT item FROM wt_items").fetchone()[0]
    if "ctx" in args:
        d.park("20261207-101500-a1b2c3", "main", "w", 2, 5, args["ctx"], datetime(2026, 12, 7, 11, 0, tzinfo=timezone.utc))
        out["wt_parked.ctx"] = d.db.execute("SELECT ctx FROM wt_parked").fetchone()[0]
    return out


def _permissions(args: dict) -> dict:
    p = Permissions(":memory:", clock=lambda: 5.0)
    p.remember("k", args["value"])
    return {"notes.value": p.db.execute("SELECT value FROM notes").fetchone()[0]}


def _tgstore(args: dict) -> dict:
    s = ops_telegram.TelegramStore(":memory:", clock=lambda: 5.0)
    s.log_write(1, "t", "send", args["ids"], "h", True, "ok")
    return {"writes.message_ids": s.db.execute("SELECT message_ids FROM writes").fetchone()[0]}


JSON_WRITERS: dict[str, Callable[[dict], dict]] = {
    "approvals.add": _approvals, "keeper": _keeper, "bridge_store": _bridge_store, "watchdb": _watchdb,
    "permissions.remember": _permissions, "telegram_store.log_write": _tgstore,
}

VALUES: list[Any] = [
    {}, [], None, True, 0, -1, 1.0, 2.5, 1e22, 1e-7, 0.1, "", "plain",
    "café", "\U0001F600", "  ", "quote\" back\\ slash/ tab\t nl\n cr\r ctl\x01\x1f del\x7f",
    {"b": 1, "a": 2}, {"a": {"c": 1, "b": [1, {"y": None, "x": 0.5}]}},
    {"kéy": "vé", "\U0001F600": ["\U0001F600"]}, [1, "2", 3.0, None, True, False, [], {}],
    123456789012345678901234567890, {"n": -0.0},
]


def json_text_inputs() -> list[dict]:
    out: list[dict] = []
    ops_variants = [
        [{"op": "todoist.add", "args": {"content": "x"}}],
        [{"op": "telegram.send", "args": {"chat": 1, "text": "hi"}}],
        [{"op": "telegram.send", "args": {"chat": "café", "text": "\U0001F600"}}, {"op": "gmail.send", "args": {"to": ["a@b.c"]}}],
        [NESTED],
        [{"args": {"b": 1, "a": 2}, "op": "x.y"}],      # key order preserved, not sorted
        [],
    ]
    for ops in ops_variants:
        out.append({"writer": "approvals.add", "args": {"ops": ops}})
    out.append({"writer": "approvals.add", "args": {
        "ops": [NESTED], "grants": [{"kind": "site", "origin": "https://shop.example", "fields": ["name", "street"]}],
        "kind": "watch.action", "choices": [{"id": "ok", "label": "Yes ✅"}, {"id": "no", "label": "No"}],
        "confirm_keys": ["a", "b"], "meta": {"watcher": "main/pascal", "where": ["main", "topic-7"], "origin": "private"},
        "card": {"title": "Pay €12.50", "rows": [["Item", "café"], ["Total", 12.5]]}}})
    out.append({"writer": "approvals.add", "args": {"ops": [{"op": "todoist.add", "args": {}}], "grants": [], "choices": [],
                                                    "confirm_keys": [], "meta": {}, "card": {}}})
    for v in VALUES:
        out.append({"writer": "permissions.remember", "args": {"value": v}})
    for v in ([], [1], [1, 2, 3], [99999999999]):
        out.append({"writer": "telegram_store.log_write", "args": {"ids": v}})
    for v in ({}, {"a": "b"}, {"b": 1, "a": "café \U0001F600", "n": None, "f": 1.5}):
        out.append({"writer": "bridge_store", "args": {"skills": v, "state": v}})
        out.append({"writer": "watchdb", "args": {"state": v, "item": v, "ctx": v}})
    out.append({"writer": "watchdb", "args": {"item": {"id": "m1", "subject": "Grüße \U0001F600", "owner": True, "n": 1.0}}})
    entries = [{"kind": "trigger", "type": "gmail.new", "query": "in:inbox", "every_minutes": 5.0, "batch": False},
               {"kind": "action", "step": "send", "op": "todoist.add", "write": True, "route": {"project": "Inbox", "section": None},
                "subject": {}, "declared_by": "step"}]
    out.append({"writer": "keeper", "args": {"entries": entries}})
    out.append({"writer": "keeper", "args": {"entries": entries, "mode": "all",
                                             "detail": {"items": [{"subject": "Grüße \U0001F600", "who": "zöe"}], "n": 2}}})
    out.append({"writer": "keeper", "args": {"entries": [{"kind": "action", "step": "pay", "op": "checkout.pay", "write": True,
                                                          "route": {"site": "https://shop.example"}, "subject": {}, "declared_by": "script",
                                                          "limits": {"max_amount": 50.0, "per_week": 1, "card": "card-main"}}], "mode": "all"}})
    out.append({"writer": "keeper", "args": {"entries": entries, "grants": [
        {"step": "send", "op": "todoist.add", "route": {"project": ["Home", "Schöol"], "b": "*", "a": None}}]}})
    return out


def run_json_text(inp: dict) -> dict:
    return jsonable(JSON_WRITERS[inp["writer"]](inp["args"]))


# ----------------------------------------------------------------------------------------------- bridge_claude_args

PROMPT_PYTHON = "<python>"  # the interpreter that runs the permission MCP server: not part of the contract
PROMPT_SOCKET = "<runtime>/permission-main.sock"
PROMPT_TOKEN = "<run-token>"
PROMPT_TOOLS_SOCKET = "<tools-socket>"


def prompt_inputs() -> list[dict]:
    """The scenarios the contract tests (tests/contract/test_bridge_*.py) run the bridge in: profile "main", fake chat title
    "Group" for the group. `react` is whether the conversation has emoji reactions on (the default)."""
    return [
        {"scenario": "private", "ask_permissions": False},
        {"scenario": "private_permissions", "ask_permissions": True},
        {"scenario": "group", "ask_permissions": False, "group": "clip", "title": "Group"},
        {"scenario": "watcher_agent", "name": "w", "task": "Think about the mail."},
        {"scenario": "social", "allowed_tools": ["Bash(instagram:*)", "Bash(threads:*)"]},
    ]


class _NoSettings:
    """The bridge's Store, with nothing saved: no persona, nothing protected."""

    def get_setting(self, *_a):
        return None

    def settings(self, *_a):
        return {}


def run_prompt(inp: dict) -> dict:
    """What `claude` is given for --append-system-prompt and --mcp-config, built by today's code (bot.py's own methods).

    Normalised on purpose: the MCP server's interpreter -> "<python>", the permission socket's folder -> "<runtime>", the
    run token (random hex) -> "<run-token>". Nothing else in the prompts varies (no dates, pids or paths).
    """
    from assistant_bridge import bot as bridge_bot, reactions
    from assistant_bridge.config import Group, Profile
    from assistant_bridge.permissions import PermissionBroker
    from assistant_bridge.watch import pipeline as pl

    if inp["scenario"] == "watcher_agent":  # a pipeline agent step: Services.system_prompt is "" in the engine
        return {"append_system_prompt": pl.AGENT_SYSTEM.format(name=inp["name"], task=inp["task"]), "mcp_config": None,
                "permission_prompt_tool": None}
    if inp["scenario"] == "social":  # /social: the private chat's run with only the social MCP server (bot.py: social_setup)
        return run_social_prompt(inp)
    groups = (Group(-100123, inp["group"], 0, True),) if inp.get("group") else ()
    profile = Profile(name="main", bot_token_env="MAIN_BOT_TOKEN", bot_token="123456:x", owner_ids=frozenset({111}),
                      workspace=Path("/nonexistent/workspace"), model="sonnet", allowed_tools=(), extra_args=(),
                      groups=groups, ask_permissions=inp["ask_permissions"])
    bot = object.__new__(bridge_bot.ProfileBot)
    bot.profile, bot.store, bot.system_prompt = profile, _NoSettings(), bridge_bot.bridge_system_prompt(profile)
    system = bot._system_prompt() + "\n\n" + reactions.PROMPT  # (private chats and groups: reactions are on)
    if groups:
        system += "\n\n" + bot._group_prompt(groups[0], inp["title"])
    mcp_config = tool = None
    if profile.ask_permissions:
        broker = object.__new__(PermissionBroker)
        broker.path, broker.timeout = PROMPT_SOCKET, 600
        args, _env = broker.mcp_setup(PROMPT_TOKEN, PROMPT_PYTHON)
        mcp_config, tool = json.loads(args[args.index("--mcp-config") + 1]), args[args.index("--permission-prompt-tool") + 1]
    return {"append_system_prompt": system, "mcp_config": mcp_config, "permission_prompt_tool": tool}


def run_social_prompt(inp: dict) -> dict:
    """A social-mode run (/social): the system prompt (the bridge's, then SOCIAL_PROMPT: no reactions, no topic, no skills), the
    --mcp-config of the `social` server, and what else social_setup gives the run. The two socket paths the server is told
    are the process's own: normalised to <tools-socket> and <runtime>/watchers.sock; the interpreter to <python>."""
    import os
    from assistant_bridge import bot as bridge_bot
    from assistant_bridge.config import Profile

    profile = Profile(name="main", bot_token_env="MAIN_BOT_TOKEN", bot_token="123456:x", owner_ids=frozenset({111}),
                      workspace=Path("/nonexistent/workspace"), model="sonnet", allowed_tools=tuple(inp["allowed_tools"]),
                      extra_args=(), groups=(), ask_permissions=False)
    bot = object.__new__(bridge_bot.ProfileBot)
    bot.profile, bot.store, bot.system_prompt = profile, _NoSettings(), bridge_bot.bridge_system_prompt(profile)
    system = bot._system_prompt() + "\n\n" + bridge_bot.SOCIAL_PROMPT
    saved = {k: os.environ.get(k) for k in ("AMPI_TOOLS_SOCKET", "AMPI_WATCHERS_SOCKET")}
    os.environ["AMPI_TOOLS_SOCKET"], os.environ["AMPI_WATCHERS_SOCKET"] = PROMPT_TOOLS_SOCKET, "<runtime>/watchers.sock"
    try:
        allowed, extra_args, extra_env = bridge_bot.social_setup(profile.allowed_tools)
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    mcp_config = json.loads(extra_args[extra_args.index("--mcp-config") + 1])
    for server in mcp_config["mcpServers"].values():
        server["command"] = PROMPT_PYTHON
    return {"append_system_prompt": system, "mcp_config": mcp_config, "permission_prompt_tool": None,
            "allowed_tools": list(allowed), "disallowed_tools": list(bridge_bot.SOCIAL_DENIED), "extra_env": extra_env,
            "origin": bridge_bot.SOCIAL_ORIGIN}


# -------------------------------------------------------------------------------------------------------- registry

class Vector:
    def __init__(self, name: str, function: str, source: str, inputs: Callable[[], list] | list, run: Callable[[Any], Any],
                 note: str | None = None):
        self.name, self.function, self.source, self.run, self.note = name, function, source, run, note
        self._inputs = inputs

    @property
    def inputs(self) -> list:
        return self._inputs() if callable(self._inputs) else self._inputs


VECTORS: list[Vector] = [
    Vector("trigger_identity", "trigger_identity(t)", "src/ampi_tools/watch_spec.py:trigger_identity", TRIGGER_INPUTS,
           run_trigger_identity),
    Vector("snapshot_hash", "snapshot_hash(files)", "src/ampi_tools/watch_spec.py:snapshot_hash", SNAPSHOT_INPUTS,
           run_snapshot_hash, note="input.files maps path to base64 of the file's bytes"),
    Vector("origins",
           "Active.origin; the origin passed for a step's claude run; keeper.ORIGIN_RE.fullmatch; keeper.parse_origin; "
           "the daemon's runs.register origin check",
           "src/assistant_bridge/watch/pipeline.py:Active.origin, Pipeline._agent; src/ampi_tools/keeper.py:ORIGIN_RE, parse_origin; "
           "src/ampi_tools/server.py:Daemon.handle (cmd runs.register)", origin_inputs, run_origin,
           note="daemon_register output: the daemon's whole reply, plus the origins left registered (a fake /proc holds one process)"),
    Vector("idem_keys", "Pipeline._action (the watch.run request, incl. idem_key); WatchDB.start_run (run_id shape)",
           "src/assistant_bridge/watch/pipeline.py:Pipeline._action; src/assistant_bridge/watch/db.py:WatchDB.start_run",
           idem_inputs, run_idem,
           note="run ids hold a clock and 6 random hex digits: pinned as a regex (run_id_regex below) and by a fixed clock; "
                "the random part is never compared"),
    Vector("text_hashes",
           "store.text_hash; ops_telegram.text_hash; tg_reader.writer.message_hash; vault.entry_rev; ops_social_session._hash; "
           "social_dm.inbox_key",
           "src/assistant_bridge/store.py:text_hash; src/ampi_tools/ops_telegram.py:text_hash; src/tg_reader/writer.py:message_hash; "
           "src/ampi_tools/vault.py:entry_rev; src/ampi_tools/ops_social_session.py:_hash; src/ampi_tools/social_dm.py:inbox_key",
           text_hash_inputs, run_text_hash,
           note="message_hash's msg is a stand-in object built from the case (id, out, message, edit_date, media fields)"),
    Vector("text_render", "markdown_to_html(md, links); split_markdown(text, limit)",
           "src/assistant_bridge/text.py:markdown_to_html, split_markdown", md_inputs, run_md,
           note="split_markdown without a limit uses CHUNK_LIMIT (3800)"),
    Vector("spec_starter", "watch_spec.parse(files, expected_name) with manifest, risk and trigger identities",
           "src/ampi_tools/watch_spec.py:parse, manifest, risk, trigger_identity", spec_inputs, run_spec,
           note="a refused document's output is the first error message; input.note is a label only"),
    Vector("json_text", "the json.dumps text stored in JSON columns, read back raw from SQLite",
           "src/ampi_tools/ops.py:Approvals.add; keeper.py:Keeper; store.py:Store; watch/db.py:WatchDB; permissions.py:Permissions.remember; "
           "ops_telegram.py:TelegramStore.log_write", json_text_inputs, run_json_text,
           note="R1: SQL LIKE and Python substring tests run against this text, so spacing, key order and escaping are the contract. "
                "approvals/permissions/bridge state use json.dumps defaults (ensure_ascii=True); audit.detail, wt_items.item, wt_parked.ctx "
                "use ensure_ascii=False"),
    Vector("bridge_claude_args", "ProfileBot._system_prompt + reactions.PROMPT [+ _group_prompt]; Pipeline._agent's AGENT_SYSTEM; "
           "PermissionBroker.mcp_setup",
           "src/assistant_bridge/bot.py:bridge_system_prompt, ProfileBot._system_prompt, _group_prompt; "
           "src/assistant_bridge/watch/pipeline.py:AGENT_SYSTEM; src/assistant_bridge/permissions.py:PermissionBroker.mcp_setup",
           prompt_inputs, run_prompt,
           note="the exact --append-system-prompt text and --mcp-config JSON a claude run is given (tests/contract/test_bridge_*.py "
                "compare what the bridge process passes). Normalised: MCP interpreter -> <python>, socket folder -> <runtime>, "
                "run token -> <run-token>; nothing else varies. The MCP server's command and args are today's Python server. "
                "The social case also holds the run's allowed and extra denied tools, its extra environment and its origin, and "
                "the social server's own AMPI_TOOLS_SOCKET -> <tools-socket>, AMPI_WATCHERS_SOCKET -> <runtime>/watchers.sock."),
]
