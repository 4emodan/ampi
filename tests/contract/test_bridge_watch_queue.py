"""Bridge contract: the watcher engine, part 3: triggers fill the queue; parked runs; recovery after a restart; stopping.

Trigger memory (wt_triggers) is seeded before the bridge starts where a test needs an item at the first check (the first check of
a trigger only records what exists). The first check comes about 2 s after the engine has started the watcher (about 5 s after the
bridge); the next ones every `every_minutes` (at least a minute), which the slow tests wait for.
"""

from __future__ import annotations

import json
import re
import signal

import pytest
from contract.bridge_util import query_db, sends
from contract.fakes.tools_socket import HANG
from contract.watch_common import boot, owner_texts, run_calls
from contract.watch_util import (STEP_MAIL, Snapshot, ahead, ago, fleet, item_row, notify_step, rid, wait_run_file, run_row,  # noqa: F401
                                 seed_db, tg_reader, toml_of, trigger_state_row, utcnow, iso, wait_rows, wait_synced)
from ampi_tools import watch_spec as ws

slow = pytest.mark.slow
TIME = r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00"
GMAIL = '[[triggers]]\ntype = "gmail.new"\nquery = "in:inbox"\nevery_minutes = 1\n'
SAY_SUBJECT = notify_step("mail: {{item.subject}}")


def trigger_of(snap: Snapshot, n: int = 0) -> dict:
    return snap.spec.triggers[n]


def ids_and_meta(tools_sock, ids: list[str], meta: list[dict]) -> list[dict]:
    """The daemon's `run` command as the gmail trigger uses it; returns the list of ops it was asked."""
    asked: list[dict] = []

    def answer(request, seen):
        (op,) = request["ops"]
        asked.append(op)
        if op["op"] == "gmail.ids":
            return {"ok": True, "ids": ids}
        return {"ok": True, "items": meta}
    tools_sock.on("run", answer)
    return asked


# --- triggers ------------------------------------------------------------------------------------------------------------

def test_a_new_email_becomes_an_item_and_then_a_run(ct, tg, tools_sock, fleet, targets):
    snap = fleet.add("w", toml_of("w", triggers=GMAIL, steps=SAY_SUBJECT))
    asked = ids_and_meta(tools_sock, ["m2", "m1"], [{"id": "m2", "subject": "Trip", "from": "Office"}])
    seed_db(ct, trigger_state_row("w", trigger_of(snap), {"seen": ["m1"]}))
    bridge = boot(ct, tg, targets)
    wait_rows(bridge, ct, "SELECT trigger, status FROM wt_runs", [("gmail.new", "ok")], timeout=40)
    assert asked == [{"op": "gmail.ids", "args": {"query": "in:inbox", "limit": 200}},
                     {"op": "gmail.meta", "args": {"ids": ["m2"]}}]
    assert [s.request for s in tools_sock.seen("run")][0] == {"cmd": "run", "ops": [asked[0]]}  # (the bridge's own call: no profile)
    (item,) = query_db(ct, "SELECT ident, trigger, item, status, created, expires FROM wt_items")
    assert item[:4] == (ws.trigger_identity(trigger_of(snap)), "gmail.new", json.dumps({"id": "m2", "subject": "Trip", "from": "Office"}),
                        "done")
    from datetime import datetime
    assert (datetime.fromisoformat(item[5]) - datetime.fromisoformat(item[4])).total_seconds() == 24 * 3600  # ttl_minutes: a day
    assert json.loads(query_db(ct, "SELECT state FROM wt_triggers")[0][0]) == {"seen": ["m2", "m1"]}
    assert owner_texts(tg) == ["🔔 w\n\nmail: Trip"]


def test_the_first_check_of_a_trigger_only_notes_what_is_there(ct, tg, tools_sock, fleet, targets):
    snap = fleet.add("w", toml_of("w", triggers=GMAIL, steps=SAY_SUBJECT))
    ids_and_meta(tools_sock, ["m2", "m1"], [])
    bridge = boot(ct, tg, targets)
    rows = wait_rows(bridge, ct, "SELECT ident, state FROM wt_triggers", lambda r: len(r) == 1, timeout=40)
    assert rows == [(ws.trigger_identity(trigger_of(snap)), json.dumps({"seen": ["m2", "m1"]}))]
    assert query_db(ct, "SELECT COUNT(*) FROM wt_items") == [(0,)] and query_db(ct, "SELECT COUNT(*) FROM wt_runs") == [(0,)]


