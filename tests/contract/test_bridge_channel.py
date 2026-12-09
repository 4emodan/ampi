"""Bridge contract, group C of docs/rust/stage2-bridge.md section 19.8 (S16, the channel layer): what the bridge makes of an
incoming Telegram update, before any claude run. Written against the Python bridge first; the Rust bridge must pass them
unchanged.

    the dashboard-key scrub      a message update never carries a dashboard key to claude, the replies or the chat logs;
                                 a callback's message is not scrubbed (and is re-sent in the edit)
    edit_date                    a press on an edited `ap:` or `pm:` message is refused
    albums and forwards          what /protect lets through together with a tag; withheld and shown forwards
    mention offsets              UTF-16 offsets after astral characters; text_mention
    presses without `message`    each handler's refusal

The oracle for the pure parts (which handler, which key, which note) is tests/vectors/decode_*.json; these tests show the same
behaviour through the real process.
"""

from __future__ import annotations

import re
import time

import pytest
from contract.bridge_util import (OWNER, STRANGER, TOKEN, make_config, owner_says, session_of, sends, start_bridge, tap,
                                  wait_answer, wait_claude, wait_sends, workspace)
from contract.test_bridge_approvals import Pending, approval_item, request_messages as approval_messages
from contract.test_bridge_permissions import ask_script, buttons_of, request_messages as permission_messages, setup as perm_setup, tap_accepted

BOT_ID = int(TOKEN.split(":")[0])
USERNAME = "fake_bot"  # (what the fake's getMe says)
KEY = "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789_-abcde"  # 43 characters of [A-Za-z0-9_-]
MASK = "k=" + "x" * 43
assert len(KEY) == 43
DATE = 1700000000

WITHHELD = ("[A message of Ampi's own chat was forwarded here. It may carry Instagram/Threads text, so it isn't shown outside "
            "social mode.]")


def u16(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2


def mention(text: str, needle: str = f"@{USERNAME}", **extra) -> dict:
    """An entity over `needle` with Telegram's UTF-16 offset and length."""
    i = text.index(needle)
    return {"type": "mention", "offset": u16(text[:i]), "length": u16(needle), **extra}


def user_origin(uid: int = 55, first: str = "Anna", last: str | None = "Virtanen", username: str | None = "anna_v",
                date: int = DATE - 3600) -> dict:
    u = {"id": uid, "is_bot": uid == BOT_ID, "first_name": first}
    if last:
        u["last_name"] = last
    if username:
        u["username"] = username
    return {"type": "user", "sender_user": u, "date": date}


def quoted(text: str | None = None, sender: int = 5, mid: int = 900, **extra) -> dict:
    r = {"message_id": mid, "date": DATE - 60, "chat": {"id": OWNER, "type": "private"},
         "from": {"id": sender, "is_bot": sender == BOT_ID, "first_name": "Someone"}}
    if text is not None:
        r["text"] = text
    r.update(extra)
    return r


def prompt_of(run: dict) -> str:
    return run["prompt"]


def say_and_run(bridge, ct, tg, n: int, text: str | None, **extra) -> tuple[int, dict]:
    """The owner writes; waits for the nth claude run; returns (message id, that run)."""
    mid = owner_says(tg, text, **extra)
    wait_sends(bridge, tg, n)
    return mid, wait_claude(ct, bridge, n)[n - 1]


def logged_text(ct) -> str:
    """Every chat log (and anything else of Markdown) the bridge wrote into the workspace."""
    root = workspace(ct)
    return "\n".join(p.read_text("utf-8") for p in sorted(root.rglob("*.md"))) if root.exists() else ""


# --- the dashboard-key scrub ----------------------------------------------------------------------------------------------

LINK = f"https://ampi.example/ampi/login?k={KEY}"
FRAG = f"https://ampi.example/ampi/#k={KEY}"
AMP = f"https://ampi.example/x?a=1&k={KEY}&b=2"


def test_a_dashboard_key_in_a_message_never_reaches_claude_the_replies_or_the_logs(ct, tg, targets):
    """bot.py:337-338: json.dumps of a message update, DASH_KEY replaced by `k=` and 43 x (the same length), in the text, a
    link entity, the quoted message, a forward's origin and a caption alike, whatever the form (?k=, #k=, &k=)."""
    tg.add_file("pic1", "photos/pic1.jpg", b"jpg")
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg))
    text = f"is this link safe? {LINK} and {FRAG}"
    hidden = {"type": "text_link", "offset": 0, "length": 2, "url": AMP}
    mid, run = say_and_run(bridge, ct, tg, 1, text, entities=[hidden], reply_to_message=quoted(f"your link: {FRAG}"))
    body = prompt_of(run)
    assert KEY not in body
    assert f"is this link safe? https://ampi.example/ampi/login?{MASK} and https://ampi.example/ampi/#{MASK}" in body
    assert f"[Replying to: your link: https://ampi.example/ampi/#{MASK}]" in body
    assert f"- https://ampi.example/x?a=1&{MASK}&b=2" in body  # (the hidden link of the entity)

    mid2, run2 = say_and_run(bridge, ct, tg, 2, None, photo=[{"file_id": "pic1", "file_unique_id": "up1", "width": 1, "height": 1}],
                             caption=f"screenshot {LINK}")
    assert KEY not in prompt_of(run2) and f"screenshot https://ampi.example/ampi/login?{MASK}" in prompt_of(run2)

    mid3, run3 = say_and_run(bridge, ct, tg, 3, "from my friend", forward_origin={
        "type": "hidden_user", "sender_user_name": f"x&k={KEY}", "date": DATE})
    assert KEY not in prompt_of(run3) and f"[Forwarded from x&{MASK}, originally posted" in prompt_of(run3)

    assert not any(KEY in c.params.get("text", "") for c in tg.calls("sendMessage", TOKEN))  # (the replies echo the prompts)
    assert KEY not in logged_text(ct) and MASK in logged_text(ct)  # (what later runs can read)


