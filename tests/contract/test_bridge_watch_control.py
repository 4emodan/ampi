"""Bridge contract: the watchers control socket, command by command and caller by caller.

A claude run (fake claude, script mode) runs fakes/watch_client.py, a child process of the run, which asks the socket in
$AMPI_WATCHERS_SOCKET. The bridge decides who calls from the process tree: the run the caller descends from, and what kind of
run that is. The client picks its requests by the kind of run it descends from (see its docstring), so one script serves all.

Commands: READ_CMDS (list show runs logs space audit lib help), PRIVATE_CMDS (those and validate test build pause run retry),
LIMITED_CMDS (list help lib pause: all a topic with limits of its own gets), BUILDER_CMDS (list lib help show validate test propose,
the last three only for its own watcher), and in social mode only `run instagram-dms`, once per 600 s.
"""

from __future__ import annotations

import json
import re
import socket
import sys

import pytest
from contract.bridge_util import (ALLOWED_TOOLS, GROUP, OWNER, TOKEN, make_config, owner_says, query_db, start_bridge, toml,
                                  value_after, wait_claude, wait_sends, write_script)
from contract.watch_common import boot, lines, owner_texts, run_calls
from contract.watch_util import (STEP_MAIL, Chat, client_plan, client_replies, fleet, item_row, iso, ago, notify_step,  # noqa: F401
                                 rid, run_file_path, run_row, seed_db, tg_reader, toml_of, utcnow, wait_rows, wait_synced, workspace)

slow = pytest.mark.slow
REFUSED = ("The watchers command works only in the owner's private chat (or the watcher builder); not from groups, "
           "watchers or forwarded content.")
SOCIAL_ONLY = "In social mode only `instagram dms` (the instagram-dms watcher) can be started here."
READ_CMDS = ["list", "show", "runs", "logs", "space", "audit", "lib", "help"]
PRIVATE_CMDS = READ_CMDS + ["validate", "test", "build", "pause", "run", "retry"]
LIMITED_CMDS = ["list", "help", "lib", "pause"]
BUILDER_CMDS = ["list", "lib", "help", "show", "validate", "test", "propose"]
EVERY_CMD = sorted(set(PRIVATE_CMDS) | {"propose"})

HELP = """watchers list                         all watchers, status, risk, today's runs
watchers show NAME                     what a watcher does, its permissions and limits
watchers runs NAME [--limit N]         recent runs
watchers logs RUN_ID                   every step of one run (inputs, outputs, errors)
watchers space NAME                    the watcher's saved data
watchers audit NAME                    actions it took (from ampi-tools)
watchers lib                           shared helper scripts
watchers build NAME "what it should do"           (owner's chat) start the builder (Opus)
watchers build NAME --change "what to change"     (owner's chat) change an existing watcher
watchers validate NAME / test NAME [--items N]    check the files in watchers/NAME/ / dry run on recent items
watchers propose NAME [--here]         (builder only) send the owner the approval request; --here: its messages
                                       go to the topic the build was asked for in
watchers pause NAME / run NAME / retry RUN_ID     (owner's chat) pause / run now / retry a failed run
Resuming, deleting and approving are buttons for the owner (/watchers, /watcher NAME)."""


def probe(cmd: str, name: str | None = "w", **extra) -> dict:
    return {"cmd": cmd, **({"name": name} if name is not None else {}), **extra}


def everything(name: str = "w") -> list:
    """One request of every command (and a few that are not commands), for a caller that is refused them all or most."""
    return [probe(c, name, **({"text": "x"} if c == "build" else {"run": "20261208-120000-000001"} if c in ("logs", "retry") else {}))
            for c in EVERY_CMD] + [probe("frobnicate", name), {}, probe("run", "instagram-dms")]


def ask_socket(path: str, line: bytes) -> bytes:
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(10)
        s.connect(path)
        s.sendall(line)
        s.shutdown(socket.SHUT_WR)  # (a last line without its newline is read to the end)
        return s.makefile("rb").readline()


# --- the owner's private chat ---------------------------------------------------------------------------------------------

