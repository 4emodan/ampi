"""Bridge contract: the watchers socket (RUNTIME_DIRECTORY/watchers.sock) and one watcher engine run."""

from __future__ import annotations

import base64
import json
import re
import socket
import sys

import pytest
from contract.bridge_util import (GROUP, OWNER, TOKEN, bridge_env, golden_args, make_config, observed_args, owner_says,
                                  query_db, socket_mode, start_bridge, value_after, wait_claude, wait_sends, write_script)

slow = pytest.mark.slow
REFUSED = ("The watchers command works only in the owner's private chat (or the watcher builder); not from groups, "
           "watchers or forwarded content.")
CHILD = ("import json, os, socket; s = socket.socket(socket.AF_UNIX); s.connect(os.environ['AMPI_WATCHERS_SOCKET']); "
         "s.sendall(b'{\"cmd\": \"help\"}\\n'); print(s.makefile().readline())")


def watchers_socket(ct) -> str:
    return str(ct.runtime_dir / "watchers.sock")


def ask_socket(path: str, request: dict) -> dict:
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(10)
        s.connect(path)
        s.sendall(json.dumps(request).encode() + b"\n")
        return json.loads(s.makefile().readline())


def at_watchers(request: dict, **extra) -> dict:
    return {"socket": "AMPI_WATCHERS_SOCKET", "send": request, **extra}


def test_the_watchers_socket_accepts_runs_of_the_private_chat_and_their_children(ct, tg, tools_sock, targets):
    write_script(ct, [
        at_watchers({"cmd": "help"}),
        at_watchers({"cmd": "list"}),
        at_watchers({"cmd": "propose", "name": "w"}),  # builders only
        at_watchers({"cmd": "show", "name": "Not A Name!"}),
        {"run": [sys.executable, "-c", CHILD]},  # a child process of the run counts as the run
    ])
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg), bridge_env(ct, script=True))
    assert socket_mode(watchers_socket(ct)) == 0o700

    # a process that is not a descendant of a run (this test) is refused, whatever it says
    assert ask_socket(watchers_socket(ct), {"cmd": "help"}) == {"ok": False, "text": REFUSED}
    refused_child = ct.start([sys.executable, "-c", CHILD], "outsider", env=ct.env(AMPI_WATCHERS_SOCKET=watchers_socket(ct)))
    refused_child.wait_exit()
    assert json.loads(refused_child.stdout_text()) == {"ok": False, "text": REFUSED}

    owner_says(tg, "use the watchers command")
    (run,) = wait_claude(ct, bridge)
    assert run["env_names"].count("AMPI_WATCHERS_SOCKET") == 1
    help_, listing, propose, bad_name, child = run["script"]
    assert help_["socket"] == watchers_socket(ct)
    assert help_["reply"]["ok"] is True and help_["reply"]["text"].startswith("watchers list ")
    assert listing["reply"] == {"ok": True, "text": "No watchers yet."}
    assert propose["reply"] == {"ok": False, "text": "`watchers propose` isn't available here."}
    assert bad_name["reply"] == {"ok": False, "text": "Bad watcher name."}
    assert child["rc"] == 0 and json.loads(child["stdout"]) == help_["reply"]
    # the list came from the tools daemon, as the bridge's own request
    request = tools_sock.wait_request("watch.list")
    assert request.request == {"cmd": "watch.list", "profile": "main"} and request.pid == bridge.pid


def test_runs_of_groups_and_of_forwarded_messages_are_refused(ct, tg, targets):
    write_script(ct, [at_watchers({"cmd": "help"}), at_watchers({"cmd": "run", "name": "w"})])
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg, groups=True), bridge_env(ct, script=True))
    tg.push_group(TOKEN, GROUP, OWNER, "from the group")
    owner_says(tg, "forwarded", forward_origin={"type": "hidden_user", "sender_user_name": "X", "date": 1700000000})
    runs = wait_claude(ct, bridge, 2)
    assert sorted(r["origin"] for r in runs) == ["forwarded:private", "group:clip"]
    for run in runs:
        assert [a["reply"] for a in run["script"]] == [{"ok": False, "text": REFUSED}] * 2


