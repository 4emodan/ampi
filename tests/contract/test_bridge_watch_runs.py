"""Bridge contract: the watcher engine, part 2: one run (rows, run file, messages), caps, retries, failures, status files.

Queued items are seeded into the bridge's database before it starts, so a run begins as soon as the engine has synced (about
4 s after the bridge). Steps are `adapter` steps (the fake tools daemon answers watch.run), `notify` steps (the fake Telegram API)
and agent steps (fake claude).
"""

from __future__ import annotations

import json
import re
from datetime import datetime

import pytest
from contract.bridge_util import TOKEN, OWNER, query_db, sends
from contract.watch_common import boot, owner_texts, run_calls
from contract.watch_util import (STEP_MAIL, ahead, ago, fleet, item_row, notify_step, rid, wait_run_file, run_row,  # noqa: F401
                                 seed_db, toml_of, wait_for_file, wait_rows, wait_synced, workspace)

slow = pytest.mark.slow
TIME = r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00"
RUN_ID = r"\d{8}-\d{6}-[0-9a-f]{6}"
TRANSIENT_ERROR = "gmail is not reachable, try again later"


def secs(a: str, b: str) -> float:
    return (datetime.fromisoformat(a) - datetime.fromisoformat(b)).total_seconds()


def failing_tools(tools_sock, error: str = "boom", ok_calls: tuple[int, ...] = ()) -> list[int]:
    """watch.run fails with `error` (as an answer of the daemon), except on the calls numbered in ok_calls (1-based)."""
    calls: list[int] = []

    def answer(request, seen):
        calls.append(1)
        return {"ok": True, "text": "MAILTEXT"} if len(calls) in ok_calls else {"ok": False, "error": error}
    tools_sock.on("watch.run", answer)
    return calls


# --- one run: its rows, its run file, its messages -----------------------------------------------------------------------

def test_a_run_is_recorded_in_the_database_in_a_run_file_and_in_a_message(ct, tg, tools_sock, fleet, targets):
    snap = fleet.add("w")
    tools_sock.on("watch.run", {"ok": True, "text": "MAILTEXT"})
    item = {"manual": True, "owner": False, "by": "Ampi in chat", "time": "2026-12-08T10:00:00+00:00"}
    seed_db(ct, item_row("w", item))
    bridge = boot(ct, tg, targets)
    wait_synced(bridge, tools_sock, "w")
    rows = wait_rows(bridge, ct, "SELECT id, status FROM wt_runs", lambda r: r and r[0][1] == "ok")
    run_id = rows[0][0]
    assert re.fullmatch(RUN_ID, run_id)
    (row,) = query_db(ct, "SELECT profile, name, hash, item_id, trigger, status, steps_done, llm_calls, actions, error, summary, "
                          "test, started, ended FROM wt_runs")
    assert row[:12] == ("main", "w", snap.hash, 1, "manual", "ok", 2, 0, 0, None, "mail:ok, say:ok", 0)
    assert re.fullmatch(TIME, row[12]) and re.fullmatch(TIME, row[13]) and row[12] <= row[13]
    assert query_db(ct, "SELECT status, run_id, attempts FROM wt_items") == [("done", run_id, 0)]
    # the run file the dashboard and `watchers logs` read
    data = wait_run_file(bridge, ct, run_id)
    steps = data.pop("steps")
    assert data == {"run": run_id, "watcher": "w", "hash": snap.hash, "status": "ok", "test": False, "item": item, "error": None,
                    "llm_calls": 0, "actions": 0, "previews": []}
    for step in steps:
        assert re.fullmatch(TIME, step.pop("at")) and isinstance(step.pop("ms"), int)
    assert steps == [
        {"id": "mail", "type": "adapter", "input": '{"op": "gmail.show", "args": {"ids": ["m1"]}}', "status": "ok",
         "output": '{"text": "MAILTEXT"}'},
        {"id": "say", "type": "notify", "input": "done: MAILTEXT", "status": "ok", "output": '{"sent": true}'}]
    # the one request to the daemon, and the one message
    (call,) = run_calls(tools_sock)
    assert call == {"cmd": "watch.run", "origin": snap.origin, "step": "mail", "ops": [{"op": "gmail.show", "args": {"ids": ["m1"]}}],
                    "idem_key": f"{run_id}:mail", "run": run_id, "ttl_seconds": 1800, "reason": "watcher w, step mail",
                    "profile": "main"}
    (msg,) = sends(tg)
    assert msg.params["text"] == "🔔 w\n\ndone: MAILTEXT" and "parse_mode" not in msg.params
    assert msg.params["link_preview_options"] == {"is_disabled": True}