def test_a_time_trigger_that_is_due_fires_once(ct, tg, tools_sock, fleet, targets):
    snap = fleet.add("w", toml_of("w", triggers='[[triggers]]\ntype = "time.every"\nminutes = 60\n',
                                  steps=notify_step("tick {{item.time}}")))
    seed_db(ct, trigger_state_row("w", trigger_of(snap), {"next": ago(minutes=5)}))
    bridge = boot(ct, tg, targets)
    wait_rows(bridge, ct, "SELECT trigger, status FROM wt_runs", [("time.every", "ok")], timeout=40)
    (state,) = [json.loads(r[0]) for r in query_db(ct, "SELECT state FROM wt_triggers")]
    assert re.fullmatch(TIME, state["next"]) and state["next"] > iso(utcnow())  # (the next tick, an hour on from the missed one)
    (item,) = [json.loads(r[0]) for r in query_db(ct, "SELECT item FROM wt_items")]
    assert list(item) == ["time"] and re.fullmatch(TIME, item["time"])
    assert re.fullmatch(r"🔔 w\n\ntick " + TIME, owner_texts(tg)[0])


@pytest.mark.parametrize("chat, peer, asked", [("@news", None, "@news"), ("Family", -1001, -1001)])
def test_new_telegram_messages_are_asked_of_the_reader_after_the_last_one_seen(ct, tg, tools_sock, tg_reader, fleet, targets, chat, peer,
                                                                                asked):
    snap = fleet.add("w", toml_of("w", triggers=f'[[triggers]]\ntype = "telegram.new"\nchat = "{chat}"\nevery_minutes = 1\n',
                                  steps=notify_step("{{item.count}} new in {{item.chat}}: {{item.text}}")))
    tg_reader.on("since", {"ok": True, "count": 2, "text": "hi\nthere", "last_id": 9, "peer_id": peer or -1002, "more": False,
                           "chat": "Some Channel"})
    seed_db(ct, trigger_state_row("w", trigger_of(snap), {"last_id": 5, "peer_id": peer}))
    bridge = boot(ct, tg, targets)
    wait_rows(bridge, ct, "SELECT trigger, status FROM wt_runs", [("telegram.new", "ok")], timeout=40)
    assert tg_reader.seen("since")[0].request == {"cmd": "since", "chat": asked, "after_id": 5}
    assert json.loads(query_db(ct, "SELECT item FROM wt_items")[0][0]) == {"chat": "Some Channel", "count": 2, "text": "hi\nthere",
                                                                           "more": False, "last_id": 9}
    assert json.loads(query_db(ct, "SELECT state FROM wt_triggers")[0][0]) == {"last_id": 9, "peer_id": peer or -1002}
    assert owner_texts(tg) == ["🔔 w\n\n2 new in Some Channel: hi\nthere"]


@slow
@pytest.mark.timeout(400)
def test_a_trigger_that_fails_three_times_tells_the_owner_once_and_again_when_it_works(ct, tg, tools_sock, fleet, targets):
    """Checks come every minute at the fastest (every_minutes = 1): the notice needs the third failure, the all-clear a fourth check."""
    snap = fleet.add("w", toml_of("w", triggers=GMAIL, steps=SAY_SUBJECT))
    fleet.add("quiet", toml_of("quiet", triggers='[[triggers]]\ntype = "todoist.new"\nfilter = "today"\nevery_minutes = 1\n',
                               steps=SAY_SUBJECT))
    state = {"fails": True}

    def answer(request, seen):
        (op,) = request["ops"]
        if op["op"] == "todoist.ids":
            return {"ok": False, "error": "todoist isn't set up yet"}  # (the daemon says so: no notice, ever)
        if state["fails"]:
            return {"ok": False, "error": "boom"}
        return {"ok": True, "ids": []}
    tools_sock.on("run", answer)
    bridge = boot(ct, tg, targets)
    notice = bridge.wait_for(lambda: owner_texts(tg), 200, "the notice after the third failed check")
    assert notice == ["⚠️ Watcher w can't check new email (in:inbox), checked every 1 min: boom"]
    gmail_asks = [s for s in tools_sock.seen("run") if s.request["ops"][0]["op"] == "gmail.ids"]
    assert len(gmail_asks) == 3
    assert len([s for s in tools_sock.seen("run") if s.request["ops"][0]["op"] == "todoist.ids"]) >= 3  # (checked as often)
    state["fails"] = False
    done = bridge.wait_for(lambda: len(owner_texts(tg)) >= 2 and owner_texts(tg), 120, "the all-clear")
    assert done == ["⚠️ Watcher w can't check new email (in:inbox), checked every 1 min: boom",
                    "✅ Watcher w: checking new email (in:inbox), checked every 1 min works again."]