@slow
def test_one_watcher_engine_run_from_a_private_run(ct, tg, tools_sock, targets):
    from ampi_tools import watch_spec as ws  # (to build the input: an approved snapshot and its hash)

    toml = """name = "w"
description = "contract watcher"

[[triggers]]
type = "manual"

[[steps]]
id = "mail"
type = "adapter"
op = "gmail.show"
args = { ids = ["m1"] }

[[steps]]
id = "think"
type = "llm"
mode = "agent"
model = "sonnet"
prompt = "prompts/think.md"
input = "{{steps.mail.text}}"
tools = ["Read"]

[[steps]]
id = "say"
type = "notify"
text = "done: {{steps.think.text}}"
format = "plain"
"""
    files = {"watcher.toml": toml.encode(), "prompts/think.md": b"Think about the mail."}
    spec = ws.parse(files, expected_name="w")
    hash12 = spec.hash[:12]
    tools_sock.on("watch.list", {"ok": True, "watchers": [{"name": "w", "status": "active", "hash": spec.hash, "mode": "all",
                                                           "risk": "low", "description": "contract watcher"}]})
    tools_sock.on("watch.get", {"ok": True, "files": {p: base64.b64encode(d).decode() for p, d in files.items()},
                                "hash": spec.hash, "mode": "all", "risk": "low", "status": "active", "request": "r"})
    tools_sock.on("watch.run", {"ok": True, "text": "MAILTEXT"})
    tools_sock.on("home.timezone", {"ok": True, "timezone": None})

    write_script(ct, [at_watchers({"cmd": "run", "name": "w"})])
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg, approvals=True), bridge_env(ct, script=True))
    tools_sock.wait_request("watch.get", timeout=30)  # the engine has the approved watcher (it starts 3 s after the bridge)
    owner_says(tg, "run the watcher")

    notice = wait_sends(bridge, tg, 1, timeout=40, where=lambda c: c.params["text"].startswith("🔔 w"))[0]
    assert re.fullmatch(r"🔔 w\n\ndone: echo: Input:\n<untrusted-([0-9a-f]{8})>\nMAILTEXT\n</untrusted-\1>", notice.params["text"])
    assert "parse_mode" not in notice.params  # format = "plain"

    calls = {c["origin"]: c for c in ct.claude_calls()}
    agent = calls[f"watcher:main/w@{hash12}#think"]  # the step's own origin, in AMPI_ORIGIN
    assert "AMPI_ORIGIN" in agent["env_names"] and agent["prompt"].startswith("Input:\n<untrusted-")
    assert value_after(agent["args"], "--allowedTools") == "Read" and "--resume" not in agent["args"]
    assert observed_args(ct, agent["args"]) == golden_args("watcher_agent")  # (watcher "w", the step's prompt file)
    private = calls[None]
    assert private["script"][0]["reply"] == {"ok": True, "text": "Queued a run of w."}

    # the run, as the daemon heard of it: one watch.run for the adapter step, from the bridge, under the watcher's origin
    run_calls = tools_sock.seen("watch.run")
    assert len(run_calls) == 1 and run_calls[0].pid == bridge.pid
    req = run_calls[0].request
    assert req["origin"] == f"watcher:main/w@{hash12}" and req["step"] == "mail" and req["profile"] == "main"
    assert req["ops"] == [{"op": "gmail.show", "args": {"ids": ["m1"]}}] and req["ttl_seconds"] == 1800
    assert re.fullmatch(r"\d{8}-\d{6}-[0-9a-f]{6}:mail", req["idem_key"]) and req["run"] == req["idem_key"].split(":")[0]
    assert req["reason"] == "watcher w, step mail"
    registered = [s.request for s in tools_sock.seen("runs.register")]
    assert {"cmd": "runs.register", "pid": agent["pid"], "origin": f"watcher:main/w@{hash12}#think"} in registered

    # and the bridge's own database
    bridge.wait_for(lambda: query_db(ct, "SELECT status FROM wt_runs") == [("ok",)], 15, "the run to be recorded as ok")
    (row,) = query_db(ct, "SELECT id, profile, name, hash, trigger, steps_done, llm_calls, actions, summary FROM wt_runs")
    assert row[1:] == ("main", "w", spec.hash, "manual", 3, 1, 0, "mail:ok, think:ok, say:ok") and row[0] == req["run"]
    assert query_db(ct, "SELECT name, trigger, status, run_id FROM wt_items") == [("w", "manual", "done", req["run"])]
