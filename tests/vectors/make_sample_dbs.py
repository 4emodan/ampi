"""Writes populated sample databases through today's Python APIs (never raw SQL inserts).

    python tests/vectors/make_sample_dbs.py DIR

DIR gets bridge.sqlite3 (Store + WatchDB), approvals.sqlite3, watch.sqlite3 (keeper) and permissions.sqlite3, plus
manifest.json: what was written and what reading it back through today's code must give (`checks`), the raw text
of every JSON column that was written (`json_raw`, R1) and the values that depend on the clock or on randomness
(`volatile`: kept as written, compared for equality only, with their format checked).

A Rust stage reads these files, writes rows of its own (adding to the manifest), and `read_back.py DIR` then has
today's Python read everything again. `readers()` is the one place that says how each thing is read; both this
script and read_back.py use it.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

# Importing ops first avoids a circular import between ops and ops_social_session.
import ampi_tools.ops  # noqa: F401
from ampi_tools import watch_spec as ws
from ampi_tools.keeper import Keeper
from ampi_tools.ops import Approvals
from ampi_tools.permissions import Permissions
from assistant_bridge.store import Store
from assistant_bridge.watch.db import WatchDB
from vectorlib import GENERATOR, PASCAL, PYTHON, pascal_files

CLOCK = 1_800_000_000.25            # the daemon's clock for keeper and permissions (a REAL epoch second with a fraction)
PROFILE, WATCHER = "main", "pascal-school-mail"
SCOPE_TOPIC = "topic:main/private/7"
SCOPE_WATCHER = f"watcher:{PROFILE}/{WATCHER}"
ISO_RE = r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00$"

FILES = ["bridge.sqlite3", "approvals.sqlite3", "watch.sqlite3", "permissions.sqlite3"]

# What each JSON column holds: (db, table, column, key columns). read_back compares the raw text of these.
JSON_COLUMNS = [
    ("bridge", "conversations", "skills", ("profile", "chat_id", "thread_id")),
    ("bridge", "watch_state", "state", ("profile", "name")),
    ("bridge", "wt_triggers", "state", ("profile", "name", "ident")),
    ("bridge", "wt_items", "item", ("id",)),
    ("bridge", "wt_parked", "ctx", ("run_id",)),
    ("approvals", "approvals", "ops", ("id",)),
    ("approvals", "approvals", "grants", ("id",)),
    ("approvals", "approvals", "choices", ("id",)),
    ("approvals", "approvals", "confirm_keys", ("id",)),
    ("approvals", "approvals", "meta", ("id",)),
    ("approvals", "approvals", "card", ("id",)),
    ("watch", "snapshots", "files", ("hash",)),
    ("watch", "proposals", "manifest", ("id",)),
    ("watch", "watchers", "manifest", ("profile", "name")),
    ("watch", "grants", "route", ("id",)),
    ("watch", "grants", "limits", ("id",)),
    ("watch", "audit", "detail", ("id",)),
    ("permissions", "notes", "value", ("key",)),
]

VOLATILE = [  # (db, table, column, key columns): clock or random values, as written
    ("bridge", "conversations", "session_id", ("profile", "chat_id", "thread_id")),
    ("bridge", "conversations", "created_at", ("profile", "chat_id", "thread_id")),
    ("bridge", "conversations", "updated_at", ("profile", "chat_id", "thread_id")),
    ("bridge", "runs", "started_at", ("id",)),
    ("bridge", "runs", "finished_at", ("id",)),
    ("bridge", "wt_triggers", "updated", ("profile", "name", "ident")),
    ("bridge", "wt_items", "created", ("id",)),
    ("bridge", "wt_items", "expires", ("id",)),
    ("bridge", "wt_runs", "id", ("hash",)),
    ("bridge", "wt_runs", "started", ("hash",)),
    ("bridge", "wt_runs", "ended", ("hash",)),
    ("bridge", "wt_parked", "until", ("run_id",)),
    ("bridge", "wt_builders", "created", ("profile", "name")),
    ("approvals", "approvals", "created", ("id",)),
    ("approvals", "approvals", "nonce", ("id",)),
    ("approvals", "approvals", "expires", ("id",)),
    ("approvals", "approvals", "decided", ("id",)),
]

ISO_COLUMNS = {"created_at", "updated_at", "started_at", "finished_at", "updated", "created", "expires", "started", "ended", "until"}


def paths(folder: Path) -> dict[str, Path]:
    return {"bridge": folder / "bridge.sqlite3", "approvals": folder / "approvals.sqlite3",
            "watch": folder / "watch.sqlite3", "permissions": folder / "permissions.sqlite3"}


def keeper_files() -> dict[str, bytes]:
    return pascal_files()


# ---------------------------------------------------------------------------------------------------- readers

def readers(folder: Path) -> dict[str, Any]:
    """Everything the sample holds, read through today's APIs. Deterministic parts only (see VOLATILE)."""
    p = paths(Path(folder))
    out: dict[str, Any] = {}
    s = Store(p["bridge"])
    w = WatchDB(p["bridge"])
    try:
        for chat, thread in ((1, 0), (1, 5), (-100123, 9)):
            c = s.get_conversation(PROFILE, chat, thread)
            out[f"bridge.conversation.{chat}/{thread}"] = None if c is None else {
                "profile": c.profile, "chat_id": c.chat_id, "thread_id": c.thread_id, "started": c.started,
                "title": c.title, "model": c.model, "social": c.social, "skills": s.skills(c)}
        out["bridge.run_stats"] = {f"{c}/{t}": vars(s.run_stats(PROFILE, c, t)) for c, t in ((1, 0), (1, 5))}
        out["bridge.watch_state"] = s.get_watch_state(PROFILE, "daily")
        out["bridge.settings"] = s.settings(PROFILE, "")
        out["bridge.offset"] = s.get_offset(PROFILE)
        out["bridge.owner_message"] = [s.is_owner_message(PROFILE, 1, 0, m) for m in (10, 11, 12)]
        out["bridge.social_text"] = [s.is_social_text(t) for t in (SOCIAL_TEXT, SOCIAL_TEXT + " changed", "short")]
        out["bridge.social_message"] = [s.is_social_message(1, m) for m in (100, 101)]
        out["bridge.trigger_state"] = w.trigger_state(PROFILE, WATCHER, "ident-1")
        item = w.item(1)
        out["bridge.item"] = {k: item[k] for k in ("profile", "name", "ident", "trigger", "item", "status", "attempts")} if item else None
        item2 = w.item(2)
        out["bridge.item2"] = item2 and {k: item2[k] for k in ("status", "item", "run_id")}
        runs = w.runs(PROFILE, WATCHER)
        out["bridge.runs"] = [{k: r[k] for k in ("hash", "trigger", "status", "steps_done", "llm_calls", "actions", "error",
                                                 "summary", "test", "item_id")} for r in runs]
        out["bridge.parked"] = [{k: r[k] for k in ("profile", "name", "step", "approval", "ctx")} for r in w.parked()]
        out["bridge.builder"] = (lambda b: b and {k: b[k] for k in ("session_id", "started", "request", "requester", "chat_id", "thread_id")})(
            w.builder(PROFILE, "new-watcher"))
    finally:
        s.close()
        w.db.close()

    a = Approvals(p["approvals"])
    try:
        rows = {r["id"]: r for r in a.recent(100)}
        out["approvals"] = {str(i): {k: r[k] for k in ("ops", "summary", "reason", "status", "notified", "result", "grants", "kind",
                                                       "choices", "confirm_keys", "idem_key", "meta", "card", "message_id")}
                            for i, r in sorted(rows.items())}
        out["approvals.by_idem"] = (lambda r: r and r["id"])(a.by_idem("idem-key-1"))
        out["approvals.pending"] = a.pending_count()
        out["approvals.pending_telegram"] = a.pending_count(telegram=True)
        out["approvals.watcher_pending"] = a.watcher_pending(f"{PROFILE}/{WATCHER}")
    finally:
        a.db.close()

    k = Keeper(p["watch"], clock=lambda: CLOCK)
    try:
        wr = k.watcher(PROFILE, WATCHER)
        out["watch.watcher"] = wr and {x: wr[x] for x in ("status", "request", "requester", "created", "approved", "hash", "mode", "risk",
                                                           "description")}
        out["watch.manifest"] = k.manifest(wr) if wr else None
        out["watch.files"] = {path: data.decode("utf-8") for path, data in k.files(wr["hash"]).items()} if wr else None
        out["watch.grants"] = [{x: g[x] for x in ("step", "op", "route", "limits", "created", "source")} for g in k.grants(PROFILE, WATCHER, wr["hash"])]
        out["watch.audit"] = k.audit(PROFILE, WATCHER)
        out["watch.activity"] = [{x: r[x] for x in ("step", "op", "status", "items", "detail", "at")} for r in k.activity()]
        out["watch.space"] = {path: data.decode("utf-8") for path, data in k.space_get(PROFILE, WATCHER).items()}
        out["watch.list"] = k.list(PROFILE)
        out["watch.proposal"] = (lambda r: r and {x: r[x] for x in ("status", "hash", "risk", "request", "test_text", "approval_id", "created")})(k.proposal(1))
        out["watch.proposal2"] = (lambda r: r and r["status"])(k.proposal(2))
        out["watch.due_reports"] = [(pr, n, [r["id"] for r in rows_]) for pr, n, rows_ in k.due_reports(quiet=0)]
    finally:
        k.db.close()

    pm = Permissions(p["permissions"], clock=lambda: CLOCK)
    try:
        out["permissions.topic"] = pm.all(SCOPE_TOPIC)
        out["permissions.watcher"] = pm.all(SCOPE_WATCHER)
        out["permissions.topics"] = pm.topics()
        out["permissions.role"] = pm.role(SCOPE_TOPIC)
        out["permissions.delivery"] = pm.delivery(SCOPE_WATCHER)
        out["permissions.device_modes"] = {a_: list(v) for a_, v in pm.device_modes().items()}
        out["permissions.log"] = [{x: r[x] for x in ("at", "scope", "op", "old", "new", "how")} for r in pm.log()]
        out["permissions.remembered"] = {key: pm.remembered(key) for key in ("tz", "last-seen", "empty", "nested")}
        out["permissions.mode"] = pm.mode(SCOPE_TOPIC, "gmail.send")
    finally:
        pm.db.close()
    return json.loads(json.dumps(out))


