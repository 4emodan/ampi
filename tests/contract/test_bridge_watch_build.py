"""Bridge contract: the watcher builder flow (`watchers build`, the builder's own run, validate, test, propose) and `test`.

The draft of a watcher is a folder in the profile's workspace (watchers/NAME/); tests write it before the bridge starts. The
builder is a claude run of its own (fake claude, started with --model opus); what it asks the watchers socket is decided by
fakes/watch_client.py, which picks its requests by who it descends from.
"""

from __future__ import annotations

import json
import re

import pytest
from contract.bridge_util import OWNER, TOKEN, owner_says, query_db, sends, value_after, wait_claude, wait_sends, write_script
from contract.watch_common import b64, boot, lines, owner_texts, run_calls
from contract.watch_util import (STEP_MAIL, Chat, client_plan, client_replies, fleet, item_row, notify_step, wait_run_file,  # noqa: F401
                                 seed_db, tg_reader, toml_of, wait_synced, workspace)

slow = pytest.mark.slow
TODOIST = '\n[[steps]]\nid = "task"\ntype = "adapter"\nop = "todoist.add"\nargs = { content = "x", project = "School" }\n'
AGENT = ('\n[[steps]]\nid = "think"\ntype = "llm"\nmode = "agent"\nmodel = "sonnet"\nprompt = "prompts/think.md"\n'
         'input = "{{steps.mail.text}}"\ntools = ["Read"]\n')
GMAIL = '[[triggers]]\ntype = "gmail.new"\nquery = "in:inbox"\nevery_minutes = 1\n'
DRAFT_STEPS = STEP_MAIL + TODOIST + AGENT + notify_step("hi {{steps.mail.text}}")


def draft(ct, name: str, toml: str | None = None, files: dict[str, bytes] | None = None) -> dict[str, bytes]:
    """The builder's folder watchers/NAME/ in the workspace; returns the files the snapshot would hold."""
    root = workspace(ct) / "watchers" / name
    out = {"watcher.toml": (toml or toml_of(name, triggers=GMAIL, steps=DRAFT_STEPS)).encode(),
           **({"prompts/think.md": b"Think about the mail."} if toml is None else {}), **(files or {})}
    for rel, data in out.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(data)
    return out


def builder_call(ct) -> dict:
    (call,) = [c for c in ct.claude_calls() if "--model" in c["args"] and value_after(c["args"], "--model") == "opus"]
    return call


def private_call(ct) -> dict:
    (call,) = [c for c in ct.claude_calls() if value_after(c["args"], "--model") != "opus"]
    return call


def sample_tools(tools_sock):
    """The daemon's `run` as a test of the draft reads it: the ids and the metadata of two recent emails."""
    def answer(request, seen):
        (op,) = request["ops"]
        if op["op"] == "gmail.ids":
            return {"ok": True, "ids": ["m2", "m1"][: op["args"]["limit"]]}
        if op["op"] == "gmail.meta":
            return {"ok": True, "items": [{"id": i, "subject": f"Subject {i}", "from": "Office"} for i in op["args"]["ids"]]}
        return {"ok": True, "text": "MAILTEXT"}
    tools_sock.on("run", answer)


# --- test ------------------------------------------------------------------------------------------------------------------