def test_a_key_of_another_length_is_not_a_dashboard_key(ct, tg, targets):
    """The pattern is exactly 43 characters after [#?&]k=: a longer run keeps its tail, a shorter one and other prefixes stay."""
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg))
    cases = [(f"?k={KEY}Z", f"?{MASK}Z"), (f"?k={KEY[:42]}", f"?k={KEY[:42]}"), (f"k={KEY}", f"k={KEY}"), (f"?K={KEY}", f"?K={KEY}"),
             (f"%3Fk={KEY}", f"%3Fk={KEY}"), (f"?k={KEY}é\U0001F600", f"?{MASK}é\U0001F600")]
    for n, (sent, expected) in enumerate(cases, 1):
        mid, run = say_and_run(bridge, ct, tg, n, "x " + sent)
        assert prompt_of(run) == f"[message {mid}]\nx {expected}", sent


def test_scrubbed_entities_keep_their_places(ct, tg, targets):
    """The scrub keeps lengths, so a mention after the key (and after astral characters) still counts in a protected chat."""
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg))
    owner_says(tg, "/protect")
    wait_sends(bridge, tg, 1)
    text = f"\U0001F600 {LINK} @{USERNAME} read it"
    mid = owner_says(tg, text, entities=[mention(text)])
    (run,) = wait_claude(ct, bridge)
    assert prompt_of(run) == f"[message {mid}]\n\U0001F600 https://ampi.example/ampi/login?{MASK} @{USERNAME} read it"