def test_every_command_from_the_owners_private_chat(ct, tg, tools_sock, fleet, targets):
    snap = fleet.add("w")
    started = {"r1": ago(minutes=5), "r2": ago(minutes=3)}
    r1, r2 = rid(1), rid(2)
    wsp = workspace(ct) / "watchers"
    (wsp / "w").mkdir(parents=True)
    (wsp / "w" / "watcher.toml").write_bytes(snap.files["watcher.toml"])  # (the owner's copy equals the approved one)
    (wsp / "lib").mkdir()
    (wsp / "lib" / "match.py").write_text('"""Match a sender.\n\nSecond paragraph."""\n')
    (wsp / "lib" / "bare.py").write_text("x = 1\n")
    log = {"run": r1, "watcher": "w", "status": "failed", "steps": [{"id": "mail", "status": "error", "error": "boom — é"}]}
    run_file_path(ct, r1).parent.mkdir(parents=True)
    run_file_path(ct, r1).write_text(json.dumps(log))
    seed_db(ct, run_row(r1, "w", snap.hash, status="failed", summary="mail:error", error="step mail: boom", item_id=1,
                        started=started["r1"]),
            run_row(r2, "w", snap.hash, status="ok", summary="mail:ok, say:ok", started=started["r2"], item_id=2),
            item_row("w", {"manual": True, "owner": True, "by": "x", "time": "t"}, status="failed", run_id=r1, id=1),
            item_row("w", {"manual": True}, status="done", run_id=r2, id=2))
    tools_sock.on("watch.run", {"ok": True, "text": "MAILTEXT"})
    tools_sock.on("watch.space_get", {"ok": True, "files": {"seen.json": "WzEsMl0=", "b.txt": "eHh4"}})  # [1,2] and xxx
    tools_sock.on("watch.audit", {"ok": True, "items": [{"run": r1, "op": "todoist.add", "ok": True}, {"op": "é"}]})
    bridge = boot(ct, tg, targets)
    wait_synced(bridge, tools_sock, "w")
    bridge.wait_for(lambda: workspace(ct).joinpath("watchers", "INDEX.md").exists(), 20, "the first status file")
    chat = Chat(ct, bridge, tg)
    asks = [
        ("help", probe("help")), ("list", probe("list")), ("show_none", probe("show", None)), ("show_nx", probe("show", "nx")),
        ("show_w", probe("show", "w")), ("runs_w", probe("runs", "w")), ("runs_1", probe("runs", "w", limit=1)),
        ("runs_nx", probe("runs", "nx")), ("runs_none", probe("runs", None)), ("logs_r1", probe("logs", None, run=r1)),
        ("logs_gone", probe("logs", None, run="20261208-120000-ffffff")), ("logs_bad", probe("logs", None, run="../../etc/passwd")),
        ("logs_none", probe("logs", None)), ("space_w", probe("space", "w")), ("space_nx", probe("space", "nx")),
        ("audit_w", probe("audit", "w")), ("audit_3", probe("audit", "w", limit=3)), ("lib", probe("lib")),
        ("validate_w", probe("validate", "w")), ("validate_nx", probe("validate", "nx")), ("test_w", probe("test", "w")),
        ("build_w", probe("build", "w", text="x")), ("retry_ok", probe("retry", None, run=r2)),
        ("retry_bad", probe("retry", None, run="nonsense")), ("retry_failed", probe("retry", None, run=r1)),
        ("run_w", probe("run", "w")), ("run_nx", probe("run", "nx")), ("pause_w", probe("pause", "w")),
        ("propose", probe("propose", "w")), ("frobnicate", probe("frobnicate")), ("empty", {}), ("array", "[1, 2]"),
        ("not_json", "not json"), ("cut", '{"cmd": "list"'), ("bad1", probe("show", "Not A Name!")), ("bad2", probe("show", "")),
        ("bad3", probe("show", "A")), ("bad4", probe("show", "x" * 41)), ("bad5", {"cmd": "show", "name": 5})]
    got = dict(zip([k for k, _ in asks], chat.run(*[r for _, r in asks])))
    (help_, list_, show_none, show_nx, show_w, runs_w, runs_1, runs_nx, runs_none, logs_r1, logs_gone, logs_bad, logs_none, space_w,
     space_nx, audit_w, audit_3, lib, validate_w, validate_nx, test_w, build_w, retry_ok, retry_bad, retry_failed, run_w, run_nx,
     pause_w, propose, frobnicate, empty, array, not_json, cut, bad1, bad2, bad3, bad4, bad5) = got.values()
    hash12 = snap.hash12
    assert help_ == {"ok": True, "text": HELP}
    assert list_ == {"ok": True, "text": "🟢 w — active · when you ask · today 2 runs, 1 failed, 0 queued\n   contract watcher w"}
    assert show_none == {"ok": True, "text": "Which watcher?"}
    assert show_nx == {"ok": True, "text": "nx\nNot approved yet (or unknown).\nToday: 0 runs, 0 AI calls, 0 actions, 0 failed; 0 queued"}
    assert show_w == {"ok": True, "text": (
        f"w\nStatus: active · mode: all · risk: low · version {hash12}\nRequest: r\nCreated 2026-01-01, approved 2026-01-02\n"
        "Risk: 🟢 low\nWhen: when you ask\nSteps:\n  mail: gmail.show\n  say: message to you\n"
        "It changes nothing: it only reads and messages you.\nLimits: 200 runs, 50 AI calls, 50 actions a day\n"
        "Today: 2 runs, 0 AI calls, 0 actions, 1 failed; 0 queued")}
    newest, oldest = f"{started['r2']} {r2} [ok] mail:ok, say:ok ", f"{started['r1']} {r1} [failed] mail:error · step mail: boom"
    assert runs_w == {"ok": True, "text": f"{newest}\n{oldest}"}
    assert runs_1 == {"ok": True, "text": newest}
    assert runs_nx == runs_none == {"ok": True, "text": "No runs yet."}
    assert logs_r1 == {"ok": True, "text": json.dumps(log, ensure_ascii=False, indent=1)}  # (indent 1, not escaped)
    assert logs_gone == {"ok": True, "text": "No such run."} and logs_bad == logs_none == {"ok": True, "text": "No such run."}
    assert space_w == {"ok": True, "text": "## b.txt (3 bytes)\nxxx\n\n## seen.json (5 bytes)\n[1,2]"}
    assert space_nx == space_w  # (the daemon is asked; it says what it has)
    assert [s.request for s in tools_sock.seen("watch.space_get")][:2] == [
        {"cmd": "watch.space_get", "name": "w", "profile": "main"}, {"cmd": "watch.space_get", "name": "nx", "profile": "main"}]
    assert audit_w["text"] == audit_3["text"] == f'{{"run": "{r1}", "op": "todoist.add", "ok": true}}\n{{"op": "é"}}'
    assert [s.request["limit"] for s in tools_sock.seen("watch.audit")] == [20, 3]
    assert lib == {"ok": True, "text": "### lib/bare\n(no description)\n\n### lib/match\nMatch a sender.\n\nSecond paragraph."}
    assert validate_w["ok"] is True and validate_w["text"] == (
        f"Valid (version {hash12}).\nRisk: 🟢 low\nWhen: when you ask\nSteps:\n  mail: gmail.show\n  say: message to you\n"
        "It changes nothing: it only reads and messages you.\nLimits: 200 runs, 50 AI calls, 50 actions a day")
    assert validate_nx == {"ok": False, "text": "Invalid: watchers/nx/watcher.toml doesn't exist"}
    assert build_w == {"ok": True, "text": 'w exists already; use `watchers build w --change "..."`.'}
    assert re.fullmatch(rf"Test of w \(version {hash12}\) on 1 recent item\(s\); nothing was changed and no messages were sent:\n"
                        r"\n— item 1: time: \d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00\n  mail \[ok\] \{\}\n"
                        r"  say \[ok\] \{\"sent\": false, \"preview\": \"done: \"\}\n  ▸ done: \n  → ok", test_w["text"]), test_w
    assert retry_ok == {"ok": True, "text": f"Run {r2} ended as ok; only failed runs can be retried."}
    assert retry_bad == {"ok": True, "text": "No such run."}
    assert retry_failed == {"ok": True, "text": "Queued w again with the same item."}
    assert run_w == {"ok": True, "text": "Queued a run of w."} and run_nx == {"ok": True, "text": "nx isn't an active watcher."}
    assert pause_w == {"ok": True, "text": "Paused w."}
    assert tools_sock.seen("watch.status")[0].request == {"cmd": "watch.status", "name": "w", "status": "paused", "profile": "main"}
    assert propose == {"ok": False, "text": "`watchers propose` isn't available here."}
    assert frobnicate == {"ok": False, "text": "`watchers frobnicate` isn't available here."}
    # PYTHON-BUG?: a request without a command (or that is not an object) is answered as if the command were called "None".
    assert empty == array == {"ok": False, "text": "`watchers None` isn't available here."}
    assert not_json == cut == {"error": "no reply"}  # (a line that is not JSON gets no answer: the socket just closes)
    assert [bad["text"] for bad in (bad1, bad2, bad3, bad4, bad5)] == ["Bad watcher name."] * 5
    assert all(bad["ok"] is False for bad in (bad1, bad2, bad3, bad4, bad5))