def test_a_test_runs_the_draft_on_recent_items_and_changes_nothing(ct, tg, tools_sock, fleet, targets):
    files = draft(ct, "b1")
    sample_tools(tools_sock)
    bridge = boot(ct, tg, targets)
    wait_synced(bridge, tools_sock)
    (reply,) = Chat(ct, bridge, tg).run({"cmd": "test", "name": "b1", "items": 2})
    hash12 = reply["text"].split("(version ")[1][:12]
    assert reply["ok"] is True
    assert lines(reply["text"]) == lines((
        f"Test of b1 (version {hash12}) on 2 recent item(s); nothing was changed and no messages were sent:\n"
        "\n— item 1: subject: Subject m2\n  mail [ok] {\"text\": \"MAILTEXT\"}\n"
        "  task [ok] {\"text\": \"(test: todoist.add not done)\", \"tested\": false}\n"
        "  think [ok] {\"text\": \"\", \"tested\": false}\n"
        "  say [ok] {\"sent\": false, \"preview\": \"hi MAILTEXT\"}\n"
        "  ▸ would do: todoist.add {\"content\": \"x\", \"project\": \"School\"}\n"
        "  ▸ (agent step think isn't run in a test: it could act)\n"
        "  ▸ hi MAILTEXT\n  → ok\n"
        "\n— item 2: subject: Subject m1\n  mail [ok] {\"text\": \"MAILTEXT\"}\n"
        "  task [ok] {\"text\": \"(test: todoist.add not done)\", \"tested\": false}\n"
        "  think [ok] {\"text\": \"\", \"tested\": false}\n"
        "  say [ok] {\"sent\": false, \"preview\": \"hi MAILTEXT\"}\n"
        "  ▸ would do: todoist.add {\"content\": \"x\", \"project\": \"School\"}\n"
        "  ▸ (agent step think isn't run in a test: it could act)\n"
        "  ▸ hi MAILTEXT\n  → ok"))
    # nothing was sent anywhere, nothing was acted: the reads went as the bridge's own `run`, never as a watcher's step
    assert run_calls(tools_sock) == []
    assert [c["cmd"] for c in (s.request for s in tools_sock.seen("run"))] == ["run"] * len(tools_sock.seen("run"))
    ops = [s.request["ops"][0]["op"] for s in tools_sock.seen("run")]
    assert ops == ["gmail.ids", "gmail.meta", "gmail.show", "gmail.show"]
    assert tools_sock.seen("run")[0].request["ops"][0]["args"] == {"query": "in:inbox", "limit": 2}
    assert [t for t in owner_texts(tg) if t.startswith("🔔")] == []
    rows = query_db(ct, "SELECT name, hash, item_id, trigger, status, steps_done, llm_calls, actions, test, error, summary FROM wt_runs")
    assert len(rows) == 2 and all(r[:5] == ("b1", rows[0][1], None, "gmail.new", "ok") for r in rows)
    assert all(r[5:] == (4, 0, 0, 1, None, "mail:ok, task:ok, think:ok, say:ok") for r in rows)
    (run_id,) = [r[0] for r in query_db(ct, "SELECT id FROM wt_runs ORDER BY started, rowid LIMIT 1")]
    data = wait_run_file(bridge, ct, run_id, "b1")
    assert data["test"] is True and data["status"] == "ok" and data["item"] == {"id": "m2", "subject": "Subject m2", "from": "Office"}
    assert data["previews"][0] == 'would do: todoist.add {"content": "x", "project": "School"}'
    assert query_db(ct, "SELECT COUNT(*) FROM wt_items") == [(0,)]


def test_a_test_whose_samples_cannot_be_read_runs_on_one_empty_item(ct, tg, tools_sock, fleet, targets):
    draft(ct, "b1", toml_of("b1", triggers=GMAIL, steps=notify_step("subject {{item.subject}}")))
    tools_sock.on("run", {"ok": False, "error": "gmail is off"})
    bridge = boot(ct, tg, targets)
    wait_synced(bridge, tools_sock)
    (reply,) = Chat(ct, bridge, tg).run({"cmd": "test", "name": "b1"})
    assert reply["ok"] is True
    assert lines(reply["text"])[2:] == ["— item 1: {}", '  say [ok] {"sent": false, "preview": "subject "}', "  ▸ subject ", "  → ok"]


def test_a_manual_draft_is_tested_on_one_made_up_item(ct, tg, tools_sock, fleet, targets):
    draft(ct, "b1", toml_of("b1"))
    bridge = boot(ct, tg, targets)
    wait_synced(bridge, tools_sock)
    (reply,) = Chat(ct, bridge, tg).run({"cmd": "test", "name": "b1", "items": 5})
    assert re.fullmatch(r"Test of b1 \(version [0-9a-f]{12}\) on 1 recent item\(s\); nothing was changed and no messages were sent:\n"
                        r"\n— item 1: time: \d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00\n  mail \[ok\] \{\}\n"
                        r"  say \[ok\] \{\"sent\": false, \"preview\": \"done: \"\}\n  ▸ done: \n  → ok", reply["text"]), reply