def test_quirk_a_callbacks_message_is_not_scrubbed_and_is_sent_back_in_the_edit(ct, tg, tools_sock, targets):
    """Only message updates are scrubbed (bot.py:337). A press carries the text of the bot's own message; the relay edits that
    message with the outcome after it, so a dashboard key in it goes back out unchanged, and into the Approvals chat log."""
    Pending(tools_sock, approval_item())
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg, approvals=True))
    shown = bridge.wait_for(lambda: approval_messages(tg), 10, "the approval request")[0]
    mid = shown.result["message_id"]
    original = f"{shown.params['text']}\n\nsign in at {LINK}"
    wait_answer(bridge, tg, tap(tg, mid, "ap:7:n0nce7a1:y", text=original))
    edit = tg.wait_call("editMessageText", TOKEN)
    assert edit.params["text"] == f"{original}\n\n✅ Done (request #7)\nMail sent."
    assert KEY in edit.params["text"]
    assert KEY in logged_text(ct)


# --- edit_date: a tampered request is not answered -------------------------------------------------------------------------

def test_an_approval_press_on_an_edited_message_is_refused(ct, tg, tools_sock, targets):
    queue = Pending(tools_sock, approval_item())
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg, approvals=True))
    shown = bridge.wait_for(lambda: approval_messages(tg), 10, "the approval request")[0]
    mid, text = shown.result["message_id"], shown.params["text"]
    answer = wait_answer(bridge, tg, tap(tg, mid, "ap:7:n0nce7a1:y", text=text, edit_date=DATE))
    assert answer.params["text"] == "This message was changed; ignored."
    assert tools_sock.seen("approvals.decide") == [] and queue.decisions == []
    assert not tg.calls("editMessageText", TOKEN)
    # (the same request is still open: an unedited press decides it)
    assert wait_answer(bridge, tg, tap(tg, mid, "ap:7:n0nce7a1:y", text=text)).params["text"] == "Working on it…"
    tools_sock.wait_request("approvals.decide")
    assert [d["id"] for d in queue.decisions] == [7]


def test_an_edit_date_of_zero_is_not_an_edit(ct, tg, tools_sock, targets):
    """`message.get("edit_date")` is a truth test: 0 counts as never edited."""
    queue = Pending(tools_sock, approval_item())
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg, approvals=True))
    shown = bridge.wait_for(lambda: approval_messages(tg), 10, "the approval request")[0]
    wait_answer(bridge, tg, tap(tg, shown.result["message_id"], "ap:7:n0nce7a1:n", text=shown.params["text"], edit_date=0))
    tools_sock.wait_request("approvals.decide")
    assert [d["approve"] for d in queue.decisions] == [False]


def test_a_permission_press_on_an_edited_message_is_closed_and_the_request_stays_open(ct, tg, targets):
    bridge = perm_setup(ct, tg, targets, ask_script())
    owner_says(tg, "run something")
    shown = bridge.wait_for(lambda: permission_messages(tg), 10, "the permission request")[0]
    approve = buttons_of(shown)[0]["callback_data"]
    mid, text = shown.result["message_id"], shown.params["text"]
    answer = wait_answer(bridge, tg, tap(tg, mid, approve, text=text, edit_date=DATE))
    assert answer.params["text"] == "This request is closed."  # (pm: says so, ap: says "changed"; both ignore the press)
    assert ct.claude_calls() == []  # (the run still waits for the owner)
    assert not tg.calls("editMessageText", TOKEN)
    assert tap_accepted(bridge, tg, mid, approve, text).params["text"] == "Allowed"
    (run,) = wait_claude(ct, bridge)
    assert run["script"][0]["reply"] == {"allow": True}


# --- presses without `message` ------------------------------------------------------------------------------------------------

def test_an_approval_press_without_a_message_is_not_an_approval_message(ct, tg, tools_sock, targets):
    queue = Pending(tools_sock, approval_item())
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg, approvals=True))
    shown = bridge.wait_for(lambda: approval_messages(tg), 10, "the approval request")[0]
    answer = wait_answer(bridge, tg, tap(tg, shown.result["message_id"], "ap:7:n0nce7a1:y", with_message=False))
    assert answer.params["text"] == "Not an approval message."
    assert tools_sock.seen("approvals.decide") == [] and queue.decisions == []
    # a stranger's press without a message is dropped without a word, the owner's other families see it too
    assert "text" not in wait_answer(bridge, tg, tap(tg, 1, "ap:7:n0nce7a1:y", user=STRANGER, with_message=False)).params


