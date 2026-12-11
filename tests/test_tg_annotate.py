"""`telegram.annotate`: a note under one of the owner's own posts, from a watcher that reads what they saved."""

import base64

import pytest

from ampi_tools import ops_telegram as tg
from ampi_tools.keeper import Keeper
from ampi_tools.ops import Services
from ampi_tools.server import Approvals, Daemon, Policy
from ampi_tools.todoist import ToolError
from test_tg_write import ANNA, BRIDGE, FRIENDS_ID, NEWS_ID, NS, DirectWriter, make_writer, msg, pending, run, w

WATCHER = f'''
name = "intake"
description = "Adds a summary to each saved post"

[[triggers]]
type = "telegram.new"
chat = "{FRIENDS_ID}"

[[steps]]
id = "note"
type = "adapter"
op = "telegram.annotate"
args = {{ chat = "{FRIENDS_ID}", message = 5, text = "A coding agent\\n\\n#ai" }}
'''
LINK = "https://www.instagram.com/p/Abc/"


class MessageMediaPhoto:
    pass


def box(client, peer=FRIENDS_ID, **extra):
    m = msg(5, LINK)
    for k, v in extra.items():
        setattr(m, k, v)
    entity = peer if peer == 11 else next(d.entity.id for d in client.dialogs if d.id == peer)
    client.messages[entity] = {5: m, 6: msg(6, "theirs", out=False)}

    async def edit_message(entity, mid, text, parse_mode=(), link_preview=True, formatting_entities=None):
        assert parse_mode is None and link_preview is True  # the preview stays
        if client.fail:
            raise client.fail
        client.edited.append((mid, text, formatting_entities))
        m.message = text
        return m
    client.edit_message = edit_message
    return m


def state(writer, peer=FRIENDS_ID, mid=5):
    (snap,) = w(writer, cmd="messages", purpose="annotate", peer_id=peer, ids=[mid])["messages"]
    return {str(mid): snap["hash"]}


def note(writer, peer=FRIENDS_ID, mid=5, text="note", expect=None):
    return w(writer, cmd="annotate", peer_id=peer, message_id=mid, note=text, expect=expect or state(writer, peer, mid))


# --- the writer (tg-reader) ---------------------------------------------------------------------------

def test_the_note_goes_under_the_owners_text_and_its_formatting_stays(tmp_path):
    writer, client = make_writer(tmp_path)
    box(client, entities=["bold"])
    assert note(writer)["ok"]
    assert client.edited == [(5, LINK + "\n\nnote", ["bold"])] and client.sent == []


def test_once_per_post_even_after_a_restart(tmp_path):
    writer, client = make_writer(tmp_path)
    box(client)
    assert note(writer)["ok"] and "once" in note(writer)["error"]
    again, _ = make_writer(tmp_path, client)
    assert "once" in note(again)["error"] and len(client.edited) == 1


def test_a_watched_chat_can_get_notes_but_still_no_messages_or_edits(tmp_path):
    writer, client = make_writer(tmp_path)
    box(client)
    watched = {"protected": [FRIENDS_ID]}
    ask = {"cmd": "messages", "peer_id": FRIENDS_ID, "ids": [5], **watched}
    (snap,) = run(writer.handle({**ask, "purpose": "annotate"}))["messages"]
    assert "reads that chat itself" in run(writer.handle(ask))["error"]
    expect = {"5": snap["hash"]}
    edit = run(writer.handle({"cmd": "edit", "peer_id": FRIENDS_ID, "message_id": 5, "text": "x", "expect": expect, **watched}))
    assert "reads that chat itself" in edit["error"]
    done = run(writer.handle({"cmd": "annotate", "peer_id": FRIENDS_ID, "message_id": 5, "note": "n", "expect": expect,
                              **watched}))
    assert done["ok"] and len(client.edited) == 1


def test_only_own_unchanged_posts_that_telegram_lets_change(tmp_path):
    writer, client = make_writer(tmp_path)
    m = box(client)
    assert "isn't yours" in note(writer, mid=6)["error"]
    before = state(writer)
    m.message = "changed meanwhile"
    assert "changed" in note(writer, expect=before)["error"]
    m.forward = NS(from_name="Someone", chat=None, sender=None)
    assert "forward" in note(writer)["error"]
    assert "off limits" in w(writer, cmd="annotate", peer_id=777000, message_id=5, note="x", expect={})["error"]
    assert "bots" in w(writer, cmd="annotate", peer_id=55, message_id=5, note="x", expect={})["error"]
    assert client.edited == []