@pytest.mark.parametrize("setup, text", [
    ("none", "Invalid: watchers/zz/watcher.toml doesn't exist"),
    ("link", "Invalid: watchers/zz/watcher.toml is a link; use plain files and folders"),
    ("broken", None),
])
def test_validate_and_test_refuse_a_draft_that_is_missing_linked_or_broken(ct, tg, tools_sock, fleet, targets, setup, text):
    root = workspace(ct) / "watchers" / "zz"
    if setup != "none":
        root.mkdir(parents=True)
    if setup == "link":
        (root / "real.toml").write_text(toml_of("zz"))
        (root / "watcher.toml").symlink_to(root / "real.toml")
    if setup == "broken":
        (root / "watcher.toml").write_text('name = "zz"\ndescription = "x"\n')  # (no steps)
    bridge = boot(ct, tg, targets)
    wait_synced(bridge, tools_sock)
    validate, test = Chat(ct, bridge, tg).run({"cmd": "validate", "name": "zz"}, {"cmd": "test", "name": "zz"})
    assert validate == test and validate["ok"] is False and validate["text"].startswith("Invalid: ")
    if text:
        assert validate["text"] == text
    assert query_db(ct, "SELECT COUNT(*) FROM wt_runs") == [(0,)]


def test_the_thirtieth_test_of_a_day_is_the_last(ct, tg, tools_sock, fleet, targets):
    draft(ct, "b1", toml_of("b1"))
    bridge = boot(ct, tg, targets)
    wait_synced(bridge, tools_sock)
    replies = Chat(ct, bridge, tg).run(*[{"cmd": "test", "name": "b1"}] * 31)
    assert [r["ok"] for r in replies] == [True] * 31
    assert all(r["text"].startswith("Test of b1") for r in replies[:30])
    assert replies[30]["text"] == "30 watcher tests today is the limit (they use AI calls); try again tomorrow."
    assert query_db(ct, "SELECT COUNT(*) FROM wt_runs") == [(30,)]


# --- build and the builder -------------------------------------------------------------------------------------------------