def test_a_permission_press_without_a_message_changes_nothing(ct, tg, targets):
    bridge = perm_setup(ct, tg, targets, ask_script())
    owner_says(tg, "run something")
    shown = bridge.wait_for(lambda: permission_messages(tg), 10, "the permission request")[0]
    approve = buttons_of(shown)[0]["callback_data"]
    answer = wait_answer(bridge, tg, tap(tg, shown.result["message_id"], approve, with_message=False))
    assert "text" not in answer.params  # (the spinner stops, nothing is said)
    assert ct.claude_calls() == [] and not tg.calls("editMessageText", TOKEN)
    assert tap_accepted(bridge, tg, shown.result["message_id"], approve, shown.params["text"]).params["text"] == "Allowed"


@pytest.mark.parametrize("data", ["wt:abc123", "pi:abc123", "zz:whatever", ""])
def test_a_press_without_a_message_on_the_other_families_only_stops_the_spinner(ct, tg, tools_sock, targets, data):
    """/watcher buttons (wt:), /info buttons (pi:), data nobody owns, no data: answered without text, nothing else."""
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg, approvals=True))
    before = len(tg.calls(token=TOKEN))
    answer = wait_answer(bridge, tg, tap(tg, 1, data, with_message=False))
    assert "text" not in answer.params
    assert [c.method for c in tg.calls(token=TOKEN)[before:] if c.method not in ("getUpdates", "sendChatAction")] == ["answerCallbackQuery"]
    assert not tools_sock.seen("approvals.decide") and not tools_sock.seen("info.revoke_grant")


# --- mention offsets (UTF-16) --------------------------------------------------------------------------------------------------

ASTRAL = "\U0001F600\U0001F600"
HEY = f"{ASTRAL} hey @{USERNAME} look"


@pytest.mark.parametrize("label, text, entities, tagged", [
    ("after two astral characters", HEY, [mention(HEY)], True),
    ("at the start", f"@{USERNAME} hi", [mention(f"@{USERNAME} hi")], True),
    ("upper case", "x @FAKE_BOT hi", [mention("x @FAKE_BOT hi", "@FAKE_BOT")], True),
    ("a code-point offset is wrong after astral characters", HEY, [{"type": "mention", "offset": 8, "length": 9}], False),
    ("an offset that splits an astral character", f"{ASTRAL}@{USERNAME}", [{"type": "mention", "offset": 1, "length": 9}], False),
    ("a longer name", f"@{USERNAME}_2 hi", [mention(f"@{USERNAME}_2 hi", f"@{USERNAME}_2")], False),
    ("no entity at all", HEY, [], False),
    ("an entity of another type over the name", HEY, [{**mention(HEY), "type": "bold"}], False),
    ("a text_mention of this bot", f"{ASTRAL} you there", [{"type": "text_mention", "offset": 5, "length": 3, "user": {"id": BOT_ID}}], True),
    ("a text_mention of someone else", f"{ASTRAL} you there", [{"type": "text_mention", "offset": 5, "length": 3, "user": {"id": 5}}], False),
    ("a mention with no offset reads the start of the text", f"@{USERNAME} x", [{"type": "mention", "length": 9}], True),
])
def test_what_counts_as_a_tag_in_a_protected_chat(ct, tg, targets, label, text, entities, tagged):
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg))
    owner_says(tg, "/protect")
    wait_sends(bridge, tg, 1)
    mid = owner_says(tg, text, entities=entities)
    sentinel = f"sentinel @{USERNAME}"
    sid = owner_says(tg, sentinel, entities=[mention(sentinel)])
    (run,) = wait_claude(ct, bridge)  # (one batch: both, or only the sentinel)
    if tagged:
        assert f"[message {mid}]\n" in prompt_of(run) and f"[message {sid}]\n{sentinel}" in prompt_of(run)
        assert prompt_of(run).startswith("--- Item 1 of 2 ---\n")
    else:
        assert prompt_of(run) == f"[message {sid}]\n{sentinel}", "the untagged message was answered"