def test_the_three_message_formats(ct, tg, tools_sock, fleet, targets):
    steps = (STEP_MAIL + notify_step("rich {{item.text}}", "rich", "r") + notify_step("md {{item.text}}", "markdown", "m")
             + notify_step("plain {{item.text}}", "plain", "p"))
    fleet.add("w", toml_of("w", steps=steps))
    tools_sock.on("watch.run", {"ok": True, "text": "MAILTEXT"})
    seed_db(ct, item_row("w", {"text": "[a](http://x.test) `c` <b>"}))  # (words of a stranger)
    bridge = boot(ct, tg, targets)
    wait_rows(bridge, ct, "SELECT status FROM wt_runs", [("ok",)])
    rich, markdown, plain = bridge.wait_for(lambda: len(sends(tg)) >= 3 and sends(tg), 10, "three messages")
    # rich: styled, but the stranger's link stays as written; markdown: links and code are taken apart before styling
    assert rich.params["text"] == "🔔 <b>w</b>\n\nrich [a](http://x.test) <code>c</code> &lt;b&gt;" and rich.params["parse_mode"] == "HTML"
    assert markdown.params["text"] == "🔔 <b>w</b>\n\nmd (a)(http://x.test) 'c' &lt;b&gt;" and markdown.params["parse_mode"] == "HTML"
    assert plain.params["text"] == "🔔 w\n\nplain [a](http://x.test) `c` <b>" and "parse_mode" not in plain.params
    assert all(c.params["link_preview_options"] == {"is_disabled": True} for c in (rich, markdown, plain))
    # (what the run file says went in)
    (run_id,) = [r[0] for r in query_db(ct, "SELECT id FROM wt_runs")]
    inputs = {s["id"]: s["input"] for s in wait_run_file(bridge, ct, run_id)["steps"]}
    assert inputs["m"] == "md (a)(http://x.test) 'c' <b>" and inputs["r"] == "rich [a](http://x.test) `c` <b>"


def test_status_files_for_the_dashboard_and_for_ampi_in_chat(ct, tg, tools_sock, fleet, targets):
    snap = fleet.add("w", toml_of("w", triggers='[[triggers]]\ntype = "manual"\n\n[[triggers]]\ntype = "gmail.new"\nquery = "in:inbox"\n'
                                                'every_minutes = 5\n'), risk="medium", mode="ask")
    fleet.add("other", risk="high", status="paused")
    folder = workspace(ct) / "watchers" / "w"  # (it exists: the builder's or Ampi's copy, which is changed)
    folder.mkdir(parents=True)
    (folder / "watcher.toml").write_text(toml_of("w") + "\n# edited\n")
    seed_db(ct, run_row(rid(1), "w", snap.hash, status="ok", summary="mail:ok, say:ok", started=ago(minutes=5)),
            run_row(rid(2), "w", snap.hash, status="failed", summary="mail:error", error="step mail: boom", started=ago(minutes=3)),
            run_row(rid(3), "w", snap.hash, status="ok", test=1, started=ago(minutes=1)))
    bridge = boot(ct, tg, targets)
    wait_synced(bridge, tools_sock, "w", "other")
    index = wait_for_file(bridge, workspace(ct) / "watchers" / "INDEX.md")
    assert index == ("# Watchers\n\nGenerated by the bridge; don't edit. Details: `watchers show <name>`.\n\n"
                     "- **w** 🟡 active · ask · when you ask; new email (in:inbox), checked every 5 min · today 2 runs, 1 failed"
                     " — contract watcher w\n"
                     "- **other** 🔴 paused · all · when you ask · today 0 runs, 0 failed — contract watcher other\n")
    # (active ones first; test runs don't count)
    status = wait_for_file(bridge, folder / "STATUS.md")
    started = [r[0] for r in query_db(ct, "SELECT started FROM wt_runs ORDER BY started DESC")]
    assert status == (
        "# w\n\nGenerated by the bridge; don't edit.\n\n- Status: active (ask), risk medium\n"
        f"- Approved version: {snap.hash12} on 2026-01-02\n- Original request: r\n"
        "- ⚠ The files here differ from the approved version (not running until approved).\n\n"
        "Risk: 🟢 low\nWhen: when you ask; new email (in:inbox), checked every 5 min\nSteps:\n  mail: gmail.show\n"
        "  say: message to you\nIt changes nothing: it only reads and messages you.\nLimits: 200 runs, 50 AI calls, 50 actions a day\n\n"
        f"## Recent runs\n\n- {started[0]} {rid(3)} [ok] \n- {started[1]} {rid(2)} [failed] mail:error\n"
        f"- {started[2]} {rid(1)} [ok] mail:ok, say:ok\n")
    assert not (workspace(ct) / "watchers" / "other" / "STATUS.md").exists()  # (no folder for it: only INDEX.md)


