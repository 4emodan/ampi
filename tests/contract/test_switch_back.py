"""The switch to the Rust bridge and back (docs/rust/stage2-bridge.md, 13.4): Python, Rust, Python on one config and one
database, the way deploy/install-bridge.sh does it. Needs AMPI_CT_BRIDGE (the Rust bridge); skipped without it."""

from __future__ import annotations

import os
import sqlite3
import sys
from dataclasses import replace

import pytest
from contract.bridge_util import (bridge_env, db_path, make_config, owner_says, sends, session_of, start_bridge, value_after,
                                  wait_claude, wait_sends)

pytestmark = pytest.mark.skipif(not os.environ.get("AMPI_CT_BRIDGE"), reason="needs AMPI_CT_BRIDGE: the Rust bridge")


def dump(ct, sql: str) -> list[tuple]:
    db = sqlite3.connect(f"file:{db_path(ct)}?mode=ro", uri=True)
    try:
        return db.execute(sql).fetchall()
    finally:
        db.close()


def test_python_rust_python_on_one_database(ct, tg, targets):
    python = replace(targets, bridge=[sys.executable, "-m", "assistant_bridge.main"])
    assert targets.bridge != python.bridge
    config, env = make_config(ct, tg), bridge_env(ct)
    schema, sessions, models = None, [], []
    for turn, who in enumerate((python, targets, python), 1):
        bridge = start_bridge(ct, who, tg, config, env, name=f"bridge-{turn}")
        if turn == 1:
            owner_says(tg, "/model opus")
            wait_sends(bridge, tg, 1)
        answered, ran = len(sends(tg)), len(ct.claude_calls())
        owner_says(tg, f"message {turn}")
        calls = wait_claude(ct, bridge, ran + 1)
        wait_sends(bridge, tg, answered + 1)
        sessions.append(session_of(calls[-1]["args"]))
        models.append(value_after(calls[-1]["args"], "--model"))
        assert bridge.stop(30) == 0
        # nothing is run twice: no update is read again after a switch
        assert len(ct.claude_calls()) == turn
        assert dump(ct, "PRAGMA integrity_check") == [("ok",)]
        now = dump(ct, "SELECT type, name, sql FROM sqlite_master ORDER BY type, name")
        schema = schema or now
        assert now == schema, f"the bridge of turn {turn} changed the tables"
    # one conversation all along: started by Python, continued by Rust, continued by Python
    assert [flag for flag, _ in sessions] == ["--session-id", "--resume", "--resume"]
    assert len({uuid for _, uuid in sessions}) == 1
    assert models == ["opus"] * 3  # (what /model saved)
    ids = [r[0] for r in dump(ct, "SELECT id FROM runs ORDER BY id")]
    assert len(ids) == 3 and len(set(ids)) == 3