def test_a_mention_in_a_caption_with_astral_characters_tags_the_bot(ct, tg, targets):
    tg.add_file("c1", "photos/c1.jpg", b"jpg")
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg))
    owner_says(tg, "/protect")
    wait_sends(bridge, tg, 1)
    caption = f"\U0001F4F7\U0001F4F7 @{USERNAME} read this"
    mid = owner_says(tg, None, photo=[{"file_id": "c1", "file_unique_id": "uc1", "width": 1, "height": 1}], caption=caption,
                     caption_entities=[mention(caption)])
    (run,) = wait_claude(ct, bridge)
    assert prompt_of(run).startswith(f"[message {mid}]\n{caption}\n\n[Attachments saved in your working directory:]\n- inbox/")


def test_replies_tag_the_bot_except_to_a_topic_root(ct, tg, targets):
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg))
    owner_says(tg, "/protect chat")
    wait_sends(bridge, tg, 1)
    # not tags: a reply to someone else, to a topic's first message, to the root id of the topic
    owner_says(tg, "to someone", reply_to_message=quoted("hi", sender=5))
    owner_says(tg, "to the root", thread=77, reply_to_message=quoted(None, sender=BOT_ID, mid=900, forum_topic_created={"name": "T"}))
    owner_says(tg, "to the root id", thread=77, reply_to_message=quoted("root", sender=BOT_ID, mid=77))
    mid = owner_says(tg, "to the bot", thread=77, reply_to_message=quoted("an answer of mine", sender=BOT_ID, mid=78))
    runs = wait_claude(ct, bridge)
    assert [prompt_of(r) for r in runs] == [f"[message {mid}]\n[Replying to: an answer of mine]\n\nto the bot"]


# --- albums and what comes with a tag ----------------------------------------------------------------------------------------

def photo(fid: str) -> list[dict]:
    return [{"file_id": fid, "file_unique_id": "u" + fid, "width": 9, "height": 9, "file_size": 3}]


def test_in_a_protected_chat_a_tag_brings_its_album_and_the_forwards_that_came_with_it(ct, tg, targets):
    for fid in ("a1", "a2", "b1", "b2"):
        tg.add_file(fid, f"photos/{fid}.jpg", fid.encode())
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg))
    owner_says(tg, "/protect")
    wait_sends(bridge, tg, 1)
    caption = f"\U0001F600 @{USERNAME} what are these?"
    ids = [
        owner_says(tg, None, photo=photo("a1"), caption=caption, caption_entities=[mention(caption)], media_group_id="album-a"),
        owner_says(tg, None, photo=photo("a2"), media_group_id="album-a"),   # the rest of the tagged album: comes along
        owner_says(tg, None, photo=photo("b1"), media_group_id="album-b"),   # another album, untagged: stays out
        owner_says(tg, "unrelated words"),                                     # the owner's other words: not even queued
        owner_says(tg, "a post", forward_origin=user_origin()),               # forwarded together with the tag: comes along
        owner_says(tg, None, photo=photo("b2"), media_group_id="album-b"),
    ]
    (run,) = wait_claude(ct, bridge, timeout=20)  # (after the 3 s the batch waits for)
    p = prompt_of(run)
    items = re.split(r"\n\n--- Item \d of 3 ---\n", re.sub(r"^--- Item 1 of 3 ---\n", "", p))
    assert p.startswith("--- Item 1 of 3 ---\n") and len(items) == 3, p
    assert items[0].startswith(f"[message {ids[0]}]\n{caption}\n\n[Attachments saved in your working directory:]\n- inbox/")
    assert items[1].startswith(f"[message {ids[1]}]\n[Attachments saved in your working directory:]\n- inbox/")
    assert items[2].startswith(f"[message {ids[4]}]\n[Forwarded from Anna Virtanen (@anna_v), originally posted 2023-11-14 21:13 UTC]"
                               "\n\na post")
    assert run["origin"] == "forwarded:private"  # (a forward is in the batch)
    assert sorted(c.params["file_id"] for c in tg.calls("getFile", TOKEN)) == ["a1", "a2"]  # nothing else was opened
    assert len(list((workspace(ct) / "inbox").rglob("*.jpg"))) == 2
    wait_sends(bridge, tg, 2)
    assert len(ct.claude_calls()) == 1 and len(sends(tg)) == 2