# --- retries -------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("attempts, delay", [(0, 60), (1, 300), (2, 1800)])
def test_a_transient_failure_without_actions_is_retried_after_60_300_then_1800_seconds(ct, tg, tools_sock, fleet, targets,
                                                                                         attempts, delay):
    fleet.add("w")
    failing_tools(tools_sock, TRANSIENT_ERROR)
    seed_db(ct, item_row("w", {"manual": True}, attempts=attempts))
    bridge = boot(ct, tg, targets)
    wait_rows(bridge, ct, "SELECT status FROM wt_runs", [("retrying",)])
    (status, error, ended) = query_db(ct, "SELECT status, error, ended FROM wt_runs")[0]
    assert error == f"step mail: {TRANSIENT_ERROR}"
    (item_status, tried, not_before) = query_db(ct, "SELECT status, attempts, not_before FROM wt_items")[0]
    assert (item_status, tried) == ("queued", attempts + 1)
    assert abs(secs(not_before, ended) - delay) <= 2  # (waits `delay` seconds from the failure)
    assert owner_texts(tg) == []  # a retry is silent
    assert wait_run_file(bridge, ct, query_db(ct, "SELECT id FROM wt_runs")[0][0])["status"] == "failed"  # (the run file says what the step did)
    assert len(run_calls(tools_sock)) == 1  # not again before not_before


def test_after_the_third_retry_the_failure_stands(ct, tg, tools_sock, fleet, targets):
    fleet.add("w")
    failing_tools(tools_sock, TRANSIENT_ERROR)
    seed_db(ct, item_row("w", {"manual": True}, attempts=3))
    bridge = boot(ct, tg, targets)
    wait_rows(bridge, ct, "SELECT status FROM wt_runs", [("failed",)])
    assert query_db(ct, "SELECT status, attempts, not_before FROM wt_items") == [("failed", 3, None)]
    assert query_db(ct, "SELECT error FROM wt_runs") == [(f"step mail: {TRANSIENT_ERROR}",)]


def test_a_failure_that_does_not_sound_temporary_is_not_retried(ct, tg, tools_sock, fleet, targets):
    fleet.add("w")
    failing_tools(tools_sock, "no such mailbox")
    seed_db(ct, item_row("w", {"manual": True}))
    bridge = boot(ct, tg, targets)
    wait_rows(bridge, ct, "SELECT status FROM wt_runs", [("failed",)])
    assert query_db(ct, "SELECT status, attempts FROM wt_items") == [("failed", 0)]


TODOIST = '\n[[steps]]\nid = "task"\ntype = "adapter"\nop = "todoist.add"\nargs = { content = "x", project = "School" }\n'


def test_a_temporary_failure_after_an_action_is_never_retried_and_a_high_risk_watcher_says_it_acted(ct, tg, tools_sock, fleet,
                                                                                                    targets):
    fleet.add("w", toml_of("w", steps=STEP_MAIL + TODOIST + '\n[[steps]]\nid = "late"\ntype = "adapter"\nop = "gmail.show"\n'
                                                              'args = { ids = ["m2"] }\n'), risk="high")

    def answer(request, seen):
        return {"ok": False, "error": TRANSIENT_ERROR} if request["step"] == "late" else {"ok": True, "text": "done"}
    tools_sock.on("watch.run", answer)
    seed_db(ct, item_row("w", {"manual": True}))
    bridge = boot(ct, tg, targets)
    wait_rows(bridge, ct, "SELECT status, actions FROM wt_runs", [("failed", 1)])
    (run_id,) = [r[0] for r in query_db(ct, "SELECT id FROM wt_runs")]
    assert query_db(ct, "SELECT status, attempts FROM wt_items") == [("failed", 0)]
    assert query_db(ct, "SELECT summary FROM wt_runs") == [("mail:ok, task:ok, late:error",)]
    # ampi-tools has no report of its own for this watcher, so the bridge says what was done
    assert bridge.wait_for(lambda: owner_texts(tg), 10, "the notice") == [f"🔴 Watcher w acted (run {run_id}): mail; task"]
    assert tools_sock.seen("watch.settings")[0].request == {"cmd": "watch.settings", "name": "w", "profile": "main"}