def test_build_starts_the_builder_and_it_can_validate_test_and_propose(ct, tg, tools_sock, fleet, targets):
    files = draft(ct, "b1")
    sample_tools(tools_sock)
    tools_sock.on("watch.propose", {"ok": True, "risk": "medium", "approval": 12})
    write_script(ct, client_plan(ct, {
        "private": [{"cmd": "build", "name": "b1", "text": "mail me a summary"}, {"cmd": "build", "name": "b2", "text": "another"}],
        "builder": [{"cmd": "validate", "name": "b1"}, {"cmd": "test", "name": "b1", "items": 1}, {"cmd": "propose", "name": "b1"},
                    {"cmd": "show", "name": "b2"}, {"cmd": "run", "name": "b1"}]}))
    bridge = boot(ct, tg, targets)
    wait_synced(bridge, tools_sock)
    owner_says(tg, "please watch my mail for school news")
    calls = wait_claude(ct, bridge, 2, timeout=60)
    told = wait_sends(bridge, tg, 1, where=lambda c: c.params["text"].startswith("🛠"), timeout=30)[0]
    mine, builder = private_call(ct), builder_call(ct)
    # the private run: the first build starts, the second waits for the first
    assert client_replies(mine) == [
        {"ok": True, "text": "The watcher builder (Opus) is working on b1. It reports back here and then the owner gets the proposal "
                             "with buttons. Nothing runs before the owner approves."},
        {"ok": True, "text": "The builder is already working on another watcher; one at a time. Wait for its report."}]
    # the builder run: its own request, its own session, its own tools
    prompt = ("Build the watcher `b1`.\nThe owner's request (their own words): please watch my mail for school news\n"
              "Ampi's summary of what they want: mail me a summary\n\nWrite the files in watchers/b1/, then run "
              "`watchers validate b1`, `watchers test b1` and `watchers propose b1`.")
    assert builder["prompt"] == prompt
    assert value_after(builder["args"], "--allowedTools") == "Read,Glob,Grep,Bash(watchers:*),Edit(./watchers/b1/**),Write(./watchers/b1/**)"
    system = value_after(builder["args"], "--append-system-prompt")
    assert "{NAME}" not in system and "{LIB_CATALOG}" not in system and "b1" in system and "(no shared helpers installed)" in system
    flag, session = ("--session-id", value_after(builder["args"], "--session-id"))
    assert "--resume" not in builder["args"] and "--mcp-config" not in builder["args"] and builder["origin"] is None
    assert query_db(ct, "SELECT name, session_id, started, request, requester, chat_id, thread_id FROM wt_builders") == [
        ("b1", session, 1, "please watch my mail for school news", "you in chat (main chat)", OWNER, 0)]
    assert [s.request["origin"] for s in tools_sock.seen("runs.register")] == ["private"]  # (the builder never talks to ampi-tools)
    validate, test, propose, show_b2, run = client_replies(builder)
    assert validate["ok"] is True and validate["text"].startswith("Valid (version ") and "Steps:\n  mail: gmail.show" in validate["text"]
    assert test["ok"] is True and test["text"].startswith("Test of b1 (version ") and "on 1 recent item(s)" in test["text"]
    assert show_b2 == {"ok": False, "text": "The builder of b1 can only work on b1."}
    assert run == {"ok": False, "text": "`watchers run` isn't available here."}
    # the proposal: the files as written, the owner's own words, the test's report (already made: not made again)
    (req,) = [s.request for s in tools_sock.seen("watch.propose")]
    hash12 = validate["text"][len("Valid (version "):][:12]
    assert req == {"cmd": "watch.propose", "name": "b1", "profile": "main", "files": {p: b64(d) for p, d in files.items()},
                   "request": "please watch my mail for school news", "requester": "you in chat (main chat)",
                   "test_text": test["text"][:6000]}
    assert propose == {"ok": True, "text": f"Proposed b1 (version {hash12}, risk medium). The owner got the request with buttons (#12). "
                                           "Tell them briefly what it does; don't propose again unless they ask for changes."}
    assert len(query_db(ct, "SELECT id FROM wt_runs WHERE test = 1")) == 1  # (the one test the builder asked for)
    # what the builder answered comes to the owner, in the chat the build was asked for
    assert told.params["text"].startswith("🛠 <b>") or told.params["text"].startswith("🛠 Watcher builder · b1\n\n")
    assert "echo: Build the watcher `b1`" in told.params["text"] or "echo: Build the watcher" in told.params["text"]


def test_propose_runs_a_test_first_when_the_builder_has_not_and_says_why_it_failed(ct, tg, tools_sock, fleet, targets):
    draft(ct, "b1")
    sample_tools(tools_sock)
    tools_sock.on("watch.propose", {"ok": False, "error": "the owner is on holiday"})
    write_script(ct, client_plan(ct, {"private": [{"cmd": "build", "name": "b1", "text": "x"}],
                                      "builder": [{"cmd": "propose", "name": "b1", "here": True}, {"cmd": "propose", "name": "b1"}]}))
    bridge = boot(ct, tg, targets)
    wait_synced(bridge, tools_sock)
    owner_says(tg, "watch it")
    wait_claude(ct, bridge, 2, timeout=60)
    here, plain = client_replies(builder_call(ct))
    assert here == {"ok": True, "text": "Not proposed: this build was asked for in the main chat, not in a topic; leave out --here (its "
                                        "messages come to the main chat)."}
    assert plain == {"ok": True, "text": "Not proposed: the owner is on holiday"}
    (req,) = [s.request for s in tools_sock.seen("watch.propose")]
    assert req["test_text"].startswith("Test of b1 (version ")
    assert len(query_db(ct, "SELECT id FROM wt_runs WHERE test = 1")) == 2  # (one test run for each of the two sample emails)


