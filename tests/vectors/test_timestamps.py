"""R10: timestamp formats written by today's APIs.

bridge.sqlite3 (Store, WatchDB): TEXT, ISO-8601 UTC with seconds, `YYYY-MM-DDTHH:MM:SS+00:00`.
ampi-tools databases (approvals, watch, permissions): REAL epoch seconds (SQLite storage class real).
"""

from __future__ import annotations

import re
import sqlite3

import make_sample_dbs
import pytest
from assistant_bridge import store as bridge_store
from assistant_bridge.watch import db as watch_db

ISO = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00$")


@pytest.fixture(scope="module")
def sample(tmp_path_factory):
    folder = tmp_path_factory.mktemp("ts") / "s"
    make_sample_dbs.write(folder)
    return folder


def column(folder, db, table, col):
    c = sqlite3.connect(folder / f"{db}.sqlite3")
    try:
        return c.execute(f"SELECT typeof({col}), {col} FROM {table} WHERE {col} IS NOT NULL").fetchall()
    finally:
        c.close()


def test_now_iso_format():
    assert ISO.match(bridge_store.now_iso())
    assert ISO.match(watch_db.iso(watch_db.now()))
    # microseconds are cut, the offset is spelled +00:00 (not Z)
    from datetime import datetime, timezone
    assert watch_db.iso(datetime(2026, 12, 7, 10, 15, 0, 987654, tzinfo=timezone.utc)) == "2026-12-07T10:15:00+00:00"


@pytest.mark.parametrize("table,col", [
    ("conversations", "created_at"), ("conversations", "updated_at"), ("runs", "started_at"), ("runs", "finished_at"),
    ("wt_triggers", "updated"), ("wt_items", "created"), ("wt_items", "expires"), ("wt_runs", "started"), ("wt_runs", "ended"),
    ("wt_parked", "until"), ("wt_builders", "created"),
])
def test_bridge_timestamps_are_iso_text(sample, table, col):
    rows = column(sample, "bridge", table, col)
    assert rows, f"the sample has no {table}.{col}"
    for typeof, value in rows:
        assert typeof == "text" and ISO.match(value), (table, col, value)


@pytest.mark.parametrize("db,table,col", [
    ("approvals", "approvals", "created"), ("approvals", "approvals", "decided"), ("approvals", "approvals", "expires"),
    ("watch", "watchers", "created"), ("watch", "watchers", "approved"), ("watch", "snapshots", "created"),
    ("watch", "proposals", "created"), ("watch", "grants", "created"), ("watch", "audit", "at"),
    ("watch", "space", "updated"), ("watch", "space_log", "at"),
    ("permissions", "settings", "changed"), ("permissions", "changes", "at"), ("permissions", "topics", "seen"),
    ("permissions", "device_modes", "changed"),
])
def test_daemon_timestamps_are_real_epoch_seconds(sample, db, table, col):
    rows = column(sample, db, table, col)
    assert rows, f"the sample has no {table}.{col}"
    for typeof, value in rows:
        assert typeof == "real" and 1e9 < value < 4e9, (db, table, col, typeof, value)


def test_clock_values_keep_their_fraction(sample):
    # the keeper and permissions ran on a fixed clock with a fractional second: it is stored, not truncated
    assert column(sample, "watch", "watchers", "created") == [("real", make_sample_dbs.CLOCK)]
    # (set_device_modes reads time.time() itself, not the clock: its rows are the real time)
    assert make_sample_dbs.CLOCK in {v for _, v in column(sample, "permissions", "changes", "at")}