def test_in_a_protected_chat_an_album_nobody_tagged_is_left_alone(ct, tg, targets):
    tg.add_file("x1", "photos/x1.jpg", b"x")
    tg.add_file("x2", "photos/x2.jpg", b"x")
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg))
    owner_says(tg, "/protect")
    wait_sends(bridge, tg, 1)
    owner_says(tg, None, photo=photo("x1"), media_group_id="album-x")
    owner_says(tg, None, photo=photo("x2"), media_group_id="album-x")
    time.sleep(4)  # (a negative check: the batch is flushed after 3 s, and nothing is for Ampi in it)
    assert ct.claude_calls() == [] and not tg.calls("getFile", TOKEN) and len(sends(tg)) == 1
    sentinel = f"tag @{USERNAME}"
    mid = owner_says(tg, sentinel, entities=[mention(sentinel)])
    (run,) = wait_claude(ct, bridge, timeout=20)
    assert prompt_of(run) == f"[message {mid}]\n{sentinel}"  # (the old album is gone, not revived by a later tag)
    assert not tg.calls("getFile", TOKEN)


def test_quirk_the_parts_of_an_album_in_an_ordinary_chat_are_separate_runs(ct, tg, targets):
    """Outside /protect and groups there is no batching: each part of a media group is its own message and its own run, in the
    order they arrived (bot.py:398-402; media_group_id is only read by _for_ampi)."""
    for fid in ("p1", "p2", "p3"):
        tg.add_file(fid, f"photos/{fid}.jpg", fid.encode())
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg))
    ids = [owner_says(tg, None, photo=photo(f"p{i}"), media_group_id="album-1", **({"caption": "part 1"} if i == 1 else {}))
           for i in (1, 2, 3)]
    runs = wait_claude(ct, bridge, 3)
    assert [prompt_of(r).split("\n")[0] for r in runs] == [f"[message {i}]" for i in ids]
    wait_sends(bridge, tg, 3)


# --- forwards --------------------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("label, origin", [
    ("the assistant's own bot", user_origin(uid=BOT_ID, first="Fake", last=None, username=USERNAME)),
    ("an origin of a type nobody knows", {"type": "from_the_future", "date": DATE}),
    ("an empty origin", {}),
    ("a null origin", None),
])
def test_forwards_that_may_be_the_assistants_own_social_text_are_withheld(ct, tg, targets, label, origin):
    """_withheld_forward: the bot's own forwards and every origin the bridge cannot classify (an empty or null `forward_origin`
    is still *a* forward: `"forward_origin" in msg`). The run is an outside-content run all the same."""
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg))
    mid, run = say_and_run(bridge, ct, tg, 1, "some words of the post", forward_origin=origin)
    assert prompt_of(run) == f"[message {mid}]\n{WITHHELD}"
    assert run["origin"] == "forwarded:private"


