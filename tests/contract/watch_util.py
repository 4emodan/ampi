"""Helpers for the watcher contract tests (test_bridge_watch_*.py): approved watchers on the fake tools daemon, rows seeded
into the bridge's database before it starts, the plan file of fakes/watch_client.py.

Like bridge_util, nothing here imports the bridge. The one import from the tools side, `ampi_tools.watch_spec`, is how a test
learns the hash of a snapshot (the daemon computes it too); the bridge must agree with it.
"""

from __future__ import annotations

import base64
import json
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from ampi_tools import watch_spec as ws
from contract.bridge_util import TOKEN, db_path, workspace
from contract.harness import ContractEnv

WATCH_CLIENT = Path(__file__).resolve().parent / "fakes" / "watch_client.py"

# The engine's tables in the bridge database (the same file as the chat store). Created by the bridge too; a test that seeds rows
# before the bridge starts creates them first with these statements.
SCHEMA = """
CREATE TABLE IF NOT EXISTS wt_triggers (
    profile TEXT NOT NULL, name TEXT NOT NULL, ident TEXT NOT NULL, state TEXT NOT NULL, updated TEXT NOT NULL,
    PRIMARY KEY (profile, name, ident)
);
CREATE TABLE IF NOT EXISTS wt_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    profile TEXT NOT NULL, name TEXT NOT NULL, ident TEXT NOT NULL, trigger TEXT NOT NULL,
    item TEXT NOT NULL, status TEXT NOT NULL, created TEXT NOT NULL, expires TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0, not_before TEXT, run_id TEXT
);
CREATE INDEX IF NOT EXISTS wt_items_queue ON wt_items (profile, name, status);
CREATE TABLE IF NOT EXISTS wt_runs (
    id TEXT PRIMARY KEY, profile TEXT NOT NULL, name TEXT NOT NULL, hash TEXT NOT NULL, item_id INTEGER,
    trigger TEXT NOT NULL, started TEXT NOT NULL, ended TEXT, status TEXT NOT NULL, steps_done INTEGER DEFAULT 0,
    llm_calls INTEGER DEFAULT 0, actions INTEGER DEFAULT 0, error TEXT, summary TEXT, test INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS wt_runs_by_watcher ON wt_runs (profile, name, started);
CREATE TABLE IF NOT EXISTS wt_parked (
    run_id TEXT PRIMARY KEY, profile TEXT NOT NULL, name TEXT NOT NULL, step INTEGER NOT NULL,
    approval INTEGER NOT NULL, ctx TEXT NOT NULL, until TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS wt_builders (
    profile TEXT NOT NULL, name TEXT NOT NULL, session_id TEXT NOT NULL, started INTEGER NOT NULL DEFAULT 0,
    request TEXT NOT NULL, requester TEXT NOT NULL, chat_id INTEGER NOT NULL, thread_id INTEGER NOT NULL,
    created TEXT NOT NULL, PRIMARY KEY (profile, name)
);
"""


# --- time, as the engine writes it ----------------------------------------------------------------------------------

def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def ago(**kw) -> str:
    return iso(utcnow() - timedelta(**kw))


def ahead(**kw) -> str:
    return iso(utcnow() + timedelta(**kw))


# --- approved watchers --------------------------------------------------------------------------------------------------

STEP_MAIL = """
[[steps]]
id = "mail"
type = "adapter"
op = "gmail.show"
args = { ids = ["m1"] }
"""


def notify_step(text: str = "hello", fmt: str = "plain", id: str = "say") -> str:
    return f'\n[[steps]]\nid = "{id}"\ntype = "notify"\ntext = {json.dumps(text)}\nformat = "{fmt}"\n'


def toml_of(name: str = "w", *, triggers: str = '[[triggers]]\ntype = "manual"\n', steps: str | None = None,
            limits: str = "", description: str | None = None) -> str:
    """A watcher.toml: by default one manual trigger, one read step (gmail.show) and one plain message."""
    steps = STEP_MAIL + notify_step("done: {{steps.mail.text}}") if steps is None else steps
    return (f'name = "{name}"\ndescription = "{description or "contract watcher " + name}"\n\n{triggers}\n{steps}\n'
            + (f"[limits]\n{limits}\n" if limits else ""))


