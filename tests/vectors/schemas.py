"""R10: database structure pins. Structure is compared, never the CREATE text.

`describe_db(path)` reads a SQLite file and returns, per table: PRAGMA table_xinfo rows in column order, the
indexes (index_list plus index_xinfo, and the predicate of a partial index), foreign keys, and whether the table
is AUTOINCREMENT; plus user_version and journal_mode for the file. `create_fresh(name, folder)` builds each of
today's databases with today's constructor. `schemas/<db>.json` pins the result. The `sqlite_master` text sits
under "info" and is not compared.

Connection settings are facts of how today's code opens the file, not properties of the file; they are
recorded under "connection" (read from the live connection) and compared too, so a Rust port knows them:
Python's sqlite3 module sets a 5 s busy timeout and opens a transaction implicitly before INSERT/UPDATE
(isolation_level ''), except where the code passes isolation_level=None (flows, vault: autocommit).
"""

from __future__ import annotations

import json
import re
import sqlite3
from pathlib import Path
from typing import Any, Callable

from vectorlib import GENERATOR, HERE, PYTHON

SCHEMA_DIR = HERE / "schemas"

XINFO_KEYS = ("cid", "name", "type", "notnull", "dflt_value", "pk", "hidden")
INDEX_XINFO_KEYS = ("seqno", "cid", "name", "desc", "coll", "key")
FK_KEYS = ("id", "seq", "table", "from", "to", "on_update", "on_delete", "match")


def describe_db(path: Path | str) -> dict:
    """Structure of the database file at `path` (read only; nothing is created or changed)."""
    if not Path(path).exists():
        raise FileNotFoundError(path)
    db = sqlite3.connect(str(path))
    db.execute("PRAGMA query_only=1")
    try:
        master = db.execute("SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name").fetchall()
        tables: dict[str, Any] = {}
        sequence = False
        for typ, name, _, sql in master:
            if typ != "table":
                continue
            if name == "sqlite_sequence":
                sequence = True
                continue
            cols = [dict(zip(XINFO_KEYS, r)) for r in db.execute(f'PRAGMA table_xinfo("{name}")')]
            indexes = []
            for row in db.execute(f'PRAGMA index_list("{name}")').fetchall():
                iname, unique, origin, partial = row[1], row[2], row[3], row[4]
                xinfo = [dict(zip(INDEX_XINFO_KEYS, r)) for r in db.execute(f'PRAGMA index_xinfo("{iname}")')]
                isql = db.execute("SELECT sql FROM sqlite_master WHERE type='index' AND name=?", (iname,)).fetchone()
                where = None
                if partial and isql and isql[0]:
                    m = re.search(r"\bWHERE\b(.*)$", isql[0], re.S | re.I)
                    where = " ".join(m.group(1).split()) if m else None
                indexes.append({"name": iname, "unique": bool(unique), "origin": origin, "partial": bool(partial),
                                "where": where, "columns": xinfo})
            indexes.sort(key=lambda i: i["name"])
            fks = [dict(zip(FK_KEYS, r)) for r in db.execute(f'PRAGMA foreign_key_list("{name}")')]
            tables[name] = {"columns": cols, "indexes": indexes, "foreign_keys": fks,
                            "autoincrement": bool(re.search(r"\bAUTOINCREMENT\b", sql or "", re.I)),
                            "without_rowid": bool(re.search(r"\bWITHOUT\s+ROWID\b", sql or "", re.I))}
        return {
            "user_version": db.execute("PRAGMA user_version").fetchone()[0],
            "journal_mode": db.execute("PRAGMA journal_mode").fetchone()[0],
            "uses_sqlite_sequence": sequence,
            "tables": tables,
            "info": {"sqlite_master": [[t, n, s] for t, n, _, s in master]},
        }
    finally:
        db.close()


def compared(described: dict) -> dict:
    """The part of describe_db's result that is pinned (everything but "info")."""
    return {k: v for k, v in described.items() if k != "info"}


def connection_facts(db: sqlite3.Connection) -> dict:
    return {"synchronous": db.execute("PRAGMA synchronous").fetchone()[0],
            "foreign_keys": db.execute("PRAGMA foreign_keys").fetchone()[0],
            "busy_timeout_ms": db.execute("PRAGMA busy_timeout").fetchone()[0],
            "isolation_level": db.isolation_level}


# ------------------------------------------------------------------------------------------- constructors
# Each returns (path of the database file, [live connections of the code that opened it], close function).

def _bridge(folder: Path):
    from assistant_bridge.store import Store
    from assistant_bridge.watch.db import WatchDB
    path = folder / "bridge.sqlite3"
    s, w = Store(path), WatchDB(path)
    return path, {"Store": s._db, "WatchDB": w.db}, [s._db.close, w.db.close]