def test_a_build_asked_for_in_a_topic_reports_there_and_can_propose_here(ct, tg, tools_sock, fleet, targets):
    draft(ct, "b1")
    sample_tools(tools_sock)
    tools_sock.on("watch.propose", {"ok": True, "risk": "low", "approval": 3})
    write_script(ct, client_plan(ct, {"private": [{"cmd": "build", "name": "b1", "text": "x"}],
                                      "builder": [{"cmd": "propose", "name": "b1", "here": True}]}))
    bridge = boot(ct, tg, targets)
    wait_synced(bridge, tools_sock)
    owner_says(tg, "from a topic", thread=77)
    wait_claude(ct, bridge, 2, timeout=60)
    told = wait_sends(bridge, tg, 1, where=lambda c: c.params["text"].startswith("🛠"), timeout=30)[0]
    assert told.params["message_thread_id"] == 77
    assert query_db(ct, "SELECT requester, chat_id, thread_id FROM wt_builders") == [("you in chat (topic 77)", OWNER, 77)]
    (req,) = [s.request for s in tools_sock.seen("watch.propose")]
    assert req["deliver"] == 77 and req["requester"] == "you in chat (topic 77)" and req["request"] == "from a topic"


def test_a_change_to_a_watcher_that_exists_starts_the_builder_with_its_session(ct, tg, tools_sock, fleet, targets):
    fleet.add("w")
    write_script(ct, client_plan(ct, {"private": [
        {"cmd": "build", "name": "w", "text": "make it quieter"},  # (exists: use --change)
        {"cmd": "build", "name": "nx", "text": "x", "change": True},
        {"cmd": "build", "name": "w", "text": "make it quieter", "change": True}, ]}))
    bridge = boot(ct, tg, targets)
    wait_synced(bridge, tools_sock, "w")
    owner_says(tg, "it talks too much")
    wait_claude(ct, bridge, 2, timeout=60)
    first, none, change = client_replies(private_call(ct))
    assert first == {"ok": True, "text": 'w exists already; use `watchers build w --change "..."`.'}
    assert none == {"ok": True, "text": "There is no watcher nx to change."}
    assert change["ok"] is True and change["text"].startswith("The watcher builder (Opus) is working on w.")
    assert builder_call(ct)["prompt"] == ("The owner wants a change to the watcher `w`.\nTheir words: it talks too much\n"
                                          "Ampi's summary: make it quieter\n\nUpdate the files in watchers/w/, validate, test, propose.")


def test_build_refuses_a_missing_or_too_long_request(ct, tg, tools_sock, fleet, targets):
    bridge = boot(ct, tg, targets)
    wait_synced(bridge, tools_sock)
    said = "Say what the watcher should do (up to 4000 characters)."
    replies = Chat(ct, bridge, tg).run({"cmd": "build", "name": "b1"}, {"cmd": "build", "name": "b1", "text": "   "},
                                       {"cmd": "build", "name": "b1", "text": "x" * 4001}, {"cmd": "build", "text": "x"})
    assert replies[:3] == [{"ok": True, "text": said}] * 3
    # PYTHON-BUG?: a `build` without a name raises in the handler (the name is None where a string is expected): the socket is closed
    # without a reply and the bridge logs "watchers command failed". (A reply like "Bad watcher name." would be the tidy answer.)
    assert replies[3] == {"error": "no reply"}
    assert len(ct.claude_calls()) == 1  # (only the private run itself: no builder started)


def test_the_eleventh_build_of_a_day_is_refused(ct, tg, tools_sock, fleet, targets):
    bridge = boot(ct, tg, targets)
    wait_synced(bridge, tools_sock)
    replies = Chat(ct, bridge, tg).run(*[({"cmd": "build", "name": f"b{n}", "text": "x"}, 0, "The builder is already working") for n in range(11)], timeout=90)
    assert len(replies) == 11, ct.claude_calls()[0]["script"]
    assert all(r["text"].startswith("The watcher builder (Opus) is working on b") for r in replies[:10])
    assert replies[10] == {"ok": True, "text": "10 watcher builds today is the limit; try again tomorrow."}