class Snapshot:
    def __init__(self, name: str, toml: str, files: dict[str, bytes] | None = None):
        self.name = name
        self.files = {"watcher.toml": toml.encode(), **(files or {})}
        self.spec = ws.parse(self.files, expected_name=name)
        self.hash = self.spec.hash

    @property
    def hash12(self) -> str:
        return self.hash[:12]

    @property
    def origin(self) -> str:
        return f"watcher:main/{self.name}@{self.hash12}"


class Fleet:
    """The approved watchers the fake tools daemon reports (watch.list, watch.get) and lets tests change (watch.status,
    watch.delete). `tools_sock.seen(...)` still records every request."""

    def __init__(self, tools_sock):
        self.tools = tools_sock
        self.items: dict[str, dict] = {}
        self.bad_get: dict[str, dict] = {}  # name -> what watch.get answers instead of the snapshot
        tools_sock.on("watch.list", self._list)
        tools_sock.on("watch.get", self._get)
        tools_sock.on("watch.status", self._status)
        tools_sock.on("watch.delete", self._delete)
        tools_sock.on("home.timezone", {"ok": True, "timezone": None})

    def add(self, name: str, toml: str | None = None, files: dict[str, bytes] | None = None, *, status: str = "active",
            mode: str = "all", risk: str = "low", request: str = "r", snapshot: Snapshot | None = None,
            **info) -> Snapshot:
        snap = snapshot or Snapshot(name, toml if toml is not None else toml_of(name), files)
        self.items[name] = {"snap": snap, "status": status, "mode": mode, "risk": risk, "request": request,
                            "info": info, "created": "2026-01-01", "approved": "2026-01-02"}
        return snap

    def set_status(self, name: str, status: str) -> None:
        self.items[name]["status"] = status

    def _list(self, request, seen):
        out = []
        for name, it in self.items.items():
            out.append({"name": name, "status": it["status"], "hash": it["snap"].hash, "mode": it["mode"], "risk": it["risk"],
                        "description": it["snap"].spec.description, "request": it["request"], "created": it["created"],
                        "approved": it["approved"], **it["info"]})
        return {"ok": True, "watchers": out}

    def _get(self, request, seen):
        if request.get("name") in self.bad_get:
            return self.bad_get[request["name"]]
        it = self.items.get(request.get("name"))
        if it is None:
            return {"ok": False, "error": "no such watcher"}
        snap = it["snap"]
        return {"ok": True, "files": {p: base64.b64encode(d).decode() for p, d in snap.files.items()}, "hash": snap.hash,
                "mode": it["mode"], "risk": it["risk"], "status": it["status"], "request": it["request"]}

    def _status(self, request, seen):
        it = self.items.get(request.get("name"))
        if it is None:
            return {"ok": False, "error": "no such watcher"}
        it["status"] = request["status"]
        return {"ok": True}

    def _delete(self, request, seen):
        it = self.items.get(request.get("name"))
        if it is None:
            return {"ok": False, "error": "no such watcher"}
        it["status"] = "deleted"
        return {"ok": True}


def wait_synced(bridge, tools_sock, *names: str, timeout: float = 40.0) -> None:
    """Until the engine has asked for the snapshot of each watcher (it starts 3 s after the bridge)."""
    if not names:
        tools_sock.wait_request("watch.list", timeout=timeout)
    for name in names:
        tools_sock.wait_request("watch.get", where=lambda s, n=name: s.request.get("name") == n, timeout=timeout)


# --- the bridge database before the bridge starts -------------------------------------------------------------------------

def seed_db(ct: ContractEnv, *statements: tuple[str, tuple] | str) -> None:
    """Creates the engine's tables in the bridge's database file and runs the statements (SQL, or (SQL, args)) in it."""
    path = db_path(ct)
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path))
    try:
        con.executescript(SCHEMA)
        for st in statements:
            sql, args = (st, ()) if isinstance(st, str) else st
            con.execute(sql, args)
        con.commit()
    finally:
        con.close()