@pytest.mark.parametrize("label, origin, note", [
    ("a user", user_origin(), "[Forwarded from Anna Virtanen (@anna_v), originally posted 2023-11-14 21:13 UTC]"),
    ("a user with only a username", user_origin(first="", last=None), "[Forwarded from a user (@anna_v), originally posted 2023-11-14 21:13 UTC]"),
    ("a hidden user", {"type": "hidden_user", "sender_user_name": "Someone Hidden", "date": DATE},
     "[Forwarded from Someone Hidden, originally posted 2023-11-14 22:13 UTC]"),
    ("a hidden user without a name", {"type": "hidden_user", "date": DATE}, "[Forwarded from a user, originally posted 2023-11-14 22:13 UTC]"),
    ("a public channel (with a link)", {"type": "channel", "chat": {"id": -1002, "title": "News", "username": "newsroom"},
                                        "message_id": 77, "date": DATE},
     "[Forwarded from News (@newsroom), originally posted 2023-11-14 22:13 UTC, https://t.me/newsroom/77]"),
    ("a private channel (no link)", {"type": "channel", "chat": {"id": -1003, "title": "Secret"}, "message_id": 5, "date": DATE},
     "[Forwarded from Secret, originally posted 2023-11-14 22:13 UTC]"),
    ("a chat", {"type": "chat", "sender_chat": {"id": -1004, "title": "Club", "username": "club"}, "message_id": 9, "date": DATE},
     "[Forwarded from Club (@club), originally posted 2023-11-14 22:13 UTC, https://t.me/club/9]"),
    ("no date", {"type": "hidden_user", "sender_user_name": "Anon"}, "[Forwarded from Anon]"),
])
def test_forwards_from_others_are_shown_with_a_note(ct, tg, targets, label, origin, note):
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg))
    mid, run = say_and_run(bridge, ct, tg, 1, "look at this", forward_origin=origin)
    assert prompt_of(run) == f"[message {mid}]\n{note}\n\nlook at this"
    assert run["origin"] == "forwarded:private"


def test_a_forward_with_nothing_readable_is_not_run(ct, tg, targets):
    """A forwarded sticker has no words and no file: its prompt is empty, so nothing is run and nothing is answered."""
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg))
    owner_says(tg, None, forward_origin=user_origin(), sticker={"file_id": "s", "file_unique_id": "us", "emoji": "x", "width": 1, "height": 1})
    mid, run = say_and_run(bridge, ct, tg, 1, "next one")
    assert prompt_of(run) == f"[message {mid}]\nnext one" and len(ct.claude_calls()) == 1


def test_replies_are_quoted_cut_and_the_assistants_forwards_are_hidden(ct, tg, targets):
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg))
    mid, run = say_and_run(bridge, ct, tg, 1, "yes", reply_to_message=quoted("  " + "w" * 1500 + "  "))
    assert prompt_of(run) == f"[message {mid}]\n[Replying to: {'w' * 1000}]\n\nyes"
    mid, run = say_and_run(bridge, ct, tg, 2, "and this?", reply_to_message=quoted("their words", forward_origin=user_origin()))
    assert prompt_of(run) == f"[message {mid}]\n[Replying to: their words]\n\nand this?"
    assert run["origin"] == "forwarded:private"  # (an answer to a forward is outside content too)
    mid, run = say_and_run(bridge, ct, tg, 3, "and this one?", reply_to_message=quoted(
        "secret", forward_origin=user_origin(uid=BOT_ID, first="Fake", last=None, username=USERNAME)))
    assert prompt_of(run) == (f"[message {mid}]\n[Replying to a message with Instagram/Threads content; its text isn't shown here]"
                              "\n\nand this one?")
    mid, run = say_and_run(bridge, ct, tg, 4, "in a topic", thread=7, reply_to_message=quoted(
        None, forum_topic_created={"name": "T"}, caption="not quoted"))
    assert prompt_of(run) == f"[message {mid}]\nin a topic"


# --- what the message turns into: conversation, files, location, contact ---------------------------------------------------------

def test_a_thread_id_without_is_topic_message_is_the_main_conversation(ct, tg, targets):
    """bot.py:377: the conversation's topic is message_thread_id only when is_topic_message; replies in a group-like thread
    carry the id without it. The reply goes to the main chat, in the main session."""
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg))
    owner_says(tg, "first")
    wait_sends(bridge, tg, 1)
    tg.push_private(TOKEN, OWNER, "in a reply thread", message_thread_id=7)
    wait_sends(bridge, tg, 2)
    a, b = (session_of(r["args"]) for r in wait_claude(ct, bridge, 2))
    assert b == ("--resume", a[1])
    assert [r.params.get("message_thread_id") for r in sends(tg)] == [None, None]