def test_run_and_retry_queue_items_and_a_retry_is_never_the_owners_own_tap(ct, tg, tools_sock, fleet, targets):
    snap = fleet.add("w")
    tools_sock.on("watch.run", {"ok": True, "text": "MAILTEXT"})
    r1, r2 = rid(1), rid(2)
    seed_db(ct, run_row(r1, "w", snap.hash, status="failed", item_id=1), run_row(r2, "w", snap.hash, status="maybe", item_id=2),
            item_row("w", {"manual": True, "owner": True, "by": "the owner (button)", "time": "t"}, status="failed", run_id=r1, id=1),
            item_row("w", {"manual": True, "owner": True, "by": "the owner (button)", "time": "t"}, status="failed", run_id=r2, id=2))
    bridge = boot(ct, tg, targets)
    wait_synced(bridge, tools_sock, "w")
    ran, retried_failed, retried_maybe = Chat(ct, bridge, tg).run(probe("run", "w"), probe("retry", None, run=r1), probe("retry", None, run=r2))
    assert ran == {"ok": True, "text": "Queued a run of w."}
    assert retried_failed == retried_maybe == {"ok": True, "text": "Queued w again with the same item."}  # (failed and maybe runs can be)
    wait_rows(bridge, ct, "SELECT status FROM wt_runs WHERE id NOT IN (?, ?)", lambda r: len(r) == 3 and set(r) == {("ok",)}, args=(r1, r2))
    # a retry asked for in chat is not a tap of the owner's own ("owner": true), so a DM watcher keeps to its quiet hours
    items = [json.loads(r[0]) for r in query_db(ct, "SELECT item FROM wt_items ORDER BY id")]
    assert items[0] == items[1] == {"manual": True, "owner": False, "by": "the owner (button)", "time": "t"}
    assert items[2]["by"] == "Ampi in chat" and items[2]["owner"] is False and items[2]["manual"] is True
    assert query_db(ct, "SELECT status FROM wt_items ORDER BY id") == [("done",)] * 3