def test_a_high_risk_watcher_that_acted_stays_quiet_when_ampi_tools_reports_it_itself(ct, tg, tools_sock, fleet, targets):
    fleet.add("w", toml_of("w", steps=STEP_MAIL + TODOIST), risk="high")
    tools_sock.on("watch.run", {"ok": True, "text": "done"})
    tools_sock.on("watch.settings", {"ok": True, "reports": True})
    seed_db(ct, item_row("w", {"manual": True}))
    bridge = boot(ct, tg, targets)
    wait_rows(bridge, ct, "SELECT status, actions FROM wt_runs", [("ok", 1)])
    tools_sock.wait_request("watch.settings")
    assert owner_texts(tg) == []


# --- failures in a row ---------------------------------------------------------------------------------------------------

def test_five_failed_runs_in_a_row_put_the_watcher_in_failing_and_tell_the_owner(ct, tg, tools_sock, fleet, targets):
    fleet.add("w")
    failing_tools(tools_sock, "boom")
    seed_db(ct, *[item_row("w", {"manual": True, "n": n}) for n in range(5)])
    bridge = boot(ct, tg, targets)
    wait_rows(bridge, ct, "SELECT status FROM wt_runs", [("failed",)] * 5)
    notice = bridge.wait_for(lambda: owner_texts(tg), 10, "the notice")
    assert notice == ["⚠️ Watcher w failed 5 times in a row and is paused. Last error: step mail: boom\n"
                      "Resume it with /watcher w once it's fixed."]
    (req,) = [s.request for s in tools_sock.seen("watch.status")]
    assert req == {"cmd": "watch.status", "name": "w", "status": "failing", "profile": "main"}
    assert "parse_mode" not in sends(tg)[0].params


def test_a_run_that_works_breaks_the_streak(ct, tg, tools_sock, fleet, targets):
    fleet.add("w")
    failing_tools(tools_sock, "boom", ok_calls=(5,))
    seed_db(ct, *[item_row("w", {"manual": True, "n": n}) for n in range(6)])
    bridge = boot(ct, tg, targets)
    wait_rows(bridge, ct, "SELECT status FROM wt_runs ORDER BY started, rowid", [("failed",)] * 4 + [("ok",), ("failed",)])
    bridge.wait_for(lambda: owner_texts(tg), 10, "the message of the run that worked")
    assert owner_texts(tg) == ["🔔 w\n\ndone: MAILTEXT"]  # (and no notice of failures)
    assert tools_sock.seen("watch.status") == []


# --- daily caps ----------------------------------------------------------------------------------------------------------

AGENT = ('\n[[steps]]\nid = "think"\ntype = "llm"\nmode = "agent"\nmodel = "sonnet"\nprompt = "prompts/think.md"\n'
         'input = "{{steps.mail.text}}"\ntools = ["Read"]\n')
THINK = {"prompts/think.md": b"Think about the mail."}
CAPS = {
    "runs": (toml_of("w", limits="runs_per_day = 2"), {}, dict(), "2 runs"),
    "llm": (toml_of("w", steps=STEP_MAIL + AGENT + notify_step(), limits="llm_calls_per_day = 1"), THINK, dict(llm_calls=1), "1 AI calls"),
    "actions": (toml_of("w", steps=STEP_MAIL + TODOIST, limits="actions_per_day = 1"), {}, dict(actions=1), "1 actions"),
}


@pytest.mark.parametrize("which", list(CAPS))
def test_a_watcher_at_its_daily_cap_runs_nothing_and_says_so_once(ct, tg, tools_sock, fleet, targets, which):
    toml, files, used, cap = CAPS[which]
    snap = fleet.add("w", toml, files)
    tools_sock.on("watch.run", {"ok": True, "text": "MAILTEXT"})
    seed_db(ct,
            run_row(rid(1), "w", snap.hash, status="ok", **used),  # (the one run of today that used the allowance of AI calls or actions)
            run_row(rid(2), "w", snap.hash, status="ok"),
            run_row(rid(3), "w", snap.hash, status="ok", test=1, **used),  # (a test doesn't count)
            run_row(rid(4), "w", snap.hash, status="ok", started=ago(days=2), **used),  # (nor does yesterday)
            item_row("w", {"manual": True, "n": 1}), item_row("w", {"manual": True, "n": 2}))
    bridge = boot(ct, tg, targets)
    wait_synced(bridge, tools_sock, "w")
    (notice,) = bridge.wait_for(lambda: owner_texts(tg), 15, "the notice")
    assert notice == f"⏸ Watcher w reached its daily limit ({cap}); it continues tomorrow. New items wait in its queue."
    assert "parse_mode" not in sends(tg)[0].params and sends(tg)[0].params["chat_id"] == OWNER
    assert run_calls(tools_sock) == [] and ct.claude_calls() == []
    assert query_db(ct, "SELECT status FROM wt_items") == [("queued",), ("queued",)]
    assert query_db(ct, "SELECT COUNT(*) FROM wt_runs") == [(4,)]  # (no run was started for the items)