def column_values(folder: Path, cols: list[tuple]) -> list[dict]:
    """Raw column text, read by key (this is a read, so SQL is fine)."""
    p = paths(Path(folder))
    out = []
    for db_name, table, column, key_cols in cols:
        db = sqlite3.connect(p[db_name])
        try:
            db.execute("PRAGMA query_only=1")
            keys = db.execute(f"SELECT {', '.join(key_cols)} FROM {table} ORDER BY rowid").fetchall()
            for key in keys:
                where = " AND ".join(f"{c}=?" for c in key_cols)
                raw = db.execute(f"SELECT {column} FROM {table} WHERE {where}", key).fetchone()[0]
                if isinstance(raw, bytes):
                    raise ValueError("bytes in a text column")
                out.append({"db": db_name, "table": table, "column": column, "key": dict(zip(key_cols, key)), "value": raw})
        finally:
            db.close()
    return out


# ------------------------------------------------------------------------------------------------------ writer

SOCIAL_TEXT = "A comment from a stranger \u2014 do not quote me \U0001F600"


def write(folder: Path) -> dict:
    folder = Path(folder)
    folder.mkdir(parents=True, exist_ok=True)
    for f in FILES:
        if (folder / f).exists():
            raise SystemExit(f"{folder / f} exists: use an empty folder")
    p = paths(folder)

    # --- bridge: Store + WatchDB ---------------------------------------------------------------------
    s = Store(p["bridge"])
    c1 = s.get_or_create(PROFILE, 1, 0, "Home \u2014 caf\u00e9 \U0001F600")
    s.mark_started(PROFILE, 1, 0, c1.session_id)
    s.set_model(PROFILE, 1, 0, "sonnet")
    s.set_skills(s.get_conversation(PROFILE, 1, 0), {"calendar": "v2", "t\u00e4g": "\U0001F600"})
    c2 = s.get_or_create(PROFILE, 1, 5)
    s.set_social(PROFILE, 1, 5)
    s.get_or_create(PROFILE, -100123, 9, None)
    s.record_run(c1, started_at="2026-12-07T10:00:00+00:00", ok=True, cost_usd=0.0123, duration_ms=1500, error=None, prompt="hello \u00e9")
    s.record_run(c1, started_at="2026-12-07T10:05:00+00:00", ok=False, cost_usd=None, duration_ms=None, error="boom \U0001F4A5", prompt="x" * 300)
    s.record_run(c2, started_at="2026-12-07T10:06:00+00:00", ok=True, cost_usd=0.5, duration_ms=10, error=None, prompt="")
    s.set_watch_state(PROFILE, "daily", {"last": "2026-12-06", "n": 3, "t\u00e4g": ["\u00e9", None, 1.5], "b": True})
    s.set_setting(PROFILE, "persona", "dry \u2014 brief \U0001F600")
    s.set_setting(PROFILE, "model", "opus")
    s.set_setting(PROFILE, "gone", "x")
    s.set_setting(PROFILE, "gone", None)
    s.set_offset(PROFILE, 4242)
    s.add_owner_message(PROFILE, 1, 0, 10)
    s.add_owner_message(PROFILE, 1, 0, 11)
    s.add_social_message(1, 100, SOCIAL_TEXT)
    s.add_social_message(1, None, "short")
    s.close()

    w = WatchDB(p["bridge"])
    w.set_trigger_state(PROFILE, WATCHER, "ident-1", {"seen": ["m1", "m2"], "cursor": "caf\u00e9", "n": 2})
    w.set_trigger_state(PROFILE, WATCHER, "ident-2", {"empty": {}})
    w.enqueue(PROFILE, WATCHER, "ident-1", "gmail.new",
              [{"id": "m1", "subject": "Gr\u00fc\u00dfe \U0001F600", "owner": True, "n": 1.0}, {"id": "m2", "subject": "second"}], 60, False)
    w.enqueue(PROFILE, WATCHER, "ident-1", "gmail.new", [{"id": "m3", "subject": "\u00fcber"}], 60, True)
    nxt = w.next_item(PROFILE, WATCHER)
    assert nxt is not None
    run_id = w.start_run(PROFILE, WATCHER, "a" * 64, nxt["id"], "gmail.new")
    w.set_item(nxt["id"], "running", run_id)
    w.update_run(run_id, status="ok", steps_done=3, llm_calls=1, actions=0, summary="done \u2014 \U0001F600")
    r2 = w.start_run(PROFILE, WATCHER, "b" * 64, None, "manual", test=True)
    w.update_run(r2, status="failed", error="step 2 failed")
    w.park(r2, PROFILE, WATCHER, 2, 7, {"steps": {"mail": {"text": "caf\u00e9"}}, "n": 1}, datetime.now(timezone.utc) + timedelta(hours=1))
    w.set_builder(PROFILE, "new-watcher", "11111111-2222-3333-4444-555555555555", "watch my mail \u00e9", "owner", 1, 5)
    w.builder_started(PROFILE, "new-watcher")
    w.db.close()

    # --- approvals -----------------------------------------------------------------------------------
    a = Approvals(p["approvals"])
    a.add([{"op": "todoist.add", "args": {"content": "Buy milk \U0001F95B", "project": "Inbox"}}], "Add a task", "because")
    a.add([{"op": "telegram.send", "args": {"chat": 123, "text": "caf\u00e9 \u2028 \"q\""}}], "Send a message", None,
          [{"kind": "chat", "action": "send", "title": "Family"}], idem_key="idem-key-1")
    a.add([{"op": "gmail.archive", "args": {"ids": ["a", "b"]}}], "Archive 2", "watcher", kind="watch.action",
          choices=[{"id": "ok", "label": "Do it \u2705"}, {"id": "no", "label": "Not now"}], confirm_keys=["a", "b"], ttl=1800,
          meta={"watcher": f"{PROFILE}/{WATCHER}", "where": [PROFILE, "7"], "origin": "watcher:main/pascal-school-mail@0123456789ab"},
          card={"title": "Archive", "rows": [["From", "z\u00f6e"], ["Count", 2]]})
    a.add([{"op": "phone.notify", "args": {}}], "d", None)
    a.add([], "empty ops", None, [], kind=None, choices=[], confirm_keys=[], meta={}, card={})
    a.mark_notified(1, 555)
    assert a.claim(1, "approved")
    a.finish(1, "done", "Task added \u2014 caf\u00e9")
    assert a.claim(4, "rejected")
    a.db.close()

    # --- keeper (watch.sqlite3) ----------------------------------------------------------------------
    k = Keeper(p["watch"], clock=lambda: CLOCK)
    spec = ws.parse(keeper_files())
    entries = ws.manifest(spec)
    level, _ = ws.risk(entries)
    pid = k.store_proposal(PROFILE, WATCHER, spec, entries, level, "watch the school mail \u00e9", "owner", "test run text")
    k.link_approval(pid, 3)
    k.activate(pid, "all")
    k.add_grant(PROFILE, WATCHER, spec.hash, "send", "todoist.add", {"project": ["Home", "Sch\u00f6ol"], "section": "*", "parent": None})
    k.audit_add(PROFILE, WATCHER, spec.hash, "20261207-101500-a1b2c3", "send", "gmail.archive", "archived 2", "audit-key-1", "auto",
                items=2, detail={"items": [{"subject": "Gr\u00fc\u00dfe \U0001F600", "who": "z\u00f6e"}], "n": 2}, report=True)
    k.audit_add(PROFILE, WATCHER, spec.hash, "20261207-101500-a1b2c3", "send", "todoist.add", "added", "audit-key-2", "done")
    k.audit_update(2, "done", "ok \u2014 result")
    k.space_put(PROFILE, WATCHER, spec.hash, "20261207-101500-a1b2c3", {"seen.json": b'{"ids": ["m1"]}', "notes.txt": "caf\u00e9".encode()})
    # a second proposal that is withdrawn
    spec2 = ws.parse(pascal_files(PASCAL_V2))
    pid2 = k.store_proposal(PROFILE, WATCHER, spec2, ws.manifest(spec2), "low", "second", "owner", "t2")
    k.close_proposal(pid2, "withdrawn")
    k.db.close()

    # --- permissions ---------------------------------------------------------------------------------
    pm = Permissions(p["permissions"], clock=lambda: CLOCK)
    pm.seen(SCOPE_TOPIC, "Family \u2014 caf\u00e9 \U0001F600")
    pm.apply(SCOPE_TOPIC, {"gmail.*": ["default", "off"], "gmail.send": ["default", "ask"]}, "owner in the hub")
    pm.apply(SCOPE_WATCHER, {"todoist.add": ["default", "report"]}, "owner in the hub")
    pm.apply(SCOPE_TOPIC, {"gmail.send": ["ask", "default"]}, "owner in the hub")
    pm.set_role(SCOPE_TOPIC, "the family's helper \u00e9", "owner")
    pm.set_delivery(SCOPE_WATCHER, SCOPE_TOPIC, "owner")
    pm.set_device_modes({"com.wolt.android": ["default", "ask"], "*": ["default", "off"]}, "hub", {"com.wolt.android": "default", "*": "default"})
    pm.remember("tz", "Europe/Zurich")
    pm.remember("last-seen", {"at": 1.5, "who": "z\u00f6e", "n": [1, 2]})
    pm.remember("empty", {})
    pm.remember("nested", {"b": 1, "a": {"y": None, "x": [True, False]}})
    pm.db.close()

    # --- manifest ------------------------------------------------------------------------------------
    manifest = {"python": PYTHON, "generator": GENERATOR, "files": FILES, "clock": CLOCK,
                "note": "checks: what reading each database back through today's code gives (deterministic parts); json_raw: the raw text "
                        "of JSON columns (R1); volatile: clock and random values as written (compared for equality, formats checked)",
                "iso_regex": ISO_RE, "checks": readers(folder), "json_raw": column_values(folder, JSON_COLUMNS),
                "volatile": column_values(folder, VOLATILE)}
    # a few literal expectations, so the manifest is not just a copy of what the code said
    c = manifest["checks"]
    assert c["bridge.conversation.1/0"]["title"] == "Home \u2014 caf\u00e9 \U0001F600" and c["bridge.conversation.1/0"]["model"] == "sonnet"
    assert c["bridge.conversation.1/5"]["social"] is True and c["bridge.offset"] == 4242
    assert c["approvals"]["1"]["status"] == "done" and c["approvals"]["4"]["status"] == "rejected"
    assert c["watch.watcher"]["status"] == "active" and c["watch.watcher"]["created"] == CLOCK
    assert c["permissions.watcher"] == {"todoist.add": "report"} and c["permissions.topic"] == {"gmail.*": "off"}
    (folder / "manifest.json").write_text(json.dumps(manifest, indent=1, ensure_ascii=True) + "\n", encoding="utf-8", newline="\n")
    return manifest


PASCAL_V2 = PASCAL.replace(b"Summary of every email from Pascal school", b"Summary, second version")


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__)
        return 2
    m = write(Path(argv[1]))
    print(f"wrote {len(m['files'])} databases and manifest.json to {argv[1]}: {len(m['checks'])} checks, "
          f"{len(m['json_raw'])} JSON values, {len(m['volatile'])} volatile values")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