# --- the owner's chat, in a topic with limits of its own -------------------------------------------------------------------

def test_a_topic_with_limits_gets_only_list_help_lib_and_pause(ct, tg, tools_sock, fleet, targets):
    fleet.add("w")
    tools_sock.on("topic.get", {"ok": True, "restricted": True, "limited": True})
    bridge = boot(ct, tg, targets)
    wait_synced(bridge, tools_sock, "w")
    replies = Chat(ct, bridge, tg).run(*[probe(c, "w", **({"text": "x"} if c == "build" else {"run": "r"} if c in ("logs", "retry") else {}))
                                         for c in EVERY_CMD], probe("frobnicate"))
    by_cmd = dict(zip(EVERY_CMD + ["frobnicate"], replies))
    assert by_cmd["help"]["text"] == HELP and by_cmd["list"]["text"].startswith("🟢 w — active")
    assert by_cmd["lib"] == {"ok": True, "text": "(no shared helpers installed)"} and by_cmd["pause"] == {"ok": True, "text": "Paused w."}
    for cmd in set(PRIVATE_CMDS) - set(LIMITED_CMDS):
        assert by_cmd[cmd] == {"ok": False, "text": f"The owner limited this topic: `watchers {cmd}` isn't available here (a watcher "
                                                    "acts and reads with its own permissions)."}, cmd
    # what the private chat does not have is refused first, limited or not
    assert by_cmd["propose"] == {"ok": False, "text": "`watchers propose` isn't available here."}
    assert by_cmd["frobnicate"] == {"ok": False, "text": "`watchers frobnicate` isn't available here."}
    assert query_db(ct, "SELECT COUNT(*) FROM wt_runs") == [(0,)]  # nothing of the refused ran


# --- everyone else ---------------------------------------------------------------------------------------------------------

