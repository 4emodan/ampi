"""The Rust store (`ampi-bridge`) against the Python one, on the same files.

The Rust side is `rust/crates/ampi-bridge/examples/store_tool.rs`, run through `cargo run --example`. Skipped when cargo is
not on PATH (or under ~/.cargo/bin). Needs the Shared-crates checkout the Rust workspace pins (SHARED_CRATES, default
/mnt/c/Users/AL/Projects/Shared-crates).
"""

from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
from pathlib import Path

import make_sample_dbs as m
import pytest
import read_back
import schemas
from assistant_bridge.store import Store
from assistant_bridge.watch.db import WatchDB

RUST = Path(__file__).resolve().parents[2] / "rust"
CARGO = shutil.which("cargo") or str(Path.home() / ".cargo/bin/cargo")

pytestmark = pytest.mark.skipif(not Path(CARGO).exists(), reason="cargo is not installed")


def tool(*args: str) -> str:
    env = dict(os.environ)
    shared = os.environ.get("SHARED_CRATES", "/mnt/c/Users/AL/Projects/Shared-crates")
    if Path(shared, ".git").is_dir():
        env["GIT_CONFIG_PARAMETERS"] = f"'url.file://{shared}.insteadof=ssh://git@shared-crates.invalid/shared-crates.git'"
    done = subprocess.run([CARGO, "run", "-q", "--locked", "-p", "ampi-bridge", "--example", "store_tool", "--", *args],
                          cwd=RUST, env=env, capture_output=True, text=True, timeout=900)
    assert done.returncode == 0, done.stderr
    return done.stdout


@pytest.fixture
def sample(tmp_path):
    folder = tmp_path / "sample"
    return folder, m.write(folder)


def bridge_checks(manifest: dict) -> dict:
    return {k: v for k, v in manifest["checks"].items() if k.startswith("bridge.")}


def master(path: Path) -> list:
    db = sqlite3.connect(path)
    try:
        return db.execute("SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name").fetchall()
    finally:
        db.close()


def test_rust_reads_what_python_wrote(sample):
    folder, manifest = sample
    assert json.loads(tool("read", str(folder))) == bridge_checks(manifest)


@pytest.fixture
def replayed(sample, tmp_path):
    """A folder whose bridge database is Rust's replay of make_sample_dbs.write; the other three are Python's."""
    folder, manifest = sample
    out = tmp_path / "rust"
    out.mkdir()
    tool("replay", str(out))
    for f in m.FILES[1:]:
        shutil.copy(folder / f, out / f)
    volatile_now = m.column_values(out, m.VOLATILE)
    new = dict(manifest)
    # clock and random values differ by nature; the JSON text (R1) and every read-back value must not
    rust_parked = [x["key"] for x in volatile_now if x["table"] == "wt_parked"][0]   # the run id is random
    new["json_raw"] = [{**x, "key": rust_parked} if x["table"] == "wt_parked" else x for x in manifest["json_raw"]]
    new["volatile"] = [x for x in manifest["volatile"] if x["db"] != "bridge"] + [x for x in volatile_now if x["db"] == "bridge"]
    (out / "manifest.json").write_text(json.dumps(new, indent=1), encoding="utf-8")
    return folder, out


def test_python_reads_back_what_rust_wrote(replayed):
    _, out = replayed
    assert read_back.check(out) == []


def test_rust_json_text_is_python_text(replayed):
    folder, out = replayed
    py = [x for x in m.column_values(folder, m.JSON_COLUMNS) if x["db"] == "bridge"]
    rs = [x for x in m.column_values(out, m.JSON_COLUMNS) if x["db"] == "bridge"]
    for x in (*py, *rs):
        if x["table"] == "wt_parked":
            x["key"] = {}                                    # the run id is random
    assert rs == py


def test_rust_database_has_python_structure_and_text(replayed):
    folder, out = replayed
    pinned = json.loads((schemas.SCHEMA_DIR / "bridge.json").read_text(encoding="utf-8"))["structure"]
    got = json.loads(json.dumps(schemas.compared(schemas.describe_db(out / "bridge.sqlite3"))))
    assert got == pinned
    assert master(out / "bridge.sqlite3") == master(folder / "bridge.sqlite3")


def test_rust_leaves_a_delete_journal_file_and_no_sidecars(replayed):
    _, out = replayed
    assert sorted(p.name for p in out.glob("bridge.sqlite3*")) == ["bridge.sqlite3"]
    db = sqlite3.connect(out / "bridge.sqlite3")
    try:
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    finally:
        db.close()


KEY = ", PRIMARY KEY (profile, chat_id, thread_id))"
OLD_CONVERSATIONS = (
    "CREATE TABLE conversations (profile TEXT NOT NULL, chat_id INTEGER NOT NULL, thread_id INTEGER NOT NULL DEFAULT 0, "
    "session_id TEXT NOT NULL, started INTEGER NOT NULL DEFAULT 0, title TEXT, model TEXT, created_at TEXT NOT NULL, "
    "updated_at TEXT NOT NULL" + KEY)


@pytest.mark.parametrize("extra", ["", ", social INTEGER NOT NULL DEFAULT 0", ", skills TEXT"], ids=["neither", "social", "skills"])
def test_old_databases_get_the_same_columns_as_in_python(tmp_path, extra):
    old = OLD_CONVERSATIONS[:-len(KEY)] + extra + KEY
    paths = {}
    for who in ("py", "rs"):
        p = tmp_path / f"{who}.sqlite3"
        db = sqlite3.connect(p)
        db.execute(old)
        db.execute("INSERT INTO conversations (profile, chat_id, thread_id, session_id, created_at, updated_at) "
                   "VALUES ('main', 1, 0, 's', 'a', 'b')")
        db.commit()
        db.close()
        paths[who] = p
    Store(paths["py"]).close()
    WatchDB(paths["py"]).db.close()
    tool("open", str(paths["rs"]))
    assert master(paths["rs"]) == master(paths["py"])
    assert schemas.describe_db(paths["rs"])["tables"] == schemas.describe_db(paths["py"])["tables"]
    tool("open", str(paths["rs"]))                       # opening again changes nothing
    assert master(paths["rs"]) == master(paths["py"])


def python_run(path: Path) -> int:
    s = Store(path)
    c = s.get_or_create("main", 1, 0)
    s.record_run(c, started_at="t", ok=True, cost_usd=None, duration_ms=None, error=None, prompt="")
    n = s._db.execute("SELECT max(id) FROM runs").fetchone()[0]
    s.close()
    return n


def python_item(path: Path) -> int:
    w = WatchDB(path)
    w.enqueue("main", "pascal-school-mail", "i", "x", [{}], 60, False)
    n = w.db.execute("SELECT max(id) FROM wt_items").fetchone()[0]
    w.db.close()
    return n


def delete_all(path: Path, table: str) -> None:
    db = sqlite3.connect(path)
    db.execute(f"DELETE FROM {table}")                   # AUTOINCREMENT: the ids are not given out again
    db.commit()
    db.close()


def test_autoincrement_is_shared_between_python_and_rust(tmp_path):
    path = tmp_path / "bridge.sqlite3"
    assert python_run(path) == 1
    assert int(tool("insert-run", str(path))) == 2
    delete_all(path, "runs")
    assert python_run(path) == 3
    assert int(tool("insert-run", str(path))) == 4
    assert python_run(path) == 5

    assert python_item(path) == 1
    assert int(tool("insert-item", str(path))) == 2
    delete_all(path, "wt_items")
    assert python_item(path) == 3
    assert int(tool("insert-item", str(path))) == 4
    assert python_item(path) == 5