def test_a_gif_is_saved_twice_once_as_the_document_and_once_as_the_animation(ct, tg, targets):
    tg.add_file("gif1", "animations/gif1.mp4", b"mp4data")
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg))
    gif = {"file_id": "gif1", "file_unique_id": "ugif", "file_name": "giphy.gif.mp4", "mime_type": "video/mp4", "file_size": 7}
    mid, run = say_and_run(bridge, ct, tg, 1, None, animation={**gif, "duration": 3, "width": 320, "height": 240}, document=gif)
    lines = re.findall(r"^- (inbox/\S+) \((\w+)\)$", prompt_of(run), re.M)
    assert [kind for _, kind in lines] == ["file", "animation"]  # (document first, in Python's field order)
    assert lines[0][0] == lines[1][0] and lines[0][0].endswith("_giphy.gif.mp4")
    assert [c.params["file_id"] for c in tg.calls("getFile", TOKEN)] == ["gif1", "gif1"]
    assert (workspace(ct) / lines[0][0]).read_bytes() == b"mp4data"


@pytest.mark.parametrize("location, line", [
    ({"latitude": 51.5, "longitude": -0.12}, "[Shared location: 51.5, -0.12]"),
    ({"latitude": 1e-7, "longitude": 1.5e20}, "[Shared location: 1e-07, 1.5e+20]"),
    ({"latitude": 10, "longitude": -3}, "[Shared location: 10, -3]"),
    ({"latitude": 10.0, "longitude": 0.1 + 0.2}, "[Shared location: 10.0, 0.30000000000000004]"),
    ({"latitude": None, "longitude": 24.9}, "[Shared location: None, 24.9]"),
])
def test_a_shared_location_is_written_with_pythons_str_of_the_numbers(ct, tg, targets, location, line):
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg))
    mid, run = say_and_run(bridge, ct, tg, 1, None, location=location)
    assert prompt_of(run) == f"[message {mid}]\n{line}"


@pytest.mark.parametrize("contact, line", [
    ({"phone_number": "+358401234567", "first_name": "Anna", "last_name": "Virtanen"}, "[Shared contact: Anna Virtanen, +358401234567]"),
    ({"phone_number": "+1", "first_name": "Anna"}, "[Shared contact: Anna, +1]"),
    ({"phone_number": "+1"}, "[Shared contact: , +1]"),
    ({"first_name": "Anna"}, "[Shared contact: Anna, None]"),
    ({"phone_number": 358401234567, "first_name": "Anna"}, "[Shared contact: Anna, 358401234567]"),
])
def test_a_shared_contact_line(ct, tg, targets, contact, line):
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg))
    mid, run = say_and_run(bridge, ct, tg, 1, None, contact=contact)
    assert prompt_of(run) == f"[message {mid}]\n{line}"


def test_a_file_over_the_download_limit_is_named_but_not_fetched(ct, tg, targets):
    bridge = start_bridge(ct, targets, tg, make_config(ct, tg))
    doc = {"file_id": "big", "file_unique_id": "ubig", "file_name": "big.bin", "file_size": 25_000_000}
    mid, run = say_and_run(bridge, ct, tg, 1, None, document=doc)
    assert prompt_of(run) == (f"[message {mid}]\n[Attachments saved in your working directory:]\n"
                              "- big.bin (file, 25 MB): too large to download through the Bot API")
    assert not tg.calls("getFile", TOKEN)
    mid, run = say_and_run(bridge, ct, tg, 2, None, document={"file_id": "gone", "file_unique_id": "ugone", "file_name": "x.txt"})
    assert prompt_of(run) == f"[message {mid}]\n[Attachments saved in your working directory:]\n- x.txt (file): download failed"