def test_groups_and_forwarded_messages_are_refused_every_command(ct, tg, tools_sock, fleet, targets):
    fleet.add("w")
    write_script(ct, client_plan(ct, {"group": everything(), "forwarded": everything()}))
    bridge = boot(ct, tg, targets, groups=True)
    wait_synced(bridge, tools_sock, "w")
    tg.push_group(TOKEN, GROUP, OWNER, "from the group")
    owner_says(tg, "forwarded", forward_origin={"type": "hidden_user", "sender_user_name": "X", "date": 1700000000})
    runs = {c["origin"]: c for c in wait_claude(ct, bridge, 2, timeout=40)}
    assert sorted(runs) == ["forwarded:private", "group:clip"]
    n = len(everything())
    for run in runs.values():
        assert client_replies(run) == [{"ok": False, "text": REFUSED}] * n
    assert tools_sock.seen("watch.status") == [] and run_calls(tools_sock) == [] and query_db(ct, "SELECT COUNT(*) FROM wt_runs") == [(0,)]


def test_a_run_of_a_watcher_is_refused_every_command(ct, tg, tools_sock, fleet, targets):
    snap = fleet.add("w", toml_of("w", steps=STEP_MAIL + '\n[[steps]]\nid = "think"\ntype = "llm"\nmode = "agent"\nmodel = "sonnet"\n'
                                                       'prompt = "prompts/think.md"\ninput = "{{steps.mail.text}}"\ntools = ["Read"]\n'),
                     {"prompts/think.md": b"Think about the mail."})
    tools_sock.on("watch.run", {"ok": True, "text": "MAILTEXT"})
    write_script(ct, client_plan(ct, {"watcher": everything()}))
    seed_db(ct, item_row("w", {"manual": True}))
    bridge = boot(ct, tg, targets)
    (call,) = wait_claude(ct, bridge, 1, timeout=40)
    assert call["origin"] == f"{snap.origin}#think"
    assert client_replies(call) == [{"ok": False, "text": REFUSED}] * len(everything())
    wait_rows(bridge, ct, "SELECT status FROM wt_runs", [("ok",)])  # (the watcher itself was not harmed)


def test_a_process_that_is_not_part_of_a_run_is_refused_and_a_bad_line_gets_no_answer(ct, tg, tools_sock, fleet, targets):
    fleet.add("w")
    bridge = boot(ct, tg, targets)
    path = str(ct.runtime_dir / "watchers.sock")
    for request in (b'{"cmd": "list"}\n', b'{"cmd": "run", "name": "w"}\n', b'[]\n', b'"list"\n', b'{"cmd": "help"}'):
        line = ask_socket(path, request)
        assert json.loads(line) == {"ok": False, "text": REFUSED}, request
    assert ask_socket(path, b"not json\n") == b""
    assert tools_sock.seen("watch.list") == [] or all(s.cmd == "watch.list" for s in tools_sock.seen("watch.list"))  # (the engine's own)
    assert tools_sock.seen("watch.status") == []


# --- how far down the process tree the run reaches -------------------------------------------------------------------------

def test_a_descendant_counts_as_the_run_up_to_63_generations_and_not_beyond(ct, tg, tools_sock, fleet, targets):
    """caller_of walks up at most 64 parents from the connecting process: the run itself may be 63 steps up (the client the run
    started is 1 step below it, so a chain of 62 further processes is the deepest that still counts)."""
    bridge = boot(ct, tg, targets)
    wait_synced(bridge, tools_sock)
    ok = {"ok": True, "text": "No watchers yet."}
    under, edge, over, far = Chat(ct, bridge, tg).run((probe("list"), 61), (probe("list"), 62), (probe("list"), 63), (probe("list"), 64),
                                                      timeout=60)
    assert under == edge == ok
    assert over == far == {"ok": False, "text": REFUSED}


# --- the builder -----------------------------------------------------------------------------------------------------------

