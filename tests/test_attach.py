import asyncio
import base64
import os
import time
from pathlib import Path

import httpx
import pytest

from ampi_tools import client as cli
from ampi_tools import ops_attach
from ampi_tools import watch_spec as ws
from assistant_bridge import abilities

from test_ampi_tools import BRIDGE_PID, decide, pending, run, tools  # noqa: F401
from test_bot import msg, setup  # noqa: F401

PDF = b"%PDF-1.4 hello"


def op(**kw):
    return {"op": "todoist.attach", "args": {"id": "1", "name": "map.pdf", "path": "inbox/mail/x/map.pdf",
                                             "data": base64.b64encode(PDF).decode(), **kw}}


@pytest.fixture
def att(tools, tmp_path):  # noqa: F811
    daemon, td, _ = tools()
    daemon.services.attach_dir = tmp_path / "attachments"
    state = {"projects": [{"id": "p_in", "name": "Inbox"}], "calls": [], "comment": 200, "upload": 200}

    def server(request):
        path = request.url.path.removeprefix("/api/v1")
        state["calls"].append((request.method, path, request.content))
        if path == "/projects":
            return httpx.Response(200, json={"results": state["projects"]})
        if path == "/uploads" and request.method == "POST":
            return httpx.Response(state["upload"], json={"file_url": "https://files.todoist.com/x", "file_name": "map.pdf", "file_size": 14,
                                                         "file_type": "application/pdf", "resource_type": "file", "image": None})
        if path == "/comments" and request.method == "POST":
            return httpx.Response(state["comment"], json={"id": "c"})
        if path.startswith("/tasks/"):
            return httpx.Response(200, json=td.tasks[path.split("/")[2]])
        return httpx.Response(204)

    daemon.services.todoist_client._client = httpx.AsyncClient(transport=httpx.MockTransport(server))
    return daemon, state, td


def ask(daemon, *ops, pid=1):
    return run(daemon.handle({"cmd": "run", "ops": list(ops) or [op()]}, pid))


def staged(daemon):
    d = daemon.services.attach_dir
    return list(d.iterdir()) if d.exists() else []


def sent(state):
    return [(m, p) for m, p, _ in state["calls"] if m != "GET"]


def test_a_file_is_uploaded_after_approval_only(att):
    daemon, state, _ = att
    resp = ask(daemon)
    assert "approval" in resp and "map.pdf" in resp["text"] and "Buy milk" in resp["text"] and "SHARED" not in resp["text"]
    assert not sent(state) and len(staged(daemon)) == 1
    row = daemon.approvals.get(resp["approval"])
    assert base64.b64encode(PDF).decode() not in row["ops"]
    out = decide(daemon, pending(daemon)[0])
    assert out["status"] == "done", out
    assert sent(state) == [("POST", "/uploads"), ("POST", "/comments")]
    assert PDF in state["calls"][-2][2] and b"https://files.todoist.com/x" in state["calls"][-1][2]
    assert not staged(daemon)


def test_rejected_files_are_gone(att):
    daemon, state, _ = att
    ask(daemon)
    decide(daemon, pending(daemon)[0], approve=False)
    assert not staged(daemon) and not sent(state)


def test_shared_projects_are_said_and_sharing_later_refuses(att):
    daemon, state, td = att
    ask(daemon)
    state["projects"][0]["is_shared"] = True
    assert "SHARED" in ask(daemon)["text"]
    first, second = pending(daemon)
    assert decide(daemon, first)["status"] == "failed" and not sent(state)
    td.tasks["1"]["project_id"] = "p_other"
    assert decide(daemon, second)["status"] == "failed" and not sent(state)


def test_a_changed_or_missing_file_isnt_uploaded(att):
    daemon, state, _ = att
    ask(daemon)
    staged(daemon)[0].write_bytes(b"other")
    assert decide(daemon, pending(daemon)[0])["status"] == "failed" and not sent(state)


@pytest.mark.parametrize("origin", ["group:g", "unknown", "forwarded:private", "watcher:personal/x"])
def test_only_the_owners_chat(att, origin):
    daemon, _, _ = att
    daemon.runs.origin_of = lambda pid: origin
    assert not ask(daemon)["ok"] and not staged(daemon)