def _approvals(folder: Path):
    import ampi_tools.ops  # noqa: F401
    from ampi_tools.ops import Approvals
    path = folder / "approvals.sqlite3"
    a = Approvals(path)
    return path, {"Approvals": a.db}, [a.db.close]


def _keeper(folder: Path):
    import ampi_tools.ops  # noqa: F401
    from ampi_tools.keeper import Keeper
    path = folder / "watch.sqlite3"
    k = Keeper(path)
    return path, {"Keeper": k.db}, [k.db.close]


def _telegram(folder: Path):
    import ampi_tools.ops  # noqa: F401
    from ampi_tools.ops_telegram import TelegramStore
    path = folder / "telegram.sqlite3"
    t = TelegramStore(path)
    return path, {"TelegramStore": t.db}, [t.db.close]


def _permissions(folder: Path):
    import ampi_tools.ops  # noqa: F401
    from ampi_tools.permissions import Permissions
    path = folder / "permissions.sqlite3"
    p = Permissions(path)
    return path, {"Permissions": p.db}, [p.db.close]


def _vault(folder: Path):
    import ampi_tools.ops  # noqa: F401
    from ampi_tools.vault import Vault
    v = Vault(folder)
    return folder / "vault.sqlite3", {"Vault": v.db}, [v.db.close]


def _flows(folder: Path):
    import ampi_tools.ops  # noqa: F401
    from ampi_tools.ops_flow import Journal
    path = folder / "flows.sqlite3"
    j = Journal(path)
    return path, {"Journal": j.db}, [j.db.close]


DATABASES: dict[str, Callable] = {
    "bridge": _bridge, "approvals": _approvals, "watch": _keeper, "telegram": _telegram,
    "permissions": _permissions, "vault": _vault, "flows": _flows,
}

FILENAMES = {"bridge": "bridge.sqlite3", "approvals": "approvals.sqlite3", "watch": "watch.sqlite3",
             "telegram": "telegram.sqlite3", "permissions": "permissions.sqlite3", "vault": "vault.sqlite3",
             "flows": "flows.sqlite3"}

OWNERS = {
    "bridge": "assistant_bridge (Store and WatchDB open the same file, db_path in the bridge config, default data/bridge.sqlite3)",
    "approvals": "ampi-tools daemon (ops.py Approvals)",
    "watch": "ampi-tools daemon (keeper.py Keeper)",
    "telegram": "ampi-tools daemon (ops_telegram.py TelegramStore)",
    "permissions": "ampi-tools daemon (permissions.py Permissions)",
    "vault": "ampi-tools daemon (vault.py Vault; the personal-info entries themselves are in vault.json, not here)",
    "flows": "ampi-tools daemon (ops_flow.py Journal; opened with PRAGMA synchronous=FULL and isolation_level=None)",
}

SAMPLE_DBS = ("bridge", "approvals", "watch", "permissions")  # ported to Rust; the others stay Python (R10)


def create_fresh(name: str, folder: Path) -> dict:
    """Creates database `name` in `folder` with today's code; returns its pinned description."""
    path, conns, closers = DATABASES[name](folder)
    try:
        connection = {label: connection_facts(c) for label, c in conns.items()}
    finally:
        for close in closers:
            close()
    return {"describe": describe_db(path), "connection": connection}


def pin_doc(name: str, fresh: dict) -> dict:
    return {"python": PYTHON, "generator": GENERATOR, "database": FILENAMES[name], "owner": OWNERS[name],
            "created_by": "today's constructor on an empty folder",
            "structure": compared(fresh["describe"]), "connection": fresh["connection"],
            "documented_facts": [
                "no WAL: the default rollback journal (journal_mode delete)",
                "foreign keys are not used and PRAGMA foreign_keys stays off",
                "flows: `PRAGMA synchronous=FULL` is set on the connection, not a property of the file; the other databases "
                "use the SQLite default (also FULL, 2); a port must keep FULL on flows",
                "bridge timestamps are ISO-8601 UTC text `YYYY-MM-DDTHH:MM:SS+00:00`; the tools daemon's are REAL epoch seconds",
            ],
            "info": fresh["describe"]["info"]}


def write_all() -> None:
    import tempfile
    SCHEMA_DIR.mkdir(exist_ok=True)
    for name in DATABASES:
        with tempfile.TemporaryDirectory() as tmp:
            fresh = create_fresh(name, Path(tmp))
        text = json.dumps(pin_doc(name, fresh), indent=1, ensure_ascii=True) + "\n"
        (SCHEMA_DIR / f"{name}.json").write_text(text, encoding="utf-8", newline="\n")
        print(f"schemas/{name}.json: {len(fresh['describe']['tables'])} tables")


if __name__ == "__main__":
    write_all()