# --- parked runs ---------------------------------------------------------------------------------------------------------

TODOIST = '\n[[steps]]\nid = "task"\ntype = "adapter"\nop = "todoist.add"\nargs = { content = "x", project = "School" }\n'
PARKING = toml_of("w", steps=STEP_MAIL + TODOIST + notify_step("Task: {{steps.task.text}}"))


def seed_parked(ct, snap, *, approval: int = 7, until: str | None = None, hash_: str | None = None, item=None):
    """What the engine leaves when a step is waiting for the owner: the run, its item, and the parked row with its context."""
    run_id, item = rid(1), item or {"manual": True}
    at = iso(utcnow())
    log = [{"id": "mail", "type": "adapter", "at": at, "input": "{}", "status": "ok", "ms": 1, "output": '{"text": "MAILTEXT"}'},
           {"id": "task", "type": "adapter", "at": at, "status": "parked", "approval": approval, "ms": 1}]
    ctx = {"item": item, "steps": {"mail": {"text": "MAILTEXT"}},
           "run": {"id": run_id, "time": at, "trigger": "manual", "test": False, "date": at[:10]}, "watcher": {"name": "w"}}
    saved = {"ctx": ctx, "log": log, "llm": 0, "actions": 1, "hash": hash_ or snap.hash, "item_id": 1}
    seed_db(ct, item_row("w", item, status="parked", run_id=run_id, id=1),
            run_row(run_id, "w", snap.hash, status="parked", item_id=1, actions=1),
            ("INSERT INTO wt_parked (run_id, profile, name, step, approval, ctx, until) VALUES (?, ?, ?, ?, ?, ?, ?)",
             (run_id, "main", "w", 1, approval, json.dumps(saved), until or ahead(minutes=30))))
    return run_id


RESUMES = {
    "done": ({"status": "done", "text": "Added"}, "ok", None, "mail:ok, task:parked, task:ok, say:ok"),
    "rejected": ({"status": "rejected", "text": ""}, "failed", "step task: the owner rejected the action",
                 "mail:ok, task:parked, task:error"),
    "failed": ({"status": "failed", "text": "Todoist said no"}, "failed", "step task: the approved action failed: Todoist said no",
               "mail:ok, task:parked, task:error"),
    "other": ({"status": "cancelled", "text": ""}, "failed", "step task: the action ended as cancelled",
              "mail:ok, task:parked, task:error"),
}


@pytest.mark.parametrize("which", list(RESUMES))
def test_a_parked_run_continues_when_the_owner_has_answered(ct, tg, tools_sock, fleet, targets, which):
    answer, final, error, summary = RESUMES[which]
    snap = fleet.add("w", PARKING)
    tools_sock.on("approvals.status", {"ok": True, **answer})
    run_id = seed_parked(ct, snap)
    bridge = boot(ct, tg, targets)
    wait_rows(bridge, ct, "SELECT status, error, summary FROM wt_runs", [(final, error, summary)], timeout=40)
    assert tools_sock.seen("approvals.status")[0].request == {"cmd": "approvals.status", "id": 7}
    assert query_db(ct, "SELECT COUNT(*) FROM wt_parked") == [(0,)]
    assert query_db(ct, "SELECT status FROM wt_items") == [("done" if final == "ok" else "failed",)]
    assert query_db(ct, "SELECT id, steps_done, actions FROM wt_runs") == [(run_id, 4 if final == "ok" else 3, 1)]
    assert owner_texts(tg) == (["🔔 w\n\nTask: Added"] if final == "ok" else [])
    assert wait_run_file(bridge, ct, run_id, status=final)


def test_a_parked_run_whose_approval_ran_out_of_time_fails(ct, tg, tools_sock, fleet, targets):
    snap = fleet.add("w", PARKING)
    tools_sock.on("approvals.status", {"ok": True, "status": "pending", "text": ""})
    seed_parked(ct, snap, until=ago(minutes=1))
    bridge = boot(ct, tg, targets)
    wait_rows(bridge, ct, "SELECT status, error FROM wt_runs", [("failed", "step task: no answer in time; not done")], timeout=40)
    assert query_db(ct, "SELECT status FROM wt_items") == [("failed",)] and query_db(ct, "SELECT COUNT(*) FROM wt_parked") == [(0,)]


@pytest.mark.parametrize("reply", [{"ok": True, "status": "pending"}, {"ok": True, "status": "approved"},
                                   {"ok": False, "error": "the daemon is busy"}], ids=["pending", "approved", "unknown"])