def test_limits(att):
    daemon, _, _ = att
    for bad in ([op(data="!!")], [op(data="")], [op()] * 6, [op(), {"op": "todoist.tasks", "args": {}}], [op(resolved={})], [op(name="..")],
                [{"op": "todoist.comment", "args": {"id": "1", "text": "x", "data": "QQ=="}}],
                [op(data="A" * (11 * 1024 * 1024 * 4 // 3))]):
        assert not ask(daemon, *bad)["ok"]
    assert not staged(daemon) and "todoist.attach" in ws.NOT_FOR_WATCHERS
    assert daemon.policy.critical("todoist.attach")


def test_switched_off(att):
    daemon, _, _ = att
    daemon.permissions.db.execute("INSERT INTO settings VALUES ('chat', 'todoist.attach', 'off', 0)")
    assert not ask(daemon)["ok"] and not staged(daemon)


def test_leftovers_are_swept(att):
    daemon, _, _ = att
    ask(daemon)
    old = daemon.services.attach_dir / ("a" * 32)
    old.write_bytes(b"x")
    for f in staged(daemon):
        os.utime(f, (time.time() - 3600,) * 2)
    ops_attach.sweep(daemon.services, daemon.approvals)
    assert not old.exists() and len(staged(daemon)) == 1  # (the waiting one stays)
    daemon.approvals.db.execute("UPDATE approvals SET created=1")
    ops_attach.sweep(daemon.services, daemon.approvals)
    assert not staged(daemon)  # (expired)


def test_a_failed_comment_takes_the_upload_back(att):
    daemon, state, _ = att
    state["comment"] = 400
    ask(daemon)
    assert decide(daemon, pending(daemon)[0])["status"] == "failed"
    assert sent(state)[-1] == ("DELETE", "/uploads") and not staged(daemon)


def test_a_refused_upload_says_so(att):
    daemon, state, _ = att
    state["upload"] = 413
    ask(daemon)
    out = decide(daemon, pending(daemon)[0])
    assert out["status"] == "failed" and "didn't take the file" in out["text"]


def test_names_cant_fake_the_request(att):
    daemon, _, td = att
    td.tasks["1"]["content"] = "A” (project “Private"
    text = ask(daemon, op(name="a.pdf” (x) to “Taxes.pdf"))["text"]
    assert text.count("“") == 4 and "from “inbox/mail/x/map.pdf”" in text


def test_others_dont_see_the_requests(att):
    daemon, _, _ = att
    ask(daemon)
    daemon.runs.origin_of = lambda pid: "private" if pid == 1 else "group:g"
    assert "Attach" not in run(daemon.handle({"cmd": "approvals.list"}, 5))["text"]
    assert "ATTACH" in run(daemon.handle({"cmd": "approvals.list"}, 1))["text"]


def test_a_plan_with_a_wrong_project_adds_nothing(att):
    daemon, state, _ = att
    ops = [{"op": "todoist.add", "args": {"content": "x", "project": p}} for p in ("Inbox", "Inbxo")]
    assert not ask(daemon, *ops)["ok"] and not sent(state)


def test_the_command(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("AMPI_ORIGIN", raising=False)
    f = Path("inbox/mail/2026-01-01/101010_1_Plan.pdf")
    f.parent.mkdir(parents=True)
    f.write_bytes(PDF)
    (o,) = cli.todoist_ops(cli.todoist_parser().parse_args(["attach", "1", f.as_posix()]))
    assert o["args"]["name"] == "Plan.pdf" and o["args"]["path"] == f.as_posix() and base64.b64decode(o["args"]["data"]) == PDF
    for bad in ("../x", "/etc/passwd", ".env", "none.pdf"):
        with pytest.raises(SystemExit):
            cli.attachment(bad)
    monkeypatch.setenv("AMPI_ORIGIN", "group:g")
    with pytest.raises(SystemExit):
        cli.attachment(f.as_posix())


# --- abilities that changed ------------------------------------------------------------------------


def skill(ws_, name, text):
    d = ws_ / ".claude/skills" / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text(text)


def test_a_conversation_hears_of_changed_skills_once(setup):  # noqa: F811
    bot, _, runner, store = setup()
    w = bot.profile.workspace
    skill(w, "gmail", "one")
    for text in ("a", "b"):
        asyncio.run(bot.handle_message(msg(text)))
    assert all("From the bridge" not in c["prompt"] for c in runner.calls)
    skill(w, "gmail", "two")
    skill(w, "phone", "x")
    for text in ("/compact", "c", "d"):
        asyncio.run(bot.handle_message(msg(text)))
    command, third, fourth = (c["prompt"] for c in runner.calls[2:])
    assert "From the bridge" not in command  # (its arguments)
    assert "changed: gmail; new: phone" in third and "From the bridge" not in fourth
    assert "From the bridge" not in runner.calls[3]["tag"][4] and "read the skill" in runner.calls[3]["append_system_prompt"]


def test_an_older_conversation_is_told_once_and_a_failed_turn_again(setup):  # noqa: F811
    bot, _, runner, store = setup()
    skill(bot.profile.workspace, "gmail", "one")
    asyncio.run(bot.handle_message(msg("a")))
    store._db.execute("UPDATE conversations SET skills=NULL")
    runner.ok = False
    asyncio.run(bot.handle_message(msg("b")))
    runner.ok = True
    for text in "cd":
        asyncio.run(bot.handle_message(msg(text)))
    assert ["may have changed" in c["prompt"] for c in runner.calls] == [False, True, True, False]
    asyncio.run(bot.handle_message(msg("/reset")))
    skill(bot.profile.workspace, "gmail", "two")
    asyncio.run(bot.handle_message(msg("e")))
    assert "From the bridge" not in runner.calls[-1]["prompt"]


def test_note():
    assert abilities.note({"a": "1"}, {"a": "1"}) == "" and abilities.note(None, {}) == ""
    assert "removed: b" in abilities.note({"a": "1", "b": "2"}, {"a": "1"})
