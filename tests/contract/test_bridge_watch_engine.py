"""Bridge contract: the watcher engine, part 1: sync with the tools daemon, triggers, the queue, status files.

The bridge is the real process; around it the fake tools daemon (watch.list, watch.get, watch.run, ...), the fake Telegram API,
fake claude and, where a trigger reads Telegram, a fake tg-reader. Rows the engine would have written earlier are seeded into the
bridge's database before it starts (watch_util.seed_db), so that nothing waits for the engine's 30 s, 60 s and 300 s clocks.
The engine starts 3 s after the bridge and looks at the daemon's list every 60 s (or at once after an approvals.decide answer with
`watcher`: the tests use that to move on).
"""

from __future__ import annotations

import json
import re

import pytest
from contract.bridge_util import query_db, sends
from contract.watch_common import b64, boot, owner_texts, run_and_wait, run_calls, runs_table
from contract.watch_util import (STEP_MAIL, Approver, Chat, Snapshot, fleet, item_row, notify_step, run_row,  # noqa: F401
                                 seed_db, tg_reader, toml_of, trigger_state_row, wait_for_file, wait_rows, wait_synced,
                                 workspace)

slow = pytest.mark.slow


def test_sync_loads_active_paused_and_failing_watchers_and_runs_only_the_active_ones(ct, tg, tools_sock, fleet, targets):
    alpha = fleet.add("alpha")
    fleet.add("sleepy", status="paused")
    fleet.add("broken", status="failing")
    fleet.add("gone", status="deleted")
    tools_sock.on("watch.run", {"ok": True, "text": "MAILTEXT"})
    seed_db(ct, *[item_row(n, {"manual": True}) for n in ("alpha", "sleepy", "broken", "gone")])
    bridge = boot(ct, tg, targets)
    wait_synced(bridge, tools_sock, "alpha", "sleepy", "broken")
    wait_rows(bridge, ct, "SELECT name, status FROM wt_runs", [("alpha", "ok")])
    # deleted watchers are never fetched; paused and failing ones are known but not started
    assert sorted(s.request["name"] for s in tools_sock.seen("watch.get")) == ["alpha", "broken", "sleepy"]
    assert {s.request["profile"] for s in tools_sock.seen("watch.get")} == {"main"}
    assert tools_sock.seen("watch.list")[0].request == {"cmd": "watch.list", "profile": "main"}
    assert tools_sock.seen("home.timezone")[0].request == {"cmd": "home.timezone"}  # (not a watch.* call: no profile)
    assert [r["origin"] for r in run_calls(tools_sock)] == [alpha.origin]
    wait_rows(bridge, ct, "SELECT name, status FROM wt_items ORDER BY name",
              [("alpha", "done"), ("broken", "queued"), ("gone", "queued"), ("sleepy", "queued")])  # (marked done just after the run row)
    assert owner_texts(tg) == ["🔔 alpha\n\ndone: MAILTEXT"]


def test_a_snapshot_that_does_not_parse_or_does_not_match_its_hash_is_not_run(ct, tg, tools_sock, fleet, targets):
    good = fleet.add("good")
    names = ("junk", "mismatch", "renamed", "refused", "nofiles", "weird")
    for n in names:
        fleet.add(n, status="weird" if n == "weird" else "active")
    snap = fleet.items["mismatch"]["snap"]
    other = Snapshot("elsewhere", toml_of("elsewhere"))
    fleet.bad_get.update({
        "junk": {"ok": True, "files": {"watcher.toml": b64("name = = not toml")}, "hash": fleet.items["junk"]["snap"].hash},
        "mismatch": {"ok": True, "files": {p: b64(d) for p, d in snap.files.items()}, "hash": "0" * 64},
        "renamed": {"ok": True, "files": {p: b64(d) for p, d in other.files.items()}, "hash": other.hash},  # (the name inside differs)
        "refused": {"ok": False, "error": "no such snapshot"},
        "nofiles": {"ok": True, "hash": "x"},
    })
    tools_sock.on("watch.run", {"ok": True, "text": "MAILTEXT"})
    seed_db(ct, *[item_row(n, {"manual": True}) for n in ("good", *names)])
    bridge = boot(ct, tg, targets)
    wait_synced(bridge, tools_sock, "good", *[n for n in names if n != "weird"])
    wait_rows(bridge, ct, "SELECT name, status FROM wt_runs", [("good", "ok")])
    bridge.wait_for(lambda: len(tools_sock.seen("watch.get")) >= 6, 10, "all snapshots asked for")
    assert "weird" not in [s.request["name"] for s in tools_sock.seen("watch.get")]  # (a status the engine doesn't know)
    assert [r["origin"] for r in run_calls(tools_sock)] == [good.origin]
    assert query_db(ct, "SELECT name FROM wt_items WHERE status = 'queued' ORDER BY name") == sorted((n,) for n in names)
    assert query_db(ct, "SELECT COUNT(*) FROM wt_runs") == [(1,)]  # nothing of them ran


def test_a_resync_follows_pausing_resuming_a_new_version_and_removal(ct, tg, tools_sock, fleet, targets):
    approver = Approver(tools_sock)
    v1 = fleet.add("w")
    tools_sock.on("watch.run", {"ok": True, "text": "MAILTEXT"})
    bridge = boot(ct, tg, targets)
    wait_synced(bridge, tools_sock, "w")
    chat = Chat(ct, bridge, tg)

    def resync() -> None:
        before = len(tools_sock.seen("watch.list"))
        approver.resync(bridge, tg)  # (an answer to approvals.decide with `watcher`: the engine looks at once, not in a minute)
        bridge.wait_for(lambda: len(tools_sock.seen("watch.list")) > before, 10, "the early watch.list")

    run_and_wait(chat, bridge, ct, 1)
    fleet.set_status("w", "paused")
    resync()
    assert chat.run({"cmd": "run", "name": "w"}) == [{"ok": True, "text": "w isn't an active watcher."}]
    fleet.set_status("w", "active")
    resync()
    run_and_wait(chat, bridge, ct, 2)
    # a new approved version: its runs carry its hash (and its origin)
    v2 = fleet.add("w", toml_of("w", steps=STEP_MAIL + notify_step("version two: {{steps.mail.text}}")))
    assert v2.hash != v1.hash
    resync()
    run_and_wait(chat, bridge, ct, 3)
    assert [r[0] for r in query_db(ct, "SELECT hash FROM wt_runs ORDER BY started, rowid")] == [v1.hash, v1.hash, v2.hash]
    assert [r["origin"] for r in run_calls(tools_sock)] == [v1.origin, v1.origin, v2.origin]
    assert owner_texts(tg).count("🔔 w\n\nversion two: MAILTEXT") == 1
    # and when the daemon no longer lists it
    del fleet.items["w"]
    resync()
    assert chat.run({"cmd": "run", "name": "w"}) == [{"ok": True, "text": "w isn't an active watcher."}]
    assert len(tools_sock.seen("watch.get")) == 2  # (v1, then v2: an unchanged watcher is not fetched again)