def item_row(name: str, item: dict, *, status: str = "queued", ident: str = "manual", trigger: str = "manual",
             attempts: int = 0, not_before: str | None = None, run_id: str | None = None, created: str | None = None,
             expires: str | None = None, profile: str = "main", id: int | None = None) -> tuple[str, tuple]:
    cols = "profile, name, ident, trigger, item, status, created, expires, attempts, not_before, run_id"
    vals = (profile, name, ident, trigger, json.dumps(item), status, created or ago(minutes=1), expires or ahead(hours=1),
            attempts, not_before, run_id)
    if id is not None:
        cols, vals = "id, " + cols, (id, *vals)
    return f"INSERT INTO wt_items ({cols}) VALUES ({', '.join('?' * len(vals))})", vals


def run_row(run_id: str, name: str, hash_: str, *, status: str = "ok", started: str | None = None, item_id: int | None = None,
            trigger: str = "manual", llm_calls: int = 0, actions: int = 0, test: int = 0, error: str | None = None,
            summary: str | None = None, profile: str = "main", ended: str | None = None) -> tuple[str, tuple]:
    vals = (run_id, profile, name, hash_, item_id, trigger, started or iso(utcnow()), ended, status, 0, llm_calls, actions,
            error, summary, test)
    return ("INSERT INTO wt_runs (id, profile, name, hash, item_id, trigger, started, ended, status, steps_done, llm_calls, "
            "actions, error, summary, test) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", vals)


def trigger_state_row(name: str, trigger: dict, state: dict, profile: str = "main") -> tuple[str, tuple]:
    return ("INSERT INTO wt_triggers (profile, name, ident, state, updated) VALUES (?, ?, ?, ?, ?)",
            (profile, name, ws.trigger_identity(trigger), json.dumps(state), iso(utcnow())))


def rid(n: int = 1, day: datetime | None = None) -> str:
    """A run id of today in the engine's form (YYYYMMDD-HHMMSS-xxxxxx), made up."""
    d = day or utcnow()
    return d.strftime("%Y%m%d-120000-") + f"{n:06x}"


def wait_rows(bridge, ct, sql: str, expect, timeout: float = 30.0, what: str | None = None, args: tuple = ()):
    """Until the query returns `expect` (a list of rows, or a predicate on them); returns the rows."""
    from contract.bridge_util import query_db

    def got():
        try:
            rows = query_db(ct, sql, args)
        except sqlite3.OperationalError:
            return None
        ok = expect(rows) if callable(expect) else rows == expect
        return rows if ok else None
    return bridge.wait_for(got, timeout, what or f"{sql} to give the expected rows")


# --- the plan of fakes/watch_client.py ---------------------------------------------------------------------------------------

def client_plan(ct: ContractEnv, roles: dict[str, list]) -> list[dict]:
    """Writes the plan file and returns the script action that runs the client. A step is a request, or (request, depth)."""
    def step(s) -> dict:
        if isinstance(s, tuple):  # (request, depth) or (request, depth, retry_while): ask again while the answer starts with that
            return {"send": s[0], "depth": s[1], **({"retry_while": s[2]} if len(s) > 2 and s[2] else {})}
        return {"send": s}
    steps = {role: [step(s) for s in lst] for role, lst in roles.items()}
    path = ct.root / "watch-plan.json"
    path.write_text(json.dumps({"roles": steps}))
    return [{"run": [sys.executable, str(WATCH_CLIENT), str(path)], "timeout": 120}]


def client_replies(call: dict) -> list[dict]:
    """The replies the client of a claude run (the first `run` action of its log line) got, in order."""
    out = json.loads(call["script"][0]["stdout"])
    return out["replies"]


# --- the fake tg-reader daemon ----------------------------------------------------------------------------------------------

@pytest.fixture
def tg_reader(ct):
    """A fake tg-reader at [tools] tg_reader_socket (ct.root/tg-reader.sock); same fake as the tools daemon."""
    from contract.fakes.tools_socket import ToolsSocket
    fake = ToolsSocket(ct.sock("tg-reader.sock")).start()
    yield fake
    fake.stop()


@pytest.fixture
def fleet(tools_sock):
    return Fleet(tools_sock)


def workspace_file(ct: ContractEnv, rel: str) -> Path:
    return workspace(ct) / rel


def wait_for_file(bridge, path: Path, timeout: float = 30.0) -> str:
    return bridge.wait_for(lambda: path.read_text("utf-8") if path.exists() else None, timeout, f"{path.name} to be written")


