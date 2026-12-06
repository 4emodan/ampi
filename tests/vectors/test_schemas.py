"""R10: today's code creates exactly the pinned structure, and upgrades older databases to it.

Pins live in tests/vectors/schemas/<db>.json (regenerate with gen_vectors.py on 3.12.3). Only structure is compared
(columns in order, indexes, foreign keys, AUTOINCREMENT, user_version, journal_mode, connection settings); the
sqlite_master text is "info".

Upgrade paths: Store, Approvals, Keeper and TelegramStore add columns with ALTER TABLE on open. Each test builds
the oldest shape the code still knows (its own CREATE minus the columns it adds later), puts a row in it, opens it
with today's code and requires the same structure as a fresh database. Column order after ALTER: every ALTER list
runs in the order the columns were added, and the CREATE statements hold the oldest shape, so the upgraded order
equals the fresh order (the fresh path runs the same ALTERs). A port must accept a database in either state, and
must append added columns at the end, in that order.
"""

from __future__ import annotations

import json
import re
import sqlite3

import pytest
import schemas

NAMES = sorted(schemas.DATABASES)


def pin(name: str) -> dict:
    return json.loads((schemas.SCHEMA_DIR / f"{name}.json").read_text(encoding="utf-8"))


def roundtrip(x):
    return json.loads(json.dumps(x))


def test_every_database_has_a_pin():
    assert sorted(p.stem for p in schemas.SCHEMA_DIR.glob("*.json")) == NAMES


@pytest.mark.parametrize("name", NAMES)
def test_fresh_database_matches_pin(name, tmp_path):
    fresh = schemas.create_fresh(name, tmp_path)
    p = pin(name)
    assert p["python"] == "3.12.3" and p["generator"] == "tests/vectors/gen_vectors.py"
    assert (tmp_path / p["database"]).exists()
    assert roundtrip(schemas.compared(fresh["describe"])) == p["structure"]
    assert roundtrip(fresh["connection"]) == p["connection"]


@pytest.mark.parametrize("name", NAMES)
def test_pin_facts(name):
    s = pin(name)["structure"]
    assert s["journal_mode"] == "delete"          # no WAL
    assert s["user_version"] == 0
    for t in s["tables"].values():
        assert t["foreign_keys"] == [] and not t["without_rowid"]
        assert [c["cid"] for c in t["columns"]] == list(range(len(t["columns"])))  # column order is the cid order
        assert not any(c["hidden"] for c in t["columns"])
    for conn in pin(name)["connection"].values():
        assert conn["foreign_keys"] == 0
        assert conn["busy_timeout_ms"] == 5000


def test_autoincrement_tables():
    got = {name: sorted(t for t, d in pin(name)["structure"]["tables"].items() if d["autoincrement"]) for name in NAMES}
    assert got == {
        "approvals": ["approvals"],
        "bridge": ["runs", "wt_items"],
        "flows": ["runs"],
        "permissions": ["changes"],
        "telegram": ["notices", "writes"],
        "vault": ["purchases"],
        "watch": ["audit", "grants", "proposals", "space_log"],
    }
    for name in NAMES:
        assert pin(name)["structure"]["uses_sqlite_sequence"] == bool(got[name])


def test_connection_settings_are_recorded():
    # flows asks for FULL itself; the others get SQLite's default, which is also FULL (2)
    for name in NAMES:
        for conn in pin(name)["connection"].values():
            assert conn["synchronous"] == 2
    assert pin("flows")["connection"]["Journal"]["isolation_level"] is None
    assert pin("vault")["connection"]["Vault"]["isolation_level"] is None
    assert pin("approvals")["connection"]["Approvals"]["isolation_level"] == ""


def test_partial_index_predicate_is_pinned():
    idx = {i["name"]: i for i in pin("flows")["structure"]["tables"]["runs"]["indexes"]}["one_per_slot"]
    assert idx["unique"] and idx["partial"]
    assert idx["where"] == "status IN ('reserved','pressing','done','unknown')"
    assert [c["name"] for c in idx["columns"] if c["key"]] == ["site", "slot"]


def test_describe_db_ignores_info_text():
    a = {"user_version": 0, "info": {"x": 1}}
    assert schemas.compared(a) == {"user_version": 0}


# ----------------------------------------------------------------------------- upgrade paths

def _make(path, script: str, rows: str = "") -> None:
    db = sqlite3.connect(path)
    db.executescript(script + rows)
    db.commit()
    db.close()


def _upgraded(name: str, folder) -> dict:
    """Open `folder`'s existing files with today's code, as a fresh start would, and describe the result."""
    return schemas.create_fresh(name, folder)


def test_upgrade_bridge_conversations(tmp_path):
    from assistant_bridge import store
    # the oldest shape: conversations without social and skills (the code's own CREATE)
    _make(tmp_path / "bridge.sqlite3", store._SCHEMA,
          "INSERT INTO conversations (profile, chat_id, thread_id, session_id, started, title, model, created_at, updated_at) "
          "VALUES ('main', 1, 0, 'sid', 1, 'T', NULL, '2020-01-01T00:00:00+00:00', '2020-01-01T00:00:00+00:00');")
    got = _upgraded("bridge", tmp_path)
    assert roundtrip(schemas.compared(got["describe"])) == pin("bridge")["structure"]
    db = sqlite3.connect(tmp_path / "bridge.sqlite3")
    assert db.execute("SELECT social, skills, session_id FROM conversations").fetchall() == [(0, None, "sid")]
    cols = [c["name"] for c in got["describe"]["tables"]["conversations"]["columns"]]
    assert cols[-2:] == ["social", "skills"]
    db.close()