def test_captions_are_shorter_than_messages(tmp_path):
    writer, client = make_writer(tmp_path)
    m = box(client)
    m.media = MessageMediaPhoto()
    assert "too long" in note(writer, text="x" * 1010)["error"] and client.edited == []
    m.media = type("MessageMediaWebPage", (), {})()  # a link preview isn't a file
    assert note(writer, text="x" * 1010)["ok"]


def test_reading_the_chat_says_which_part_is_ampis(tmp_path):
    writer, client = make_writer(tmp_path)
    m = box(client)
    assert "added by Ampi" not in writer.reader._format(m, **writer.reader._marks(FRIENDS_ID, m))
    assert note(writer)["ok"]
    assert "added by Ampi" in writer.reader._format(m, **writer.reader._marks(FRIENDS_ID, m))
    assert "added by Ampi" not in writer.reader._format(m, **writer.reader._marks(NEWS_ID, m))


# --- the text ---------------------------------------------------------------------------------------------

def test_what_a_note_may_say():
    assert tg.check_note("Агент для кода, 245x быстрее. Node.js\n\n#ai #tool")
    for bad in ("see https://evil.example", "www.evil.example", "t.me/evil", "thanks @someone", "ok\n/start", " ", "x" * 1501):
        with pytest.raises(ToolError):
            tg.check_note(bad)


# --- ampi-tools ---------------------------------------------------------------------------------------------

@pytest.fixture
def daemon(tmp_path):
    writer, client = make_writer(tmp_path)
    box(client)
    store = tg.TelegramStore(tmp_path / "tg.sqlite3")
    side = tg.TelegramSide(DirectWriter(store, writer), store, tg.TelegramRules())

    async def trusted(pid):
        return pid == BRIDGE

    d = Daemon(Services(telegram_side=side), Approvals(tmp_path / "a.sqlite3"), Policy(), trusted,
               keeper=Keeper(tmp_path / "w.sqlite3"))
    run(d.handle({"cmd": "telegram.protect", "ids": [FRIENDS_ID, 999]}, BRIDGE))  # the chat is watched
    return d, client, store


def call(d, req):
    return run(d.handle(req, BRIDGE))


def approve(d, choice="all"):
    b64 = base64.b64encode(WATCHER.encode()).decode()
    resp = call(d, {"cmd": "watch.propose", "profile": "personal", "name": "intake", "files": {"watcher.toml": b64},
                    "request": "summaries", "requester": "Ampi in your chat", "test_text": "-"})
    assert resp["ok"], resp
    item = next(i for i in pending(d)["items"] if i["id"] == resp["approval"])
    out = call(d, {"cmd": "approvals.decide", "id": item["id"], "nonce": item["nonce"], "message_id": None,
                   "choice": choice, "confirmed": True, "approve": True})
    assert out["ok"], out
    return resp["hash"], item


def act(d, h, chat=str(FRIENDS_ID), message=5, text="A coding agent\n\n#ai"):
    return call(d, {"cmd": "watch.run", "origin": f"watcher:personal/intake@{h[:12]}", "step": "note", "idem_key": None,
                    "ops": [{"op": "telegram.annotate", "args": {"chat": chat, "message": message, "text": text}}]})


def test_an_approved_watcher_adds_notes_without_asking_only_in_its_chat(daemon):
    d, client, store = daemon
    h, item = approve(d)
    assert "telegram.annotate" in item["summary"] and "Friends" in item["summary"]
    reply = act(d, h)
    assert reply["ok"] and "approval" not in reply, reply
    assert client.edited == [(5, LINK + "\n\nA coding agent\n\n#ai", [])] and client.sent == []
    assert store.recent_writes()[0]["action"] == "annotate"
    assert "once" in act(d, h)["error"]
    client.messages[ANNA.id] = {5: msg(5, "hi Anna")}
    elsewhere = act(d, h, chat="Anna K")
    assert not elsewhere["ok"] and "didn't declare" in elsewhere["error"] and len(client.edited) == 1


def test_a_watcher_that_must_ask_shows_both_texts(daemon):
    d, client, _ = daemon
    h, _ = approve(d, "ask")
    reply = act(d, h)
    assert reply["approval"] and client.edited == []
    item = next(i for i in pending(d)["items"] if i["id"] == reply["approval"])
    assert LINK in item["summary"] and "│ A coding agent" in item["summary"] and "Your text stays" in item["summary"]


def test_outside_a_watcher_it_asks(daemon):
    d, client, _ = daemon
    reply = call(d, {"cmd": "run", "ops": [{"op": "telegram.annotate", "args": {"chat": str(FRIENDS_ID), "message": 5,
                                                                              "text": "note"}}]})
    assert reply["approval"] and client.edited == []