def test_a_cap_on_ai_calls_does_not_stop_a_watcher_without_an_ai_step(ct, tg, tools_sock, fleet, targets):
    snap = fleet.add("w", toml_of("w", limits="llm_calls_per_day = 1"))
    tools_sock.on("watch.run", {"ok": True, "text": "MAILTEXT"})
    seed_db(ct, run_row(rid(1), "w", snap.hash, status="ok", llm_calls=7), item_row("w", {"manual": True}))
    bridge = boot(ct, tg, targets)
    wait_rows(bridge, ct, "SELECT status FROM wt_runs ORDER BY started, rowid", [("ok",), ("ok",)])
    assert owner_texts(tg) == ["🔔 w\n\ndone: MAILTEXT"]


# --- where a watcher's message goes ----------------------------------------------------------------------------------------

def test_a_watcher_with_a_topic_writes_there(ct, tg, tools_sock, fleet, targets):
    fleet.add("w")
    tools_sock.on("watch.run", {"ok": True, "text": "MAILTEXT"})
    tools_sock.on("watch.settings", {"ok": True, "thread": 55})
    seed_db(ct, item_row("w", {"manual": True}))
    bridge = boot(ct, tg, targets)
    (msg,) = bridge.wait_for(lambda: sends(tg), 15, "the message")[:1]
    assert msg.params["message_thread_id"] == 55 and msg.params["text"] == "🔔 w\n\ndone: MAILTEXT"
    assert tools_sock.seen("watch.settings")[0].request == {"cmd": "watch.settings", "name": "w", "profile": "main"}


def test_a_message_the_topic_refuses_goes_to_the_main_chat(ct, tg, tools_sock, fleet, targets):
    fleet.add("w")
    tools_sock.on("watch.run", {"ok": True, "text": "MAILTEXT"})
    tools_sock.on("watch.settings", {"ok": True, "thread": 55})
    tg.fail_400("sendMessage", "Bad Request: message thread not found", token=TOKEN,
                when=lambda c: c.params.get("message_thread_id") == 55)
    seed_db(ct, item_row("w", {"manual": True}))
    bridge = boot(ct, tg, targets)
    first, second = bridge.wait_for(lambda: len(sends(tg)) >= 2 and sends(tg), 15, "the message and its second try")[:2]
    assert (first.status, first.params["message_thread_id"]) == (400, 55)
    assert second.status == 200 and "message_thread_id" not in second.params and second.params["text"] == "🔔 w\n\ndone: MAILTEXT"
    wait_rows(bridge, ct, "SELECT status FROM wt_runs", [("ok",)])


@pytest.mark.parametrize("thread", ["55", None, 0, True])
def test_a_topic_that_is_not_a_number_means_the_main_chat(ct, tg, tools_sock, fleet, targets, thread):
    fleet.add("w")
    tools_sock.on("watch.run", {"ok": True, "text": "MAILTEXT"})
    tools_sock.on("watch.settings", {"ok": True, "thread": thread})
    seed_db(ct, item_row("w", {"manual": True}))
    bridge = boot(ct, tg, targets)
    (msg,) = bridge.wait_for(lambda: sends(tg), 15, "the message")[:1]
    # PYTHON-BUG?: `True` is an int in Python, so a boolean `thread` is taken as topic 1 (a number that isn't one is ignored).
    assert msg.params.get("message_thread_id", 0) == (1 if thread is True else 0)


def test_a_message_telegram_refuses_in_the_main_chat_fails_the_step(ct, tg, tools_sock, fleet, targets):
    fleet.add("w")
    tools_sock.on("watch.run", {"ok": True, "text": "MAILTEXT"})
    tg.fail_400("sendMessage", "Bad Request: chat not found", token=TOKEN, times=5)
    seed_db(ct, item_row("w", {"manual": True}))
    bridge = boot(ct, tg, targets)
    wait_rows(bridge, ct, "SELECT status, error, summary FROM wt_runs", lambda r: r and r[0][0] == "failed")
    (status, error, summary) = query_db(ct, "SELECT status, error, summary FROM wt_runs")[0]
    assert summary == "mail:ok, say:error" and error.startswith("step say: couldn't send the message: ")
    assert "chat not found" in error