def test_the_builder_has_its_read_commands_and_its_own_watcher(ct, tg, tools_sock, fleet, targets):
    fleet.add("w")
    root = workspace(ct) / "watchers" / "b1"
    root.mkdir(parents=True)
    (root / "watcher.toml").write_text(toml_of("b1"))
    mine = [probe(c, "b1", **({"text": "x"} if c == "build" else {"run": "r"} if c in ("logs", "retry") else {})) for c in EVERY_CMD]
    other = [probe(c, "w") for c in ("show", "validate", "test", "propose")]
    write_script(ct, client_plan(ct, {"private": [probe("build", "b1", text="make it")],
                                      "builder": [probe("list"), probe("lib"), probe("help"), *mine, *other, probe("show", None),
                                                  probe("list", "Not A Name!")]}))
    bridge = boot(ct, tg, targets)
    wait_synced(bridge, tools_sock, "w")
    owner_says(tg, "build something")
    wait_claude(ct, bridge, 2, timeout=60)
    builder = [c for c in ct.claude_calls() if value_after(c["args"], "--model") == "opus"][0]
    got = client_replies(builder)
    list_, lib, help_ = got[:3]
    by_cmd = dict(zip(EVERY_CMD, got[3:3 + len(mine)]))
    others = got[3 + len(mine):3 + len(mine) + 4]
    show_none, bad = got[-2:]
    assert list_ == {"ok": True, "text": "🟢 w — active · when you ask · today 0 runs, 0 failed, 0 queued\n   contract watcher w"}
    assert lib == {"ok": True, "text": "(no shared helpers installed)"} and help_ == {"ok": True, "text": HELP}
    for cmd in set(EVERY_CMD) - set(BUILDER_CMDS):
        assert by_cmd[cmd] == {"ok": False, "text": f"`watchers {cmd}` isn't available here."}, cmd
    assert by_cmd["show"] == {"ok": True, "text": "b1\nNot approved yet (or unknown).\nToday: 0 runs, 0 AI calls, 0 actions, 0 failed; 0 queued"}
    assert by_cmd["validate"]["text"].startswith("Valid (version ") and by_cmd["test"]["text"].startswith("Test of b1 (version ")
    assert by_cmd["list"]["ok"] and by_cmd["lib"]["ok"] and by_cmd["help"]["ok"]
    assert by_cmd["propose"]["ok"] is True  # (the daemon's answer to watch.propose, whatever it is: the default `ok` has no risk)
    assert others == [{"ok": False, "text": "The builder of b1 can only work on b1."}] * 4
    assert show_none == {"ok": False, "text": "The builder of b1 can only work on b1."}
    assert bad == {"ok": False, "text": "Bad watcher name."}


# --- social mode -----------------------------------------------------------------------------------------------------------

SOCIAL_ON = ("Social mode is on for this conversation: I can read Instagram and Threads here (feeds, profiles, posts, comments), "
             "but no web pages, and whatever I ask to do from here comes to you as a ⚠ request. It stays on until /new (or /reset).")


def social_bridge(ct, tg, targets):
    config = make_config(ct, tg, approvals=True)
    config.write_text(config.read_text().replace(toml(ALLOWED_TOOLS), toml(["Read", "Bash(instagram:*)", "Bash(threads:*)"])))
    from contract.bridge_util import bridge_env
    return start_bridge(ct, targets, tg, config, bridge_env(ct, script=True))


def test_social_mode_may_only_start_the_dm_watcher(ct, tg, tools_sock, fleet, targets):
    fleet.add("instagram-dms", toml_of("instagram-dms"))
    tools_sock.on("watch.run", {"ok": True, "text": "MAILTEXT"})
    dms = probe("run", "instagram-dms")
    nope = [probe(c, "instagram-dms", **({"text": "x"} if c == "build" else {"run": "r"} if c in ("logs", "retry") else {}))
            for c in EVERY_CMD if c != "run"] + [probe("run", "w"), probe("run", None), probe("frobnicate", "instagram-dms"), {}]
    write_script(ct, client_plan(ct, {"social": [*nope, dms, (dms, 0, "A run of instagram-dms is already queued"), dms]}))
    bridge = social_bridge(ct, tg, targets)
    wait_synced(bridge, tools_sock, "instagram-dms")
    owner_says(tg, "/social")
    assert wait_sends(bridge, tg)[0].params["text"] == SOCIAL_ON
    owner_says(tg, "look at my messages")
    (call,) = wait_claude(ct, bridge, 1, timeout=60)
    assert call["origin"] == "forwarded:social"
    got = client_replies(call)
    assert got[:len(nope)] == [{"ok": False, "text": SOCIAL_ONLY}] * len(nope)
    started, gap, again = got[len(nope):]
    assert started == {"ok": True, "text": "Queued a run of instagram-dms."}
    # the run it started has ended by the time the client asks again (it waited while the answer said "already queued"); not again so soon
    assert gap == {"ok": True, "text": "instagram-dms was started from here less than 10 minutes ago; not again yet."}
    assert again == gap
    items = [json.loads(r[0]) for r in query_db(ct, "SELECT item FROM wt_items")]
    assert len(items) == 1 and items[0]["by"] == "Ampi in social mode" and items[0]["owner"] is False and items[0]["manual"] is True
    assert len(run_calls(tools_sock)) == 1