def test_upgrade_bridge_with_only_social(tmp_path):
    from assistant_bridge import store
    _make(tmp_path / "bridge.sqlite3", store._SCHEMA + "ALTER TABLE conversations ADD COLUMN social INTEGER NOT NULL DEFAULT 0;")
    got = _upgraded("bridge", tmp_path)
    assert roundtrip(schemas.compared(got["describe"])) == pin("bridge")["structure"]


def _old_approvals_schema() -> str:
    from ampi_tools import ops
    s = ops._SCHEMA
    s = re.sub(r"\n\s*nonce TEXT,", "", s)
    s = re.sub(r"\n\s*message_id INTEGER", "", s)
    s = s.replace("decided REAL,\n);", "decided REAL\n);")
    assert "nonce" not in s and "message_id" not in s
    return s


@pytest.mark.parametrize("old", ["no_nonce_no_message_id", "current_create", "partway"])
def test_upgrade_approvals(tmp_path, old):
    from ampi_tools import ops
    script = {"no_nonce_no_message_id": _old_approvals_schema(), "current_create": ops._SCHEMA,
              "partway": ops._SCHEMA + "ALTER TABLE approvals ADD COLUMN grants TEXT; ALTER TABLE approvals ADD COLUMN kind TEXT;"}[old]
    rows = ("INSERT INTO approvals (created, ops, summary, status) VALUES (1.5, '[{\"op\": \"telegram.send\"}]', 's', 'pending');"
            "INSERT INTO approvals (created, ops, summary, status) VALUES (2.5, '[]', 's2', 'approved');")
    _make(tmp_path / "approvals.sqlite3", script, rows)
    got = _upgraded("approvals", tmp_path)
    assert roundtrip(schemas.compared(got["describe"])) == pin("approvals")["structure"]
    cols = [c["name"] for c in got["describe"]["tables"]["approvals"]["columns"]]
    assert cols == ["id", "created", "ops", "summary", "reason", "status", "notified", "result", "decided", "nonce", "message_id",
                    "grants", "kind", "choices", "confirm_keys", "expires", "idem_key", "meta", "card"]
    db = sqlite3.connect(tmp_path / "approvals.sqlite3")
    # a pending request from before nonces can never be answered safely: it is expired on open
    assert db.execute("SELECT status, nonce, grants, kind FROM approvals ORDER BY id").fetchall() == [
        ("expired", None, None, None), ("approved", None, None, None)]
    db.close()


@pytest.mark.parametrize("old", ["current_create", "items_only"])
def test_upgrade_keeper_audit(tmp_path, old):
    from ampi_tools import keeper
    script = keeper._SCHEMA + ("ALTER TABLE audit ADD COLUMN items INTEGER;" if old == "items_only" else "")
    _make(tmp_path / "watch.sqlite3", script,
          "INSERT INTO audit (profile, name, op, status, at) VALUES ('main', 'w', 'gmail.archive', 'auto', 1.0);")
    got = _upgraded("watch", tmp_path)
    assert roundtrip(schemas.compared(got["describe"])) == pin("watch")["structure"]
    cols = [c["name"] for c in got["describe"]["tables"]["audit"]["columns"]]
    assert cols[-4:] == ["amount", "items", "detail", "reported"]
    db = sqlite3.connect(tmp_path / "watch.sqlite3")
    # reported is NULL on an old row, so the start-up sweep (status auto and reported=0) leaves it alone
    assert db.execute("SELECT status, items, detail, reported FROM audit").fetchall() == [("auto", None, None, None)]
    db.close()


@pytest.mark.parametrize("old", ["current_create", "profile_only"])
def test_upgrade_telegram_notices(tmp_path, old):
    from ampi_tools import ops_telegram
    script = ops_telegram._TG_SCHEMA + ("ALTER TABLE notices ADD COLUMN profile TEXT;" if old == "profile_only" else "")
    _make(tmp_path / "telegram.sqlite3", script, "INSERT INTO notices (created, text) VALUES (1.0, 'hello');")
    got = _upgraded("telegram", tmp_path)
    assert roundtrip(schemas.compared(got["describe"])) == pin("telegram")["structure"]
    cols = [c["name"] for c in got["describe"]["tables"]["notices"]["columns"]]
    assert cols == ["id", "created", "text", "sent", "profile", "thread"]
    db = sqlite3.connect(tmp_path / "telegram.sqlite3")
    assert db.execute("SELECT text, sent, profile, thread FROM notices").fetchall() == [("hello", 0, None, None)]
    db.close()


def test_reopening_changes_nothing(tmp_path):
    for name in NAMES:
        first = schemas.create_fresh(name, tmp_path)
        second = schemas.create_fresh(name, tmp_path)
        assert schemas.compared(first["describe"]) == schemas.compared(second["describe"])