def test_a_parked_run_keeps_waiting_while_the_approval_is_open(ct, tg, tools_sock, fleet, targets, reply):
    snap = fleet.add("w", PARKING)
    tools_sock.on("approvals.status", reply)
    run_id = seed_parked(ct, snap)
    bridge = boot(ct, tg, targets)
    wait_synced(bridge, tools_sock, "w")
    tools_sock.wait_request("approvals.status", timeout=20)
    assert query_db(ct, "SELECT status FROM wt_runs") == [("parked",)] and query_db(ct, "SELECT run_id FROM wt_parked") == [(run_id,)]
    assert query_db(ct, "SELECT status FROM wt_items") == [("parked",)] and owner_texts(tg) == []


def test_a_parked_run_of_a_watcher_that_has_changed_is_cancelled(ct, tg, tools_sock, fleet, targets):
    snap = fleet.add("w", PARKING)
    tools_sock.on("approvals.status", {"ok": True, "status": "done", "text": "Added"})
    seed_parked(ct, snap, hash_="0" * 64)
    bridge = boot(ct, tg, targets)
    wait_rows(bridge, ct, "SELECT status, error FROM wt_runs", [("cancelled", "the watcher changed while waiting")], timeout=40)
    assert query_db(ct, "SELECT status FROM wt_items") == [("failed",)] and query_db(ct, "SELECT COUNT(*) FROM wt_parked") == [(0,)]
    assert owner_texts(tg) == []


@slow
def test_a_run_parks_at_a_step_that_needs_approval_and_goes_on_when_it_is_decided(ct, tg, tools_sock, fleet, targets):
    snap = fleet.add("w", PARKING)
    answers = {"watch.run": [{"ok": True, "text": "MAILTEXT"}, {"ok": True, "approval": 7, "text": "⏳ needs approval"}]}
    tools_sock.on("watch.run", lambda req, seen: answers["watch.run"].pop(0))
    state = {"status": {"ok": True, "status": "pending"}}
    tools_sock.on("approvals.status", lambda req, seen: state["status"])
    seed_db(ct, item_row("w", {"manual": True}))
    bridge = boot(ct, tg, targets)
    wait_rows(bridge, ct, "SELECT status FROM wt_runs", [("parked",)], timeout=40)
    (run_id,) = [r[0] for r in query_db(ct, "SELECT id FROM wt_runs")]
    assert query_db(ct, "SELECT status, run_id FROM wt_items") == [("parked", run_id)]
    (parked,) = query_db(ct, "SELECT run_id, step, approval, until FROM wt_parked")
    assert parked[:3] == (run_id, 1, 7)
    from datetime import datetime
    waits = (datetime.fromisoformat(parked[3]) - utcnow()).total_seconds()
    assert 1900 < waits <= 1920  # (the approval lives 1800 s, and two more minutes)
    assert query_db(ct, "SELECT status, steps_done, actions, summary FROM wt_runs") == [("parked", 2, 1, None)]
    assert wait_run_file(bridge, ct, run_id, status="parked")
    assert owner_texts(tg) == []
    # the owner decides; the engine looks every 20 s
    state["status"] = {"ok": True, "status": "done", "text": "Added"}
    wait_rows(bridge, ct, "SELECT status, summary FROM wt_runs", [("ok", "mail:ok, task:parked, task:ok, say:ok")], timeout=60)
    assert owner_texts(tg) == ["🔔 w\n\nTask: Added"] and query_db(ct, "SELECT COUNT(*) FROM wt_parked") == [(0,)]
    assert query_db(ct, "SELECT status FROM wt_items") == [("done",)]
    calls = run_calls(tools_sock)
    assert [c["step"] for c in calls] == ["mail", "task"] and calls[1]["idem_key"] == f"{run_id}:task"
    assert calls[1]["ops"] == [{"op": "todoist.add", "args": {"content": "x", "project": "School"}}]


# --- after a restart -----------------------------------------------------------------------------------------------------

def seed_interrupted(ct, snap, *, actions: int = 0, other_profile: bool = False):
    run_id = rid(1)
    seed_db(ct, item_row("w", {"manual": True}, status="running", run_id=run_id, id=1),
            run_row(run_id, "w", snap.hash, status="running", item_id=1, actions=actions))
    return run_id


