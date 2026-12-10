"""R1: every SQLite column that holds json.dumps text, and which of them SQL or Python search as text.

`json_columns.json` is generated from COLUMNS (gen_vectors.py) and checked against the source by
test_json_columns.py: each writer line must still contain a json.dumps call and each searched line its pattern,
so a moved or changed writer fails a test instead of silently invalidating this list.

`text_searched` columns are the dangerous ones: LIKE '%"op": "telegram.%' only works because json.dumps writes
`": "` and `", "` with ensure_ascii=True and keeps insertion order. A port must write the same bytes. The other
columns are parsed by json.loads on read, but must still be read back by Python (and vice versa), so they are
listed with their kwargs too. Line numbers are of the tree this file was written against.
"""

from __future__ import annotations

import json
from pathlib import Path

from vectorlib import GENERATOR, HERE, PYTHON

ROOT = HERE.parent.parent

D = "json.dumps defaults (separators ', ' and ': ', ensure_ascii=True, insertion key order)"
NA = {"ensure_ascii": False}


def col(db, table, column, writers, dumps_kwargs, searched=(), search="", note=""):
    return {"db": db, "table": table, "column": column, "writer": writers[0], "also_written_at": list(writers[1:]),
            "dumps_kwargs": dumps_kwargs, "text_searched": bool(searched), "searched_at": list(searched),
            "search": search, "note": note}


COLUMNS = [
    # --- approvals.sqlite3 (ampi-tools) ---------------------------------------------------------------
    col("approvals.sqlite3", "approvals", "ops", ["src/ampi_tools/ops.py:1326"], {},
        ["src/ampi_tools/ops.py:1354", "src/ampi_tools/ops.py:1362", "src/ampi_tools/ops_attach.py:102", "src/ampi_tools/server.py:1680"],
        "SQL LIKE '%\"op\": \"telegram.%' (expiry, pending count); LIKE '%\"<attach op>\"%' (file sweep); Python substring "
        "f'\"op\": \"{k}' in row['ops'] for phone./checkout.flow/checkout.submit/todoist.attach (_may_see)",
        "the list of {op, args}; the search patterns depend on `\"op\": \"` with one space after the colon"),
    col("approvals.sqlite3", "approvals", "grants", ["src/ampi_tools/ops.py:1327"], {}),
    col("approvals.sqlite3", "approvals", "choices", ["src/ampi_tools/ops.py:1327"], {}),
    col("approvals.sqlite3", "approvals", "confirm_keys", ["src/ampi_tools/ops.py:1328"], {}),
    col("approvals.sqlite3", "approvals", "meta", ["src/ampi_tools/ops.py:1329", "src/ampi_tools/server.py:775"], {}, [],
        "", "read with json.loads; kind='watch.action' rows are matched through meta['watcher'] in Python after loading"),
    col("approvals.sqlite3", "approvals", "card", ["src/ampi_tools/ops.py:1329"], {}),
    # --- watch.sqlite3 (keeper) -----------------------------------------------------------------------
    col("watch.sqlite3", "snapshots", "files", ["src/ampi_tools/keeper.py:210"], {}, [], "",
        "{path: base64}; the snapshot is re-hashed after loading, the text itself is never compared"),
    col("watch.sqlite3", "proposals", "manifest", ["src/ampi_tools/keeper.py:214"], {}, [], "",
        "copied byte for byte into watchers.manifest on activation (keeper.py:250)"),
    col("watch.sqlite3", "watchers", "manifest", ["src/ampi_tools/keeper.py:250"], {}, [], "",
        "text of proposals.manifest, not re-dumped"),
    col("watch.sqlite3", "grants", "route", ["src/ampi_tools/keeper.py:258", "src/ampi_tools/keeper.py:310"], {}, [], "",
        "loaded and compared as a value (route_fits), never as text"),
    col("watch.sqlite3", "grants", "limits", ["src/ampi_tools/keeper.py:259"], {}, [], "", "NULL, or json.dumps(null) when a grant has no limits"),
    col("watch.sqlite3", "audit", "detail", ["src/ampi_tools/keeper.py:328"], NA),
    # --- bridge.sqlite3 (Store and WatchDB share the file) --------------------------------------------
    col("bridge.sqlite3", "conversations", "skills", ["src/assistant_bridge/store.py:188"], {}),
    col("bridge.sqlite3", "watch_state", "state", ["src/assistant_bridge/store.py:284"], {}),
    col("bridge.sqlite3", "wt_triggers", "state", ["src/assistant_bridge/watch/db.py:75"], {}),
    col("bridge.sqlite3", "wt_items", "item", ["src/assistant_bridge/watch/db.py:93", "src/assistant_bridge/watch/db.py:142"], NA),
    col("bridge.sqlite3", "wt_parked", "ctx", ["src/assistant_bridge/watch/db.py:217"], NA),
    # --- permissions.sqlite3 / telegram.sqlite3 -------------------------------------------------------
    col("permissions.sqlite3", "notes", "value", ["src/ampi_tools/permissions.py:237"], {}),
    col("telegram.sqlite3", "writes", "message_ids", ["src/ampi_tools/ops_telegram.py:293"], {}),
]

# SQL LIKE on a non-JSON column that looks similar, listed so nobody mistakes it for one:
NOT_JSON_LIKE = [
    {"at": "src/ampi_tools/ops.py:1360", "what": "kind NOT LIKE 'watch.%' (approvals.kind, plain text)"},
    {"at": "src/ampi_tools/permissions.py:219", "what": "scope LIKE 'topic:%' (settings.scope, plain text)"},
]

LINE_PATTERNS = {  # what each "searched_at" line must contain
    "src/ampi_tools/ops.py:1354": "ops LIKE",
    "src/ampi_tools/ops.py:1362": "ops LIKE",
    "src/ampi_tools/ops_attach.py:102": "ops LIKE",
    "src/ampi_tools/server.py:1680": "\"op\": ",
}


def line_of(ref: str) -> str:
    path, _, number = ref.rpartition(":")
    return (ROOT / path).read_text(encoding="utf-8").splitlines()[int(number) - 1]


def write() -> None:
    doc = {"python": PYTHON, "generator": GENERATOR,
           "function": "json.dumps text of SQLite JSON columns (R1)", "source": "see each column's writer",
           "default_dumps": D, "columns": COLUMNS, "not_json_like": NOT_JSON_LIKE}
    (HERE / "json_columns.json").write_text(json.dumps(doc, indent=1, ensure_ascii=True) + "\n", encoding="utf-8", newline="\n")
    print(f"json_columns.json: {len(COLUMNS)} columns")


if __name__ == "__main__":
    write()