def now_s() -> float:
    return time.time()


# --- what a claude run asks the bridge, and the approvals hook -------------------------------------------------------------------

class Chat:
    """Runs claude (script mode) in the owner's private chat, one run at a time, each asking the watchers socket its requests."""

    def __init__(self, ct, bridge, tg):
        self.ct, self.bridge, self.tg = ct, bridge, tg

    def run(self, *requests, role: str = "private", text: str = "go", thread: int = 0, timeout: float = 30.0) -> list[dict]:
        from contract.bridge_util import owner_says, write_script
        write_script(self.ct, client_plan(self.ct, {role: list(requests)}))
        before = len(self._mine())
        echoes = len(self._echoes())
        owner_says(self.tg, text, thread=thread)
        self.bridge.wait_for(lambda: len(self._mine()) > before and len(self._echoes()) > echoes, timeout, "the run and its reply")
        return client_replies(self._mine()[before])

    def _mine(self) -> list[dict]:
        """The runs of the owner's chat (not the builder's, which uses Opus)."""
        from contract.bridge_util import value_after
        return [c for c in self.ct.claude_calls() if not ("--model" in c["args"] and value_after(c["args"], "--model") == "opus")]

    def _echoes(self):
        from contract.bridge_util import sends
        return sends(self.tg, where=lambda c: c.params["text"].startswith("echo: "))


class Approver:
    """The daemon's approval queue for tests that only need an answer `{"ok": True, "watcher": NAME}` to approvals.decide: the
    bridge then re-syncs its watcher engine at once. `resync()` taps one such request and waits for the decision."""

    def __init__(self, tools_sock, watcher: str = "w"):
        self.tools = tools_sock
        self.watcher = watcher
        self.items: list[dict] = []
        self.count = 0
        self.reply: dict = {"ok": True, "status": "done", "text": "Turned on.", "watcher": watcher}
        tools_sock.on("approvals.pending", lambda req, seen: {"ok": True, "items": list(self.items), "notices": []})
        tools_sock.on("approvals.decide", self._decide)

    def _decide(self, request, seen):
        self.items = [i for i in self.items if i["id"] != request["id"]]
        return self.reply

    def resync(self, bridge, tg) -> None:
        """One approval request is shown, tapped (Approve) and decided; returns when the daemon has been asked."""
        from contract.bridge_util import tap, wait_answer
        self.count += 1
        n, nonce = 900 + self.count, f"nonce{self.count:03d}"
        shown_before = len([c for c in tg.calls("sendMessage", TOKEN) if c.params.get("reply_markup")])
        self.items.append({"id": n, "nonce": nonce, "summary": "Turn on watcher w", "reason": "test"})
        msg = bridge.wait_for(
            lambda: [c for c in tg.calls("sendMessage", TOKEN)
                     if c.params.get("reply_markup") and f"ap:{n}:" in json.dumps(c.params["reply_markup"])],
            15, f"the request #{n} to be shown")[0]
        wait_answer(bridge, tg, tap(tg, msg.result["message_id"], f"ap:{n}:{nonce}:y", text=msg.params["text"]))
        self.tools.wait_request("approvals.decide", where=lambda s: s.request.get("id") == n, timeout=15)


def run_file_path(ct: ContractEnv, run_id: str, name: str = "w", profile: str = "main") -> Path:
    """Where the engine writes the log of one run (for the dashboard): data/watch-runs/PROFILE/NAME/YYYYMM/RUN_ID.json."""
    return ct.root / "data" / "watch-runs" / profile / name / run_id[:6] / f"{run_id}.json"


def read_run_file(ct: ContractEnv, run_id: str, name: str = "w") -> dict:
    return json.loads(run_file_path(ct, run_id, name).read_text("utf-8"))


def wait_run_file(bridge, ct: ContractEnv, run_id: str, name: str = "w", status: str | None = None, timeout: float = 15.0) -> dict:
    """The run file once it is written (the engine writes it just after the run's last row), with this status if given."""
    def got():
        try:
            data = read_run_file(ct, run_id, name)
        except (OSError, ValueError):
            return None
        return data if status is None or data.get("status") == status else None
    return bridge.wait_for(got, timeout, f"the run file of {run_id}")