def test_a_run_interrupted_before_any_action_starts_again(ct, tg, tools_sock, fleet, targets):
    snap = fleet.add("w")
    tools_sock.on("watch.run", {"ok": True, "text": "MAILTEXT"})
    tools_sock.on("watch.audit", {"ok": True, "items": [{"run": "somebody-elses-run", "op": "x"}]})
    run_id = seed_interrupted(ct, snap)
    bridge = boot(ct, tg, targets)
    wait_rows(bridge, ct, "SELECT id, status FROM wt_runs ORDER BY started, rowid", lambda r: len(r) == 2 and r[1][1] == "ok", timeout=40)
    rows = query_db(ct, "SELECT id, status, error FROM wt_runs ORDER BY started, rowid")
    assert rows[0] == (run_id, "cancelled", "restarted before any action")
    assert tools_sock.seen("watch.audit")[0].request == {"cmd": "watch.audit", "name": "w", "limit": 50, "profile": "main"}
    assert query_db(ct, "SELECT status FROM wt_items") == [("done",)]  # (its item ran again)
    assert owner_texts(tg) == ["🔔 w\n\ndone: MAILTEXT"]


@pytest.mark.parametrize("why", ["audit", "marked", "no audit"])
def test_a_run_interrupted_that_may_have_acted_is_not_repeated_and_the_owner_is_told(ct, tg, tools_sock, fleet, targets, why):
    snap = fleet.add("w")
    tools_sock.on("watch.run", {"ok": True, "text": "MAILTEXT"})
    run_id = seed_interrupted(ct, snap, actions=1 if why == "marked" else 0)
    if why == "audit":
        tools_sock.on("watch.audit", lambda req, seen: {"ok": True, "items": [{"run": run_id, "op": "todoist.add"}]})
    elif why == "no audit":
        tools_sock.on("watch.audit", {"ok": False, "error": "the log is not available"})
    bridge = boot(ct, tg, targets)
    notice = bridge.wait_for(lambda: owner_texts(tg), 40, "the notice")
    assert notice == [f"⚠️ Watcher w: the bridge restarted during run {run_id}; an action may or may not have happened. It won't be "
                      f"repeated automatically (`watchers retry {run_id}` in chat if needed)."]
    assert query_db(ct, "SELECT status, error FROM wt_runs") == [
        ("maybe", "the bridge stopped during this run; an action may have happened")]
    assert query_db(ct, "SELECT status FROM wt_items") == [("failed",)]
    wait_synced(bridge, tools_sock, "w")
    assert run_calls(tools_sock) == []


def test_runs_of_another_profile_are_left_alone_at_start(ct, tg, tools_sock, fleet, targets):
    snap = fleet.add("w")
    seed_db(ct, item_row("w", {"manual": True}, status="running", profile="elsewhere", id=1))
    bridge = boot(ct, tg, targets)
    wait_synced(bridge, tools_sock, "w")
    assert query_db(ct, "SELECT status FROM wt_items") == [("running",)] and tools_sock.seen("watch.audit") == []


# --- stopping the bridge in the middle of a run --------------------------------------------------------------------------------

def test_stopping_the_bridge_in_the_middle_of_a_run_that_did_nothing_yet_puts_the_item_back(ct, tg, tools_sock, fleet, targets):
    fleet.add("w")
    tools_sock.on("watch.run", HANG)
    seed_db(ct, item_row("w", {"manual": True}))
    bridge = boot(ct, tg, targets)
    tools_sock.wait_request("watch.run", timeout=40)
    assert bridge.stop() == 0
    assert query_db(ct, "SELECT status, error FROM wt_runs") == [("cancelled", "stopped before any action")]
    (status, expires) = query_db(ct, "SELECT status, expires FROM wt_items")[0]
    assert status == "queued"
    from datetime import datetime
    assert 3000 < (datetime.fromisoformat(expires) - utcnow()).total_seconds() <= 3600  # (an hour more to live)


def test_stopping_the_bridge_after_an_action_marks_the_run_maybe(ct, tg, tools_sock, fleet, targets):
    fleet.add("w", toml_of("w", steps=STEP_MAIL + TODOIST + notify_step()))

    def answer(request, seen):
        return {"ok": True, "text": "MAILTEXT"} if request["step"] == "mail" else HANG
    tools_sock.on("watch.run", answer)
    seed_db(ct, item_row("w", {"manual": True}))
    bridge = boot(ct, tg, targets)
    tools_sock.wait_request("watch.run", where=lambda s: s.request["step"] == "task", timeout=40)
    assert bridge.stop() == 0
    assert query_db(ct, "SELECT status, actions, error FROM wt_runs") == [
        ("maybe", 1, "stopped during the run; an action may have happened")]
    assert query_db(ct, "SELECT status FROM wt_items") == [("failed",)]
