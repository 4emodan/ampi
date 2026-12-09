"""Stage 2b decode vectors: what the Rust `channel-telegram::decode` and the bot logic must reproduce from `bot.py`.

Docs: docs/rust/stage2-bridge.md section 19.8 ("Decode vectors have no Python oracle today, so one is made").

The oracle is today's code, run on the same Telegram update JSON a Rust decoder will be given:

    decode_route / decode_scrub / decode_command   ProfileBot.handle_message: the two filters' view of a message, the dashboard-key
                                                   scrub, the conversation key, the command split, the group, protected and
                                                   migrate paths. Commands and `_process` are recorded instead of run.
    decode_facts                                   _forward_note, _hidden_links, _from_others, _withheld_forward, _tagged (UTF-16
                                                   mention offsets) and the reply facts the neutral `Quote` carries
    decode_for_ampi                                ProfileBot._for_ampi (what of a batch is for Ampi)
    decode_prompt                                  ProfileBot._build_prompt against a stub api (location and contact lines, quotes,
                                                   withheld forwards, attachment notes)
    decode_attachments                             ProfileBot._save_attachments (the specs, names, sizes, the GIF double file)
    decode_press                                   ProfileBot.handle_callback: which handler a press reaches, a press without `message`
    decode_quiet                                   ProfileBot._already_running and ._typed_on_ampis_phone (the device-quiet predicates)
    decode_safe_name, decode_message_time, decode_join_items

Case format: {"input": ..., "output": ...}. Every runner takes the JSON input of one case. The inputs hold Telegram JSON as a
JSON reader gives it (so Telegram's wire escapes `\\/` and `\\u0026` are already resolved; `decode_scrub` cases also carry a
`wire` text with those escapes). A value that Python crashes on is `{"error": "<exception class>"}` in the place of the value;
a port need not reproduce crashes (the inputs are not shapes Telegram sends) and the Rust test skips them.

The runners build the bot through today's APIs (Profile, Group, Store on an in-memory database, ProfileBot) and replace only
the things that would act on the outside: the Bot API (a recording stub), the `_cmd_*` handlers, `_process`, and the clock.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import tempfile
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

from assistant_bridge import bot as bot_mod
from assistant_bridge import chatlog
from assistant_bridge.config import Group, Profile
from assistant_bridge.store import Store
from assistant_bridge.telegram import TelegramError
from vectorlib import HERE, PYTHON, jsonable

GENERATOR = "tests/vectors/gen_decode.py"
PROFILE = "main"
OWNER = 42
BOT_ID = 777
OTHER_BOT = 888  # another profile's bot (own_bot_ids holds it too)
USERNAME = "test_bot"
GROUP = -100123
DATE = 1_700_000_000  # 2023-11-14 22:13:20 UTC
SOCIAL = "Instagram caption of a post that Ampi read in social mode, long enough to be remembered"  # >= 20 characters
STAMP = "2026-01-02/030405"  # what the attachments' `datetime.now()` is pinned to


# ------------------------------------------------------------------------------------------------------------ plumbing

class Family:
    def __init__(self, name: str, function: str, source: str, inputs: Callable[[], list], run: Callable[[Any], Any],
                 note: str = "", header: dict | None = None):
        self.name, self.function, self.source, self.run, self.note = name, function, source, run, note
        self.header = header or {}
        self._inputs = inputs

    @property
    def inputs(self) -> list:
        return self._inputs()


FAMILIES: list[Family] = []


def family(name: str, function: str, source: str, note: str = "", header: dict | None = None):
    def deco(inputs: Callable[[], list]):
        def reg(run: Callable[[Any], Any]):
            FAMILIES.append(Family(name, function, source, inputs, run, note, header))
            return run
        return reg
    return deco


def compute(run: Callable[[Any], Any], inp: Any) -> dict:
    inp_json = jsonable(inp)
    try:
        out = jsonable(run(copy.deepcopy(inp)))
    except Exception as e:  # noqa: BLE001 - a port must know which inputs crash Python too
        return {"input": inp_json, "error": str(e), "error_type": type(e).__name__}
    return {"input": inp_json, "output": out}


def family_doc(fam: Family) -> dict:
    head: dict[str, Any] = {"python": PYTHON, "generator": GENERATOR, "function": fam.function, "source": fam.source}
    if fam.note:
        head["note"] = fam.note
    head.update(fam.header)
    head["cases"] = [compute(fam.run, inp) for inp in fam.inputs]
    return head


def dumps_family(doc: dict) -> str:
    """One case per line: small diffs, and the file stays much smaller than indent=1."""
    head = {k: v for k, v in doc.items() if k != "cases"}
    lines = [f" {json.dumps(k)}: {json.dumps(v, ensure_ascii=True)}" for k, v in head.items()]
    cases = ",\n".join("  " + json.dumps(c, ensure_ascii=True) for c in doc["cases"])
    return "{\n" + ",\n".join(lines) + ',\n "cases": [\n' + cases + "\n ]\n}\n"


def attempt(fn: Callable[[], Any]) -> Any:
    """The value, or {"error": class name} when today's code crashes on this input."""
    try:
        return fn()
    except Exception as e:  # noqa: BLE001
        return {"error": type(e).__name__}


# ---------------------------------------------------------------------------------------------------- bot construction

def ctx(**over: Any) -> dict:
    """The world a message is decoded in: who the owner is, this bot's identity, the groups, /protect settings, what Ampi
    remembers of its own social-mode texts. Every key is part of the case's input."""
    base: dict[str, Any] = {
        "owner_ids": [OWNER], "bot_id": BOT_ID, "username": USERNAME, "own_bot_ids": [BOT_ID, OTHER_BOT],
        "groups": [{"chat_id": GROUP, "name": "clip", "batch_seconds": 0.0, "fresh_session": False}],
        "settings": {}, "social_texts": [SOCIAL], "social_messages": [[OWNER, 90]], "tg_socket": None,
    }
    base.update(over)
    return base


class StubApi:
    """The Bot API as the bot calls it: records, answers like Telegram's success replies."""

    def __init__(self, c: dict, events: list):
        self.events = events
        self.get_file_fails = set(c.get("get_file_fails", ()))
        self.no_path = set(c.get("no_path", ()))
        self.download_fails = set(c.get("download_fails", ()))
        self.workspace: Path | None = None

    async def get_file(self, file_id):
        self.events.append(["get_file", file_id])
        if file_id in self.get_file_fails:
            raise TelegramError("getFile", "Bad Request: wrong file_id or the file is temporarily unavailable", 400)
        return {} if file_id in self.no_path else {"file_path": f"files/{file_id}"}

    async def download_file(self, file_path, dest):
        rel = Path(dest).relative_to(self.workspace).as_posix() if self.workspace else str(dest)
        self.events.append(["download_file", file_path, rel])
        if file_path.removeprefix("files/") in self.download_fails:
            raise TelegramError("download", "Not Found", 404)

    async def answer_callback_query(self, cq_id, text=None):
        self.events.append(["answer_callback_query", cq_id, text])

    async def send_message(self, chat_id, text, thread_id=None, parse_mode=None):
        self.events.append(["send_message", chat_id, thread_id, text, parse_mode])
        return {}


def make_bot(c: dict, workspace: Path) -> tuple[bot_mod.ProfileBot, list]:
    groups = tuple(Group(g["chat_id"], g["name"], g["batch_seconds"], g["fresh_session"]) for g in c["groups"])
    token = f"{c['bot_id']}:secret" if c["bot_id"] is not None else "secret"
    profile = Profile(name=PROFILE, bot_token_env="T", bot_token=token, owner_ids=frozenset(c["owner_ids"]), workspace=workspace,
                      model=None, allowed_tools=(), extra_args=(), groups=groups)
    events: list = []
    api = StubApi(c, events)
    api.workspace = workspace
    store = Store(":memory:")
    for key, value in c["settings"].items():
        store.set_setting(PROFILE, key, value)
    for text in c["social_texts"]:
        store.add_social_message(0, None, text)
    for chat, mid in c["social_messages"]:
        store.add_social_message(chat, mid)
    bot = bot_mod.ProfileBot(profile, api, store, SimpleNamespace())
    bot.username = c["username"]
    bot.own_bot_ids = set(c["own_bot_ids"])
    bot.tg_socket = c["tg_socket"]
    return bot, events


def in_bot(c: dict, body: Callable[[bot_mod.ProfileBot, list], Any]) -> Any:
    """Runs `body(bot, events)` (a coroutine function) on a fresh bot, with the logging of the code under test silenced."""
    async def go():
        with tempfile.TemporaryDirectory() as tmp:
            bot, events = make_bot(c, Path(tmp))
            try:
                return await body(bot, events)
            finally:
                bot.store.close()

    logging.disable(logging.CRITICAL)
    try:
        return asyncio.run(go())
    finally:
        logging.disable(logging.NOTSET)


class FixedDatetime(datetime):
    @classmethod
    def now(cls, tz=None):  # the stamp of the inbox file names
        return datetime(2026, 1, 2, 3, 4, 5)


class patched:
    """Sets module attributes for the duration of a `with`."""

    def __init__(self, module: Any, **values: Any):
        self.module, self.values, self.old = module, values, {}

    def __enter__(self):
        for k, v in self.values.items():
            self.old[k] = getattr(self.module, k)
            setattr(self.module, k, v)

    def __exit__(self, *exc):
        for k, v in self.old.items():
            setattr(self.module, k, v)


# ----------------------------------------------------------------------------------------------------- message builders

def u16(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2


def ent(text: str, needle: str, kind: str = "mention", **extra: Any) -> dict:
    """An entity over the first occurrence of `needle`, with Telegram's UTF-16 offset and length."""
    i = text.index(needle)
    return {"type": kind, "offset": u16(text[:i]), "length": u16(needle), **extra}


def msg(text: str | None = None, *, user: int | None = OWNER, chat: dict | None = None, thread: int | None = None,
        topic: bool = True, mid: int = 1001, **extra: Any) -> dict:
    """A message of the owner in their private chat (a topic of it with `thread`)."""
    m: dict[str, Any] = {"message_id": mid, "date": DATE,
                         "chat": chat if chat is not None else {"id": OWNER, "type": "private", "first_name": "Owner"}}
    if user is not None:
        m["from"] = {"id": user, "is_bot": False, "first_name": "Owner", "language_code": "en"}
    if text is not None:
        m["text"] = text
    if thread is not None:
        m["message_thread_id"] = thread
        if topic:
            m["is_topic_message"] = True
    m.update(extra)
    return m


def gmsg(text: str | None = None, **kw: Any) -> dict:
    return msg(text, chat={"id": GROUP, "type": "supergroup", "title": "Clip Group"}, **kw)


def reply(text: str | None = None, *, mid: int = 900, sender: int | None = 5, **extra: Any) -> dict:
    r: dict[str, Any] = {"message_id": mid, "date": DATE - 60, "chat": {"id": OWNER, "type": "private"}}
    if sender is not None:
        r["from"] = {"id": sender, "is_bot": sender in (BOT_ID, OTHER_BOT), "first_name": "Someone"}
    if text is not None:
        r["text"] = text
    r.update(extra)
    return r


def fwd_user(first: str | None = "Anna", last: str | None = "Virtanen", username: str | None = "anna_v", date: Any = DATE - 3600,
             uid: int = 55) -> dict:
    u: dict[str, Any] = {"id": uid, "is_bot": False}
    if first is not None:
        u["first_name"] = first
    if last is not None:
        u["last_name"] = last
    if username is not None:
        u["username"] = username
    o: dict[str, Any] = {"type": "user", "sender_user": u}
    if date is not None:
        o["date"] = date
    return o


def photo(*sizes: tuple[str, str, int | None]) -> list[dict]:
    out = []
    for fid, uid, size in sizes:
        p: dict[str, Any] = {"file_id": fid, "file_unique_id": uid, "width": 90, "height": 60}
        if size is not None:
            p["file_size"] = size
        out.append(p)
    return out


def fileobj(fid: str, uid: str | None = None, name: str | None = None, size: int | None = None, **extra: Any) -> dict:
    o: dict[str, Any] = {"file_id": fid}
    if uid is not None:
        o["file_unique_id"] = uid
    if name is not None:
        o["file_name"] = name
    if size is not None:
        o["file_size"] = size
    o.update(extra)
    return o


def wire(m: dict) -> str:
    """The message as Telegram's servers write JSON: `/` as `\\/` and `&` as `\\u0026` (it loads to the same dict)."""
    text = json.dumps(m).replace("/", "\\/").replace("&", "\\u0026")
    assert json.loads(text) == m
    return text


KEY = "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789_-abcde"  # the dashboard key: 43 characters of [A-Za-z0-9_-]
assert len(KEY) == 43


# ============================================================================================================= route

def _recorders(bot: bot_mod.ProfileBot, rec: list, pending_view: bool = True) -> None:
    """Commands, `_process` and the timers are recorded instead of run."""
    def command(name: str):
        async def handler(chat_id, thread_id, args):
            rec.append({"command": name, "chat": chat_id, "thread": thread_id, "args": args})
        return handler

    for attr in dir(bot_mod.ProfileBot):
        if attr.startswith("_cmd_"):
            setattr(bot, attr, command(attr[5:]))

    async def process(key, msgs, group, title):
        rec.append({"process": {"key": list(key), "messages": msgs, "group": group.name if group else None, "title": title}})

    class Timer:
        def cancel(self):
            pass

    def spawn(coro):
        coro.close()
        return Timer()

    bot._process = process
    bot._spawn = spawn


def run_route(inp: dict) -> dict:
    """handle_message over a list of messages; what each one did, what waits in the queues, the settings afterwards."""
    async def body(bot, events):
        rec: list = []
        _recorders(bot, rec)
        results = []
        for m in inp["messages"]:
            rec.clear()
            await bot.handle_message(m)
            results.append(list(rec))
        pending = [{"key": list(k), "items": [[m, protected, tagged] for m, protected, tagged in items]}
                   for k, items in bot._pending.items()]
        return {"results": results, "pending": pending, "settings": bot.store.settings(PROFILE, ""),
                "sent": [e for e in events if e[0] == "send_message"]}
    return in_bot(inp["ctx"], body)


def R(note: str, *messages: dict, c: dict | None = None) -> dict:
    return {"note": note, "ctx": c or ctx(), "messages": list(messages)}


def route_inputs() -> list:
    P7 = ctx(settings={"protected:42:7": "1"})
    PALL = ctx(settings={"protected:42:*": "1"})
    GP = ctx(settings={f"protected:{GROUP}:*": "1"})
    tag = "hello @test_bot"
    return [
        R("plain private text", msg("hello")),
        R("private text in a topic", msg("hi there", thread=7)),
        R("a reply thread without is_topic_message has thread 0", msg("hi", thread=7, topic=False)),
        R("is_topic_message false with a thread id", msg("hi", thread=7, topic=False, is_topic_message=False)),
        R("thread id 0 in a topic message", msg("hi", thread=0)),
        R("caption only", msg(None, photo=photo(("a", "u1", 10)), caption="look")),
        R("empty message (a sticker)", msg(None, sticker={"file_id": "s", "file_unique_id": "su", "emoji": "x"})),
        R("not the owner (a stranger)", msg("let me in", user=222)),
        R("no from (a channel post or anonymous admin)", msg("hi", user=None)),
        R("the owner's id as a string does not match", msg("hi", user="42")),
        R("another owner id", msg("hi", user=43), c=ctx(owner_ids=[OWNER, 43])),
        R("chat type channel is dropped", msg("hi", chat={"id": -100999, "type": "channel", "title": "News"})),
        R("chat without a type is dropped", msg("hi", chat={"id": OWNER})),
        R("no chat at all is dropped", {"message_id": 1, "from": {"id": OWNER}, "text": "x"}),
        R("group message of a configured group", gmsg("note this")),
        R("group message in a topic of a configured group", gmsg("note this", thread=5)),
        R("group message of a stranger", gmsg("hello", user=222)),
        R("group not in the config (owner)", msg("hello", chat={"id": -100777, "type": "supergroup", "title": "Other"})),
        R("plain 'group' type with a configured id", msg("hello", chat={"id": GROUP, "type": "group", "title": "Old"})),
        R("group chat title missing: the group's name is the title", msg("hello", chat={"id": GROUP, "type": "supergroup"})),
        R("group in protected mode, untagged: dropped", gmsg("just talk"), c=GP),
        R("group in protected mode, tagged: queued", gmsg(tag, entities=[ent(tag, "@test_bot")]), c=GP),
        R("group upgrade: the settings of the old chat move", msg(None, chat={"id": -555, "type": "group", "title": "G"},
                                                                 migrate_to_chat_id=-100555),
          c=ctx(settings={"protected:-555:*": "1", "protected:-555:3": "1", "topic-title:-555:3": "Ideas", "react:-555:0": "off",
                          "protected:-5551:*": "1", "protected:42:*": "1"})),
        R("group upgrade with 0 is not an upgrade", msg(None, chat={"id": GROUP, "type": "group"}, migrate_to_chat_id=0)),
        R("group upgrade seen from a private chat is ignored", msg("x", migrate_to_chat_id=-1)),
        R("protected private chat, untagged: dropped without a trace", msg("a note to myself"), c=PALL),
        R("protected topic, untagged: dropped", msg("a note", thread=7), c=P7),
        R("protected topic, another topic is not protected", msg("a note", thread=8), c=P7),
        R("protected chat, tagged by mention: queued with _protected", msg(tag, entities=[ent(tag, "@test_bot")]), c=PALL),
        R("protected chat, tagged by replying to the bot", msg("yes", reply_to_message=reply("hi", sender=BOT_ID)), c=PALL),
        R("protected chat, a forward is queued untagged", msg("see", forward_origin=fwd_user()), c=PALL),
        R("protected chat, an album part is queued untagged", msg(None, photo=photo(("a", "u", 5)), media_group_id="G1"), c=PALL),
        R("protected chat: a tagged message, then an album part, then a forward, then plain words",
          msg(tag, mid=1, entities=[ent(tag, "@test_bot")]), msg(None, mid=2, photo=photo(("a", "u", 5)), media_group_id="G1"),
          msg("fwd", mid=3, forward_origin=fwd_user()), msg("words", mid=4), c=PALL),
        R("protected chat, a command still runs", msg("/status"), c=PALL),
        R("two messages in a group queue together", gmsg("one", mid=1), gmsg("two", mid=2)),
        R("a forum topic was created (the title is kept; the service message goes on)", msg(None, thread=9,
          forum_topic_created={"name": "Recipes", "icon_color": 7322096})),
        R("a forum topic was edited", msg(None, thread=9, forum_topic_edited={"name": "Recipes 2"})),
        R("a topic name over 80 characters is cut (code points)", msg(None, thread=9, forum_topic_created={"name": "\U0001F600" * 100})),
        R("a topic name that is a number", msg(None, thread=9, forum_topic_created={"name": 5})),
        R("a topic name without a thread (main chat) is not kept", msg(None, forum_topic_created={"name": "Nope"})),
        R("a topic name with an empty name", msg(None, thread=9, forum_topic_created={"name": ""})),
        R("text with leading and trailing spaces is processed as sent", msg("  hello  ")),
        R("text is empty but the caption has words", msg("", caption="from the caption")),
    ]


@family("decode_route", "ProfileBot.handle_message", "src/assistant_bridge/bot.py:336-402",
        "Messages in order through the bot's handle_message (commands, _process and the timers recorded). `results[i]` is what "
        "message i did; `pending` the batches waiting; `settings` the settings after (a group upgrade moves keys); `sent` the "
        "messages sent without a command (none here).")(route_inputs)
def _route(inp: dict) -> dict:
    return run_route(inp)


# ------------------------------------------------------------------------------------------------------------ command

def command_inputs() -> list:
    def one(note, text, **kw):
        return R(note, msg(text, **kw))
    return [
        one("new", "/new"), one("new with a title", "/new My title"), one("upper case command", "/NEW"),
        one("mixed case", "/NeW x"), one("/start", "/start"), one("/help is /start", "/help"),
        one("cancel", "/cancel"), one("cancel for this bot", "/cancel@test_bot"), one("cancel for another bot", "/cancel@other_bot"),
        one("target in upper case", "/new@TEST_BOT title"), one("target of another bot", "/new@other_bot title"),
        one("empty target ('/new@')", "/new@ x"),
        one("leading space is stripped", "  /new x  "), one("trailing newline", "/new\n"),
        one("args are stripped", "/model    sonnet   "), one("args keep inner spaces", "/model a  b"),
        one("a tab is not a separator for ordinary commands", "/new\ttitle"),
        one("a newline is not a separator for ordinary commands", "/new\ntitle"),
        one("persona takes several lines", "/persona line one\nline two\n\nline four"),
        one("persona splits at a tab or newline", "/persona\nfirst"), one("persona with only spaces", "/persona   "),
        one("persona for this bot", "/persona@test_bot a\nb"), one("persona for another bot", "/persona@other_bot a\nb"),
        one("persona in capitals", "/PERSONA a\nb"), one("topic takes several lines", "/topic role: x\nlimits: y"),
        one("topic for another bot", "/topic@someone x"),
        one("unknown command is a message", "/unknown thing"), one("a slash alone", "/"), one("a slash and a space", "/ new"),
        one("a path is not a command here but looks like one", "/usr/bin/env x"), one("a command that is not a name", "/new-york"),
        one("react on", "/react on"), one("react@bot", "/react@test_bot off"),
        one("social", "/social"), one("watcher with a name", "/watcher my-watch"), one("dashboard off", "/dashboard off"),
        one("info", "/info"), one("status", "/status"), one("model default", "/model default"), one("protect chat", "/protect chat"),
        one("a command with an astral argument", "/new \U0001F600 title"),
        one("a command in a topic", "/new Sub", thread=7), one("a command in a reply thread (no topic)", "/new", thread=7, topic=False),
        R("a caption is a command too", msg(None, photo=photo(("a", "u", 5)), caption="/new from caption")),
        R("a forwarded '/new' is not a command", msg("/new", forward_origin=fwd_user())),
        R("a forward with a null origin is not a command either", msg("/new", forward_origin=None)),
        R("a forward with an empty origin is not a command either", msg("/new", forward_origin={})),
        R("a reply to a forward is a command", msg("/new", reply_to_message=reply("x", forward_origin=fwd_user()))),
        R("a command in a configured group", gmsg("/new@test_bot")),
        R("a command in a configured group's topic", gmsg("/reset", thread=4)),
        R("a command from a stranger in a group", gmsg("/new", user=222)),
        R("a command for another bot in the group is dropped", gmsg("/new@other_bot")),
        R("a command with no known username runs even when it names another bot", msg("/new@other_bot x"), c=ctx(username=None)),
        R("a command with a username that is empty", msg("/new@other_bot x"), c=ctx(username="")),
        R("a command in a protected chat", msg("/new"), c=ctx(settings={"protected:42:*": "1"})),
        R("a command in a protected topic", msg("/new", thread=7), c=ctx(settings={"protected:42:7": "1"})),
        R("text starting with a slash after the first character is not a command", msg("hello /new")),
    ]


family("decode_command", "ProfileBot.handle_message (the command split)", "src/assistant_bridge/bot.py:382-395",
       "The command split: `command` is the handler name the text selects, `args` what it is given (stripped; /persona and /topic "
       "keep their lines). A text that selects no handler becomes a message (`process`).")(command_inputs)(_route)


# -------------------------------------------------------------------------------------------------------------- scrub

def scrub_inputs() -> list:
    link = f"https://ampi.example/ampi/login?k={KEY}"
    frag = f"https://ampi.example/ampi/#k={KEY}"
    cases: list[tuple[str, dict]] = [
        ("key after ?", msg(f"open {link} now")),
        ("key after #", msg(f"open {frag}")),
        ("key after &", msg(f"https://x.example/a?b=1&k={KEY}&c=2")),
        ("key after & in a text_link url", msg("click here", entities=[{"type": "text_link", "offset": 0, "length": 5, "url": link}])),
        ("key in a caption", msg(None, photo=photo(("a", "u", 5)), caption=f"screenshot {link}")),
        ("key in a caption entity url", msg(None, photo=photo(("a", "u", 5)), caption="here",
                                            caption_entities=[{"type": "text_link", "offset": 0, "length": 4, "url": frag}])),
        ("key in the quoted message", msg("what is this", reply_to_message=reply(f"your link: {link}", sender=BOT_ID))),
        ("key in the quoted message's caption", msg("what is this", reply_to_message=reply(None, caption=link))),
        ("key in a forwarded message's text", msg(f"{link}", forward_origin=fwd_user())),
        ("key in a forward origin's name", msg("x", forward_origin={"type": "hidden_user", "sender_user_name": f"n?k={KEY}", "date": DATE})),
        ("key in the sender's name", {**msg("x"), "from": {"id": OWNER, "first_name": f"a&k={KEY}"}}),
        ("several keys, different forms", msg(f"{link} and {frag} and ?k={KEY}")),
        ("key twice in a row", msg(f"?k={KEY}?k={KEY}")),
        ("a 44-character key: the first 43 are replaced", msg(f"?k={KEY}Z")),
        ("a 42-character key is not a key", msg(f"?k={KEY[:42]}")),
        ("the 43 characters are followed by a non-ASCII letter", msg(f"?k={KEY}\u00e9\U0001F600")),
        ("43 key characters end where a JSON escape starts", msg(f"?k={KEY}\n\"quoted\" \\ back")),
        ("a key after a newline and an astral character", msg(f"\U0001F600\n#k={KEY}")),
        ("an entity after the key keeps its offset", msg(f"?k={KEY} @test_bot", entities=[ent(f"?k={KEY} @test_bot", "@test_bot")])),
        ("an astral character before the key keeps the entity in place",
         msg(f"\U0001F600 ?k={KEY} @test_bot", entities=[ent(f"\U0001F600 ?k={KEY} @test_bot", "@test_bot")])),
        ("no ?#& before k= is not a key", msg(f"k={KEY} and xk={KEY}")),
        ("uppercase K is not a key", msg(f"?K={KEY}")),
        ("a percent-encoded question mark is not matched", msg(f"%3Fk={KEY}")),
        ("a literal backslash-u0026 in the text is not an ampersand", msg("\\u0026k=" + KEY)),
        ("key characters outside the class end the key", msg(f"?k={KEY[:20]}.{KEY[21:]}")),
        ("a key in a group message", gmsg(f"link: {link}")),
        ("a key in a command's arguments", msg(f"/new {link}")),
        ("a message without a key is untouched", msg("nothing here ?k=short")),
        ("numbers and booleans pass through the round trip", msg("x", edit_date=1, location={"latitude": 1e-7, "longitude": 51.5},
                                                                 has_protected_content=True, nothing=None, big=10 ** 20)),
    ]
    out = []
    for note, m in cases:
        out.append({"note": note, "ctx": ctx(), "messages": [m], "wire": [wire(m)]})
    return out


family("decode_scrub", "ProfileBot.handle_message (DASH_KEY scrub)", "src/assistant_bridge/bot.py:35,337-338",
       "The dashboard-key scrub: `json.dumps` of a message update, `DASH_KEY` replaced by `k=` and 43 `x` (the same length). "
       "`wire` is the same message as Telegram writes JSON (escaped `/` and `&`); only the decoded values count.",
       header={"dash_key": bot_mod.DASH_KEY.pattern})(scrub_inputs)(_route)


# ------------------------------------------------------------------------------------------------------------- facts

def facts_of(bot: bot_mod.ProfileBot, m: dict) -> dict:
    """Everything a decoder derives from one message without the network. The `reply` block mirrors the Quote fields of
    stage2-bridge.md 19.3 and the inline expressions at bot.py:416-418, 858, 863, 881 (they are not functions today)."""
    r = m.get("reply_to_message") or {}
    reply_facts = None
    if r:
        root = bool(r.get("forum_topic_created") or (m.get("is_topic_message") and r.get("message_id") == m.get("message_thread_id")))
        sender = (r.get("from") or {}).get("id")
        reply_facts = {
            "text": (r.get("text") or r.get("caption") or "").strip(),
            "from_bot": bot.bot_id is not None and sender == bot.bot_id,
            "from_own_bot": sender in bot.own_bot_ids,
            "starts_topic": bool(r.get("forum_topic_created")),
            "is_thread_root": root,
            "forward_note": attempt(lambda: bot_mod._forward_note(r)),
            "withheld": attempt(lambda: bot._withheld_forward(r)),
            "is_social_text": bot.store.is_social_text((r.get("text") or r.get("caption") or "").strip()),
            "is_social_message": bot.store.is_social_message((m.get("chat") or {}).get("id"), r.get("message_id")),
        }
    return {
        "text": (m.get("text") or m.get("caption") or "").strip(),
        "forward_note": attempt(lambda: bot_mod._forward_note(m)),
        "hidden_links": attempt(lambda: bot_mod._hidden_links(m)),
        "from_others": attempt(lambda: bot_mod._from_others(m)),
        "withheld": attempt(lambda: bot._withheld_forward(m)),
        "tagged": attempt(lambda: bot._tagged(m)),
        "reply": reply_facts,
    }


def run_facts(inp: dict) -> dict:
    async def body(bot, events):
        return facts_of(bot, inp["msg"])
    return in_bot(inp["ctx"], body)


def F(note: str, m: dict, c: dict | None = None) -> dict:
    return {"note": note, "ctx": c or ctx(), "msg": m}


def facts_inputs() -> list:
    T = "\U0001F600\U0001F600 hey @Test_Bot, look"
    T2 = "hey @test_bot"
    cases: list[dict] = []
    add = lambda note, m, c=None: cases.append(F(note, m, c))  # noqa: E731

    # --- forward notes: every origin kind
    add("forward from a user: first, last, username", msg("x", forward_origin=fwd_user()))
    add("forward from a user: first name only", msg("x", forward_origin=fwd_user(last=None, username=None)))
    add("forward from a user: last name only", msg("x", forward_origin=fwd_user(first=None, username=None)))
    add("forward from a user: username only", msg("x", forward_origin=fwd_user(first=None, last=None)))
    add("forward from a user: no names", msg("x", forward_origin=fwd_user(first=None, last=None, username=None)))
    add("forward from a user: empty names", msg("x", forward_origin=fwd_user(first="", last="", username="")))
    add("forward from a user: no date", msg("x", forward_origin=fwd_user(date=None)))
    add("forward from a user: date 0", msg("x", forward_origin=fwd_user(date=0)))
    add("forward from a user: negative date", msg("x", forward_origin=fwd_user(date=-86400)))
    add("forward from a user: a float date is not shown", msg("x", forward_origin=fwd_user(date=1700000000.5)))
    add("forward from a user: a string date is not shown", msg("x", forward_origin=fwd_user(date="1700000000")))
    add("forward from a user: a boolean date counts as an integer", msg("x", forward_origin=fwd_user(date=True)))
    add("forward from a user: the last second of 9999", msg("x", forward_origin=fwd_user(date=253402300799)))
    add("forward from a user: a date past year 9999 crashes", msg("x", forward_origin=fwd_user(date=253402300800)))
    add("forward from a user: a date beyond the platform's range crashes", msg("x", forward_origin=fwd_user(date=10 ** 20)))
    add("forward from a user: non-ASCII names", msg("x", forward_origin=fwd_user(first="Zo\u00eb", last="\u7530\u4e2d \U0001F600", username="z")))
    add("forward from a user: sender_user is null", msg("x", forward_origin={"type": "user", "sender_user": None, "date": DATE}))
    add("forward from a user: no sender_user", msg("x", forward_origin={"type": "user", "date": DATE}))
    add("forward from the bot itself", msg("x", forward_origin=fwd_user(uid=BOT_ID, first="Ampi", last=None, username=USERNAME)))
    add("forward from another bot of the profile", msg("x", forward_origin=fwd_user(uid=OTHER_BOT, first="Other", last=None, username="other_bot")))
    add("forward from a hidden user", msg("x", forward_origin={"type": "hidden_user", "sender_user_name": "Someone Hidden", "date": DATE}))
    add("forward from a hidden user without a name", msg("x", forward_origin={"type": "hidden_user", "date": DATE}))
    add("forward from a hidden user with an empty name", msg("x", forward_origin={"type": "hidden_user", "sender_user_name": "", "date": DATE}))
    add("forward from a channel with username and message id (a link)", msg("x", forward_origin={
        "type": "channel", "chat": {"id": -100200, "title": "News", "username": "newsroom", "type": "channel"}, "message_id": 77, "date": DATE}))
    add("forward from a channel with username, no message id", msg("x", forward_origin={
        "type": "channel", "chat": {"id": -100200, "title": "News", "username": "newsroom"}, "date": DATE}))
    add("forward from a channel with message id 0 (no link)", msg("x", forward_origin={
        "type": "channel", "chat": {"id": -100200, "title": "News", "username": "newsroom"}, "message_id": 0, "date": DATE}))
    add("forward from a private channel (no username, no link)", msg("x", forward_origin={
        "type": "channel", "chat": {"id": -100200, "title": "Secret"}, "message_id": 5, "date": DATE}))
    add("forward from a channel without a title", msg("x", forward_origin={"type": "channel", "chat": {"id": -1}, "date": DATE}))
    add("forward from a channel with neither chat nor sender_chat", msg("x", forward_origin={"type": "channel", "date": DATE}))
    add("forward origin 'chat' names the chat in sender_chat", msg("x", forward_origin={
        "type": "chat", "sender_chat": {"id": -100300, "title": "Group Chat", "username": "grp"}, "message_id": 9, "date": DATE}))
    add("forward origin 'chat' with both chat and sender_chat: chat wins", msg("x", forward_origin={
        "type": "chat", "chat": {"title": "A"}, "sender_chat": {"title": "B", "username": "b"}, "message_id": 9}))
    add("forward origin 'chat' with an empty chat falls to sender_chat", msg("x", forward_origin={
        "type": "chat", "chat": {}, "sender_chat": {"title": "B"}}))
    add("forward with an unknown origin type", msg("x", forward_origin={"type": "from_the_future", "date": DATE}))
    add("forward origin without a type", msg("x", forward_origin={"date": DATE}))
    add("forward origin that is empty: Python says it was forwarded but names nothing", msg("x", forward_origin={}))
    add("forward origin that is null", msg("x", forward_origin=None))
    add("no forward", msg("x"))
    add("channel title with HTML and an astral character", msg("x", forward_origin={
        "type": "channel", "chat": {"title": "<b>News</b> \U0001F4F0", "username": "n_1"}, "message_id": 3, "date": DATE}))
    add("a forward with a caption and a photo", msg(None, photo=photo(("a", "u", 5)), caption="cap", forward_origin=fwd_user()))
    add("the old forward_from field is not read", msg("x", forward_from={"id": 5, "first_name": "Old"}, forward_date=DATE))

    # --- hidden links
    add("text_link entity", msg("click here", entities=[{"type": "text_link", "offset": 0, "length": 5, "url": "https://a.example/x"}]))
    add("text_link twice with the same url: once", msg("a b", entities=[
        {"type": "text_link", "offset": 0, "length": 1, "url": "https://a.example/x"},
        {"type": "text_link", "offset": 2, "length": 1, "url": "https://a.example/x"}]))
    add("text_link in text and caption entities: text first", msg("a", caption="b", entities=[
        {"type": "text_link", "offset": 0, "length": 1, "url": "https://t.example"}], caption_entities=[
        {"type": "text_link", "offset": 0, "length": 1, "url": "https://c.example"}, {"type": "text_link", "url": "https://t.example"}]))
    add("a plain url entity is not hidden", msg("https://a.example", entities=[{"type": "url", "offset": 0, "length": 17}]))
    add("text_link without a url", msg("x", entities=[{"type": "text_link", "offset": 0, "length": 1}]))
    add("text_link with an empty url", msg("x", entities=[{"type": "text_link", "offset": 0, "length": 1, "url": ""}]))
    add("entities that are null", msg("x", entities=None, caption_entities=None))
    add("url on another entity type is ignored", msg("x", entities=[{"type": "bold", "offset": 0, "length": 1, "url": "https://no.example"}]))
    add("links with spaces and non-ASCII", msg("x", entities=[{"type": "text_link", "offset": 0, "length": 1, "url": "https://\u00e9.example/a b?c=\U0001F600"}]))
    add("entity without a type", msg("x", entities=[{"offset": 0, "length": 1, "url": "https://no.example"}]))
    add("entity that is not an object crashes", msg("x", entities=["text_link"]))

    # --- tagged: mentions, UTF-16 offsets, replies
    add("mention at the start", msg(T2, entities=[ent(T2, "@test_bot")]))
    add("mention after two astral characters (UTF-16 offsets)", msg(T, entities=[ent(T, "@Test_Bot")]))
    add("the same mention with a code-point offset is not found", msg(T, entities=[{"type": "mention", "offset": 3, "length": 9}]))
    add("mention after astral characters and a combining mark", msg("e\u0301\U0001F468\u200d\U0001F469 @test_bot", entities=[
        ent("e\u0301\U0001F468\u200d\U0001F469 @test_bot", "@test_bot")]))
    add("an offset that splits an astral character", msg("\U0001F600@test_bot", entities=[{"type": "mention", "offset": 1, "length": 9}]))
    add("a length that ends in the middle of an astral character", msg("@test_bot\U0001F600", entities=[{"type": "mention", "offset": 0, "length": 10}]))
    add("mention upper case", msg("@TEST_BOT", entities=[ent("@TEST_BOT", "@TEST_BOT")]))
    add("mention of a longer name", msg("@test_bot_2 hi", entities=[ent("@test_bot_2 hi", "@test_bot_2")]))
    add("mention of a shorter name", msg("@test hi", entities=[ent("@test hi", "@test")]))
    add("name without @", msg("test_bot hi", entities=[{"type": "mention", "offset": 0, "length": 8}]))
    add("mention overruns the text", msg("@test_bot", entities=[{"type": "mention", "offset": 0, "length": 50}]))
    add("mention beyond the text", msg("x", entities=[{"type": "mention", "offset": 900, "length": 9}]))
    add("mention without offset and length", msg("@test_bot", entities=[{"type": "mention"}]))
    add("mention with null offset", msg("@test_bot", entities=[{"type": "mention", "offset": None, "length": 9}]))
    add("mention with a negative offset", msg("a @test_bot", entities=[{"type": "mention", "offset": -9, "length": 9}]))
    add("mention in the caption", msg(None, photo=photo(("a", "u", 5)), caption="\U0001F600 @test_bot read", caption_entities=[
        ent("\U0001F600 @test_bot read", "@test_bot")]))
    add("mention entity in the wrong field (caption entities over text)", msg("@test_bot", caption_entities=[ent("@test_bot", "@test_bot")]))
    add("mention when the text is only a caption entity list", msg("hello", entities=[ent("hello", "hello")]))
    add("the second of two mentions matches", msg("@other_bot @test_bot", entities=[ent("@other_bot @test_bot", "@other_bot"), ent("@other_bot @test_bot", "@test_bot")]))
    add("text_mention of this bot", msg("hey you", entities=[{"type": "text_mention", "offset": 0, "length": 3, "user": {"id": BOT_ID}}]))
    add("text_mention of another user", msg("hey you", entities=[{"type": "text_mention", "offset": 0, "length": 3, "user": {"id": 5}}]))
    add("text_mention of another bot of the profile", msg("hey you", entities=[{"type": "text_mention", "offset": 0, "length": 3, "user": {"id": OTHER_BOT}}]))
    add("text_mention without a user", msg("hey you", entities=[{"type": "text_mention", "offset": 0, "length": 3}]))
    add("text_mention in the caption", msg(None, photo=photo(("a", "u", 5)), caption="hey", caption_entities=[
        {"type": "text_mention", "offset": 0, "length": 3, "user": {"id": BOT_ID}}]))
    add("mention while the username is unknown", msg(T2, entities=[ent(T2, "@test_bot")]), ctx(username=None))
    add("mention while the username is empty", msg(T2, entities=[ent(T2, "@test_bot")]), ctx(username=""))
    add("text_mention while the bot id is unknown", msg("hey you", entities=[{"type": "text_mention", "offset": 0, "length": 3, "user": {"id": BOT_ID}}]),
        ctx(bot_id=None, own_bot_ids=[]))
    add("a forwarded message that names the bot tags nobody", msg(T2, entities=[ent(T2, "@test_bot")], forward_origin=fwd_user()))
    add("a null forward_origin key also counts as forwarded", msg(T2, entities=[ent(T2, "@test_bot")], forward_origin=None))
    add("reply to a message of the bot", msg("yes", reply_to_message=reply("hi", sender=BOT_ID)))
    add("reply to another bot of the profile (not this one)", msg("yes", reply_to_message=reply("hi", sender=OTHER_BOT)))
    add("reply to someone else", msg("yes", reply_to_message=reply("hi", sender=5)))
    add("reply to a message without a sender", msg("yes", reply_to_message=reply("hi", sender=None)))
    add("reply to a topic's root message (forum_topic_created) is not a tag", msg("yes", thread=7, reply_to_message=reply(None, sender=BOT_ID, forum_topic_created={"name": "T"})))
    add("in a topic, the reply to the root message (id == thread) is not a tag", msg("yes", thread=7, reply_to_message=reply("root", sender=BOT_ID, mid=7)))
    add("in a topic, a reply to a message with another id is a tag", msg("yes", thread=7, reply_to_message=reply("m", sender=BOT_ID, mid=8)))
    add("a reply to the root id outside a topic message is a tag", msg("yes", thread=7, topic=False, reply_to_message=reply("m", sender=BOT_ID, mid=7)))
    add("a forwarded reply to the bot is not a tag", msg("yes", reply_to_message=reply("hi", sender=BOT_ID), forward_origin=fwd_user()))
    add("reply that is null", msg("yes", reply_to_message=None))
    add("reply that is empty", msg("yes", reply_to_message={}))
    add("reply to the bot with caption only", msg("yes", reply_to_message=reply(None, sender=BOT_ID, caption="a picture of a cat")))
    add("reply text is stripped", msg("yes", reply_to_message=reply("  padded  ", sender=5)))
    add("reply text with astral characters", msg("yes", reply_to_message=reply("\U0001F600 " * 3, sender=5)))
    add("reply to an own-bot message with a forward origin", msg("yes", reply_to_message=reply("x", sender=OTHER_BOT, forward_origin=fwd_user())))
    add("reply that is a social text", msg("what", reply_to_message=reply(SOCIAL, sender=BOT_ID)))
    add("reply to a stored social message", msg("what", reply_to_message=reply("short", sender=BOT_ID, mid=90)))
    add("reply to a message with the same id in another chat", msg("what", chat={"id": 43, "type": "private"}, reply_to_message=reply("short", mid=90)))

    # --- withheld forwards (and from_others)
    add("withheld: forward from the bot itself", msg("x", forward_origin=fwd_user(uid=BOT_ID)))
    add("withheld: forward from another bot of the profile", msg("x", forward_origin=fwd_user(uid=OTHER_BOT)))
    add("shown: forward from a user who is not one of ours", msg("x", forward_origin=fwd_user(uid=5)))
    add("withheld: a user forward whose text is a stored social text", msg(SOCIAL, forward_origin=fwd_user(uid=5)))
    add("withheld: a user forward with the social text in the caption", msg(None, caption=SOCIAL, photo=photo(("a", "u", 5)), forward_origin=fwd_user(uid=5)))
    add("shown: a social text that has been edited (one letter)", msg(SOCIAL + "!", forward_origin=fwd_user(uid=5)))
    add("withheld: whitespace is normalised in the comparison", msg("  ".join(SOCIAL.split(" ")), forward_origin=fwd_user(uid=5)))
    add("shown: text too short to remember", msg("Done.", forward_origin=fwd_user(uid=5)), ctx(social_texts=["Done."]))
    add("withheld: hidden user with a social text", msg(SOCIAL, forward_origin={"type": "hidden_user", "sender_user_name": "H", "date": DATE}))
    add("shown: hidden user with other text", msg("some other text of the owner's friend", forward_origin={"type": "hidden_user", "sender_user_name": "H", "date": DATE}))
    add("withheld: channel with a social text", msg(SOCIAL, forward_origin={"type": "channel", "chat": {"title": "C"}, "date": DATE}))
    add("shown: channel with other text", msg("channel news of the day, a longer text", forward_origin={"type": "channel", "chat": {"title": "C"}, "date": DATE}))
    add("withheld: chat origin with a social text", msg(SOCIAL, forward_origin={"type": "chat", "sender_chat": {"title": "C"}}))
    add("withheld: an origin of an unknown type", msg("some text of the owner's friend", forward_origin={"type": "from_the_future"}))
    add("withheld: an empty forward origin", msg("some text of the owner's friend", forward_origin={}))
    add("withheld: a null forward origin", msg("some text of the owner's friend", forward_origin=None))
    add("not a forward at all", msg("some text of the owner's friend"))
    add("a user forward of the bot with no sender_user id", msg("x", forward_origin={"type": "user", "sender_user": {}, "date": DATE}))
    add("shown: a forward from a user when no other bot is known", msg("x", forward_origin=fwd_user(uid=BOT_ID)), ctx(own_bot_ids=[]))
    add("a social text of 19 characters is not remembered", msg("a" * 19, forward_origin=fwd_user(uid=5)), ctx(social_texts=["a" * 19]))
    add("a social text of 20 characters is remembered", msg("a" * 20, forward_origin=fwd_user(uid=5)), ctx(social_texts=["a" * 20]))
    add("a social text of 20 characters with non-ASCII", msg("\u00e9" * 20, forward_origin=fwd_user(uid=5)), ctx(social_texts=["\u00e9" * 20]))
    add("padded social text: stripped length counts", msg("  " + "b" * 18 + "  ", forward_origin=fwd_user(uid=5)), ctx(social_texts=["b" * 18]))
    return cases


family("decode_facts", "bot._forward_note, _hidden_links, _from_others, ProfileBot._withheld_forward, ._tagged",
       "src/assistant_bridge/bot.py:409-431,834-846,1277-1325",
       "One message, everything derived from it without the network: the forward note (or null), the hidden links, whether it is "
       "someone else's text, whether a forward is withheld, whether the owner tagged the bot, and the `reply` facts the neutral "
       "Quote carries (mirrors of inline expressions).")(facts_inputs)(run_facts)


# ----------------------------------------------------------------------------------------------------------- for_ampi

def run_for_ampi(inp: dict) -> dict:
    items = copy.deepcopy(inp["batch"])
    batch = [(it["msg"], it["protected"], it["tagged"]) for it in items]
    kept = bot_mod.ProfileBot._for_ampi(batch)
    return {"kept": [next(i for i, b in enumerate(batch) if b[0] is m) for m in kept]}


def for_ampi_inputs() -> list:
    def b(msg_: dict, protected: bool, tagged: bool) -> dict:
        return {"msg": msg_, "protected": protected, "tagged": tagged}
    plain = msg("words")
    fwd = msg("fwd", forward_origin=fwd_user())
    alb = lambda g, n=1: msg(None, photo=photo(("a", "u", 5)), media_group_id=g, mid=n)  # noqa: E731
    return [
        {"note": "empty batch", "batch": []},
        {"note": "unprotected messages all stay", "batch": [b(plain, False, False), b(fwd, False, False)]},
        {"note": "protected, untagged, nothing tagged: nothing", "batch": [b(plain, True, False), b(fwd, True, False)]},
        {"note": "a tag brings the forwards that came with it", "batch": [b(plain, True, False), b(msg("tag"), True, True), b(fwd, True, False)]},
        {"note": "a tag does not bring the owner's other words", "batch": [b(msg("a"), True, False), b(msg("tag"), True, True), b(msg("b"), True, False)]},
        {"note": "a tagged album part brings the rest of its album", "batch": [b(alb("G1", 1), True, False), b(alb("G1", 2), True, True), b(alb("G2", 3), True, False)]},
        {"note": "an album that nobody tagged stays out", "batch": [b(alb("G1", 1), True, False), b(alb("G1", 2), True, False)]},
        {"note": "a tag without an album key brings no album parts without a key", "batch": [b(msg("tag"), True, True), b(msg(None, photo=photo(("a", "u", 5))), True, False)]},
        {"note": "a tagged message with an empty album id", "batch": [b(msg("t", media_group_id=""), True, True), b(msg("x", media_group_id=""), True, False)]},
        {"note": "tagged but not protected", "batch": [b(plain, False, True), b(fwd, True, False)]},
        {"note": "protected flag false and tagged true counts as plain unprotected", "batch": [b(plain, False, True)]},
        {"note": "a forward with a null origin counts as a forward", "batch": [b(msg("t"), True, True), b(msg("f", forward_origin=None), True, False)]},
        {"note": "order is kept", "batch": [b(fwd, True, False), b(msg("t"), True, True), b(plain, False, False), b(alb("G", 4), True, False)]},
        {"note": "two albums, one tagged", "batch": [b(alb("A", 1), True, False), b(alb("B", 2), True, False), b(alb("B", 3), True, True), b(alb("A", 4), True, False)]},
    ]


family("decode_for_ampi", "ProfileBot._for_ampi", "src/assistant_bridge/bot.py:433-440",
       "A batch of (message, protected-when-it-came, tagged) and the indexes of what is for Ampi, in order.")(for_ampi_inputs)(run_for_ampi)


# ----------------------------------------------------------------------------------------------------------- prompts

def run_attachments(inp: dict) -> dict:
    async def body(bot, events):
        with patched(bot_mod, datetime=FixedDatetime):
            if inp["transcripts"] is not None:
                answers = list(inp["transcripts"])
                asks: list = []

                def fake_request(ask, socket, timeout):
                    asks.append([ask, socket, timeout])
                    events.append(["transcript", ask])
                    return answers.pop(0)
                bot.tg_request = fake_request
            with patched(bot_mod, TRANSCRIPT_POLL=0):
                notes = await bot._save_attachments(inp["msg"])
        return {"notes": notes, "events": events}
    c = copy.deepcopy(inp["ctx"])
    return in_bot(c, body)


def A(note: str, m: dict, c: dict | None = None, transcripts: list | None = None) -> dict:
    return {"note": note, "ctx": c or ctx(), "msg": m, "transcripts": transcripts}


def attachments_inputs() -> list:
    big = 20 * 1024 * 1024
    return [
        A("no attachments", msg("hello")),
        A("a photo: the largest size", msg(None, photo=photo(("small", "us", 100), ("mid", "um", 1000), ("large", "ul", 10000)))),
        A("a photo without a unique id", msg(None, photo=[{"file_id": "p1", "width": 1, "height": 1}])),
        A("a photo list that is empty", msg(None, photo=[])),
        A("a photo whose last entry has no file id: the download fails", msg(None, photo=[{"file_unique_id": "u"}])),
        A("a document with a name", msg(None, document=fileobj("d1", "ud", "report.pdf", 5000))),
        A("a document without a name", msg(None, document=fileobj("d2", "ud2", None, 5000))),
        A("a document with an empty name", msg(None, document=fileobj("d2", "ud2", "", 5000))),
        A("a document without a name or a unique id", msg(None, document={"file_id": "d3"})),
        A("a document name that is a path", msg(None, document=fileobj("d4", "u", "../../etc/passwd"))),
        A("a document name with a Windows path", msg(None, document=fileobj("d4", "u", "C:\\Users\\a\\x.txt"))),
        A("a document name with spaces, dots and non-ASCII", msg(None, document=fileobj("d5", "u", "My R\u00e9sum\u00e9 (final) v2.PDF"))),
        A("a document name that is only dots", msg(None, document=fileobj("d6", "u", "..."))),
        A("a document name longer than 100 characters", msg(None, document=fileobj("d7", "u", "n" * 150 + ".txt"))),
        A("a document name of astral characters", msg(None, document=fileobj("d8", "u", "\U0001F600\U0001F601.png"))),
        A("a voice message", msg(None, voice=fileobj("v1", "uv", None, 3000, duration=4, mime_type="audio/ogg"))),
        A("a voice message with a transcript", msg(None, voice=fileobj("v1", "uv", None, 3000, duration=4)),
          c=ctx(tg_socket="/run/tg.sock"), transcripts=[{"ok": True, "text": "  hello there  "}]),
        A("a voice message whose transcript is pending, then done", msg(None, voice=fileobj("v1", "uv", None, 3000, duration=4)),
          c=ctx(tg_socket="/run/tg.sock"), transcripts=[{"ok": True, "pending": True}, {"ok": True, "text": "done"}]),
        A("a voice message whose transcript is empty", msg(None, voice=fileobj("v1", "uv", None, 3000)),
          c=ctx(tg_socket="/run/tg.sock"), transcripts=[{"ok": True, "text": " "}]),
        A("a voice message whose transcript failed", msg(None, voice=fileobj("v1", "uv", None, 3000)),
          c=ctx(tg_socket="/run/tg.sock"), transcripts=[{"ok": False, "error": "x" * 400}]),
        A("a voice message whose transcript failed without a reason", msg(None, voice=fileobj("v1", "uv", None, 3000)),
          c=ctx(tg_socket="/run/tg.sock"), transcripts=[{"ok": False}]),
        A("a voice message in a group asks about the chat, not the bot", {**gmsg(None, voice=fileobj("v1", "uv", None, 3000, duration=7))},
          c=ctx(tg_socket="/run/tg.sock"), transcripts=[{"ok": True, "text": "x"}]),
        A("a voice message without a duration asks for 0", msg(None, voice=fileobj("v1", "uv", None, 3000)),
          c=ctx(tg_socket="/run/tg.sock"), transcripts=[{"ok": True, "text": "x"}]),
        A("a voice message with no date asks for null", {k: v for k, v in msg(None, voice=fileobj("v1", "uv")).items() if k != "date"},
          c=ctx(tg_socket="/run/tg.sock"), transcripts=[{"ok": True, "text": "x"}]),
        A("a video note with a transcript", msg(None, video_note=fileobj("vn", "uvn", None, 9000, duration=11, length=240)),
          c=ctx(tg_socket="/run/tg.sock"), transcripts=[{"ok": True, "text": "from the video"}]),
        A("a video note without a transcript socket", msg(None, video_note=fileobj("vn", "uvn", None, 9000, duration=11))),
        A("a voice message whose download failed gets no transcript", msg(None, voice=fileobj("v1", "uv")),
          c=ctx(tg_socket="/run/tg.sock", get_file_fails=["v1"]), transcripts=[]),
        A("an audio file with a name", msg(None, audio=fileobj("a1", "ua", "song.flac", 7000, duration=200))),
        A("an audio file without a name", msg(None, audio=fileobj("a1", "ua", None, 7000))),
        A("a video", msg(None, video=fileobj("m1", "um", "clip.mov", 90000, duration=9))),
        A("a video without a name", msg(None, video=fileobj("m1", "um", None, 90000))),
        A("a GIF: Telegram sends both document and animation, Python saves both", msg(None,
          animation=fileobj("g1", "ug", "giphy.gif.mp4", 100000, duration=3, width=320, height=240, mime_type="video/mp4"),
          document=fileobj("g1", "ug", "giphy.gif.mp4", 100000, mime_type="video/mp4"))),
        A("a GIF without names: two different names", msg(None, animation=fileobj("g2", "ug2", None, 100000, duration=3),
                                                         document=fileobj("g2", "ug2", None, 100000))),
        A("an animation alone", msg(None, animation=fileobj("g3", "ug3", None, 10))),
        A("a photo and a document in one message", msg(None, photo=photo(("p", "up", 10)), document=fileobj("d", "ud", "a.txt", 5))),
        A("every kind in field order", msg(None, photo=photo(("p", "up", 10)), document=fileobj("d", "ud", "a.txt", 5),
          voice=fileobj("v", "uv"), audio=fileobj("a", "ua"), video=fileobj("m", "um"), video_note=fileobj("n", "un"), animation=fileobj("g", "ug"))),
        A("file_size absent counts as 0", msg(None, document=fileobj("d", "ud", "a.bin"))),
        A("file_size null counts as 0", msg(None, document=fileobj("d", "ud", "a.bin", None, file_size=None))),
        A("file_size 0", msg(None, document=fileobj("d", "ud", "a.bin", 0))),
        A("file_size exactly the limit is downloaded", msg(None, document=fileobj("d", "ud", "a.bin", big))),
        A("file_size one over the limit is refused", msg(None, document=fileobj("d", "ud", "a.bin", big + 1))),
        A("file_size 25 MB (decimal megabytes in the note)", msg(None, document=fileobj("d", "ud", "a.bin", 25_000_000))),
        A("file_size 21 000 000 rounds down", msg(None, video=fileobj("d", "ud", "v.mp4", 20_999_999 + 1))),
        A("file_size 999 999 999 999", msg(None, video=fileobj("d", "ud", "v.mp4", 999_999_999_999))),
        A("file_size as a float", msg(None, document=fileobj("d", "ud", "a.bin", None, file_size=30000000.0))),
        A("file_size as a string crashes", msg(None, document=fileobj("d", "ud", "a.bin", None, file_size="100"))),
        A("too large, then fine: the second is still downloaded", msg(None, document=fileobj("d", "ud", "big.bin", big + 5), photo=photo(("p", "up", 5)))),
        A("getFile fails (the rest go on)", msg(None, document=fileobj("d", "ud", "a.bin"), voice=fileobj("v", "uv")), c=ctx(get_file_fails=["d"])),
        A("getFile answers without a path", msg(None, document=fileobj("d", "ud", "a.bin")), c=ctx(no_path=["d"])),
        A("the download fails", msg(None, document=fileobj("d", "ud", "a.bin")), c=ctx(download_fails=["d"])),
        A("an attachment object without a file id", msg(None, document={"file_name": "x.txt", "file_unique_id": "u"})),
        A("an empty document object is no attachment", msg(None, document={})),
        A("a document that is null", msg(None, document=None)),
        A("a sticker, a poll and a dice are not attachments", msg(None, sticker=fileobj("s", "us"), dice={"emoji": "x", "value": 3})),
        A("a name with the same stem twice (names do not collide-check)", msg(None, document=fileobj("d", "ud", "a.txt"), audio=fileobj("a", "ua", "a.txt"))),
        A("a name with a NUL and control characters", msg(None, document=fileobj("d", "ud", "a\u0000b\nc\u202e.txt"))),
        A("a name with a leading dot and underscores", msg(None, document=fileobj("d", "ud", "._hidden_.txt"))),
        A("a name that is just a slash", msg(None, document=fileobj("d", "ud", "/"))),
        A("a name that normalises to nothing", msg(None, document=fileobj("d", "ud", "***"))),
    ]


family("decode_attachments", "ProfileBot._save_attachments", "src/assistant_bridge/bot.py:889-945",
       f"The notes returned and, in order, the stub api's get_file / download_file (destination relative to the workspace) and "
       f"transcript requests. `datetime.now()` is pinned: the stamp is {STAMP} (the file names are inbox/<stamp>_<safe name>).",
       header={"stamp": STAMP, "max_download_bytes": bot_mod.MAX_DOWNLOAD_BYTES})(attachments_inputs)(run_attachments)


def run_prompt(inp: dict) -> dict:
    async def body(bot, events):
        with patched(bot_mod, datetime=FixedDatetime, TRANSCRIPT_POLL=0):
            if inp["transcripts"] is not None:
                answers = list(inp["transcripts"])

                def fake_request(ask, socket, timeout):
                    events.append(["transcript", ask])
                    return answers.pop(0)
                bot.tg_request = fake_request
            prompt = await bot._build_prompt(inp["msg"], inp["social"])
        return {"prompt": prompt, "events": events}
    return in_bot(copy.deepcopy(inp["ctx"]), body)


def Pm(note: str, m: dict, social: bool = False, c: dict | None = None, transcripts: list | None = None) -> dict:
    return {"note": note, "ctx": c or ctx(), "msg": m, "social": social, "transcripts": transcripts}


def prompt_inputs() -> list:
    link = {"type": "text_link", "offset": 0, "length": 4, "url": "https://hidden.example/x?a=1&b=2"}
    PROT = {"_protected": True}
    return [
        Pm("plain text", msg("hello")),
        Pm("text is stripped", msg("  hello \n")),
        Pm("empty text", msg("")),
        Pm("whitespace only", msg("  \n ")),
        Pm("no text at all", msg(None)),
        Pm("astral and RTL text", msg("\U0001F600 \u05e9\u05dc\u05d5\u05dd \u202e x")),
        Pm("caption only", msg(None, photo=photo(("a", "u", 5)), caption="a cat")),
        Pm("text wins over caption", msg("text", caption="caption")),
        Pm("empty text falls to the caption", msg("", caption="from caption")),
        Pm("a photo with a caption", msg(None, photo=photo(("a", "ua", 5)), caption="a cat")),
        Pm("a photo with no caption", msg(None, photo=photo(("a", "ua", 5)))),
        Pm("hidden links after the text", msg("link text here", entities=[link])),
        Pm("hidden links of text and caption, deduplicated", msg("a", caption="b", entities=[link], caption_entities=[link, {"type": "text_link", "url": "https://two.example"}])),
        Pm("no text but a hidden link", msg(None, entities=[link])),
        Pm("a forward: the note, then the text", msg("see this", forward_origin=fwd_user())),
        Pm("a forward from a channel with a link", msg("news", forward_origin={"type": "channel", "chat": {"title": "N", "username": "n_1"}, "message_id": 12, "date": DATE})),
        Pm("a forward with nothing we can read (a sticker) is dropped", msg(None, sticker=fileobj("s", "us"), forward_origin=fwd_user())),
        Pm("a forward with nothing but an empty text is dropped", msg("", forward_origin=fwd_user())),
        Pm("a forward with a hidden link", msg(None, entities=[link], forward_origin=fwd_user())),
        Pm("a forward with a photo", msg(None, photo=photo(("a", "ua", 5)), forward_origin=fwd_user())),
        Pm("a forward with a location", msg(None, location={"latitude": 1.0, "longitude": 2.0}, forward_origin=fwd_user())),
        Pm("a message with nothing readable and no forward", msg(None, sticker=fileobj("s", "us"))),
        Pm("a forward whose note crashes (a date beyond year 9999)", msg("x", forward_origin=fwd_user(date=253402300800))),
        Pm("withheld: a forward of the bot's own message", msg("anything", forward_origin=fwd_user(uid=BOT_ID))),
        Pm("withheld: a forward of a social text, and the caption", msg(None, caption=SOCIAL, forward_origin={"type": "hidden_user", "sender_user_name": "H"})),
        Pm("withheld forwards are shown in social mode", msg("anything", forward_origin=fwd_user(uid=BOT_ID)), social=True),
        Pm("withheld: a forward with an unknown origin", msg("hi", forward_origin={})),
        Pm("a reply is quoted", msg("yes", reply_to_message=reply("do you want tea?"))),
        Pm("a reply's text is stripped and cut at 1000 characters", msg("yes", reply_to_message=reply("  " + "w" * 1500))),
        Pm("a reply is cut by code points, not UTF-16 units", msg("yes", reply_to_message=reply("\U0001F600" * 1200))),
        Pm("a reply with a caption", msg("yes", reply_to_message=reply(None, caption="the caption"))),
        Pm("a reply with no text (a photo) adds no quote", msg("yes", reply_to_message=reply(None, photo=photo(("a", "u", 5))))),
        Pm("a reply to a topic's first message adds no quote", msg("yes", thread=7, reply_to_message=reply(None, forum_topic_created={"name": "T"}, caption="x"))),
        Pm("a reply to a forum-created message that has text adds no quote", msg("yes", thread=7, reply_to_message=reply("root text", forum_topic_created={"name": "T"}))),
        Pm("a reply to a social text: its words stay out", msg("what is it", reply_to_message=reply(SOCIAL, sender=BOT_ID))),
        Pm("a reply to a stored social message", msg("what is it", reply_to_message=reply("short text", mid=90, sender=BOT_ID))),
        Pm("a reply to a withheld forward", msg("what is it", reply_to_message=reply("x", forward_origin=fwd_user(uid=BOT_ID)))),
        Pm("a reply to a forward that is shown", msg("what is it", reply_to_message=reply("their words", forward_origin=fwd_user(uid=5)))),
        Pm("a reply to a social text, in social mode: quoted", msg("what is it", reply_to_message=reply(SOCIAL, sender=BOT_ID)), social=True),
        Pm("a reply of a message without text to a social message: no quote at all", msg("what is it", reply_to_message=reply(None, mid=90))),
        Pm("a reply with an empty object", msg("yes", reply_to_message={})),
        Pm("a reply with a document in a non-protected chat: its file is not fetched", msg("yes", reply_to_message=reply("t", document=fileobj("rd", "urd", "r.pdf", 5)))),
        Pm("a reply with a document in a protected chat: fetched", msg("yes", reply_to_message=reply("t", document=fileobj("rd", "urd", "r.pdf", 5)), **PROT)),
        Pm("a reply to the bot's own message in a protected chat: not fetched", msg("yes", reply_to_message=reply("t", sender=BOT_ID, document=fileobj("rd", "urd", "r.pdf", 5)), **PROT)),
        Pm("a reply to another own bot's file in a protected chat: not fetched", msg("yes", reply_to_message=reply("t", sender=OTHER_BOT, document=fileobj("rd", "urd", "r.pdf", 5)), **PROT)),
        Pm("a reply to a withheld forward with a file in a protected chat: not fetched", msg("yes", reply_to_message=reply("t", forward_origin=fwd_user(uid=BOT_ID), document=fileobj("rd", "urd", "r.pdf", 5)), **PROT)),
        Pm("a reply with a photo and a document, own file too, in a protected chat", msg(None, document=fileobj("d", "ud", "own.txt", 5), reply_to_message=reply(None, photo=photo(("rp", "urp", 5)), document=fileobj("rd", "urd", "r.pdf", 5)), **PROT)),
        Pm("a reply's file in social mode is not fetched", msg("yes", reply_to_message=reply("t", document=fileobj("rd", "urd", "r.pdf", 5)), **PROT), social=True),
        Pm("a reply sender without an id", msg("yes", reply_to_message=reply("t", sender=None, document=fileobj("rd", "urd", "r.pdf", 5)), **PROT)),
        Pm("_protected false does not fetch the reply's files", msg("yes", reply_to_message=reply("t", document=fileobj("rd", "urd", "r.pdf", 5)), _protected=False)),
        Pm("location with floats", msg(None, location={"latitude": 51.5, "longitude": -0.12})),
        Pm("location with an exponent", msg(None, location={"latitude": 1e-7, "longitude": 1.5e20})),
        Pm("location with integers", msg(None, location={"latitude": 10, "longitude": -3})),
        Pm("location with whole floats", msg(None, location={"latitude": 10.0, "longitude": -0.0})),
        Pm("location with long fractions", msg(None, location={"latitude": 0.1 + 0.2, "longitude": 60.169856})),
        Pm("location with extreme floats", msg(None, location={"latitude": 5e-324, "longitude": 1.7976931348623157e308})),
        Pm("location with 1e16 and 1e15", msg(None, location={"latitude": 1e16, "longitude": 1e15})),
        Pm("location with a big integer", msg(None, location={"latitude": 10 ** 30, "longitude": 12345678901234567890})),
        Pm("location with null", msg(None, location={"latitude": None, "longitude": 24.9})),
        Pm("location without fields", msg(None, location={"horizontal_accuracy": 10.5})),
        Pm("an empty location object is no location", msg(None, location={})),
        Pm("location with a string", msg(None, location={"latitude": "51.5", "longitude": "x"})),
        Pm("a venue carries a location too", msg(None, location={"latitude": 60.17, "longitude": 24.94}, venue={"location": {"latitude": 60.17, "longitude": 24.94}, "title": "Cafe", "address": "Street 1"})),
        Pm("a live location", msg(None, location={"latitude": 60.17, "longitude": 24.94, "live_period": 3600, "heading": 90})),
        Pm("contact with first and last name", msg(None, contact={"phone_number": "+358401234567", "first_name": "Anna", "last_name": "Virtanen"})),
        Pm("contact with a first name only", msg(None, contact={"phone_number": "+358401234567", "first_name": "Anna"})),
        Pm("contact with no names", msg(None, contact={"phone_number": "+358401234567"})),
        Pm("contact with empty names", msg(None, contact={"phone_number": "+1", "first_name": "", "last_name": ""})),
        Pm("contact with a last name only", msg(None, contact={"phone_number": "+1", "last_name": "Solo"})),
        Pm("contact without a phone", msg(None, contact={"first_name": "Anna"})),
        Pm("contact with a numeric phone", msg(None, contact={"phone_number": 358401234567, "first_name": "Anna"})),
        Pm("contact with a null phone", msg(None, contact={"phone_number": None, "first_name": "Anna"})),
        Pm("contact with non-ASCII names", msg(None, contact={"phone_number": "+1", "first_name": "Zo\u00eb \U0001F600", "last_name": "\u7530\u4e2d"})),
        Pm("contact with a vcard and a user id", msg(None, contact={"phone_number": "+1", "first_name": "A", "user_id": 5, "vcard": "BEGIN:VCARD\nEND:VCARD"})),
        Pm("an empty contact object is no contact", msg(None, contact={})),
        Pm("text, location, contact and a document, in order", msg("here", location={"latitude": 1.5, "longitude": 2.5}, contact={"phone_number": "1", "first_name": "A"}, document=fileobj("d", "ud", "a.txt", 5), entities=[link])),
        Pm("everything: forward, reply, text, links, location, contact, files", msg("all of it", forward_origin=fwd_user(), reply_to_message=reply("earlier"), entities=[link], location={"latitude": 1.5, "longitude": 2.5}, contact={"phone_number": "1", "first_name": "A"}, photo=photo(("a", "ua", 5)))),
        Pm("a file note: too large", msg("x", document=fileobj("d", "ud", "big.bin", 30_000_000))),
        Pm("a file note: download failed", msg("x", document=fileobj("d", "ud", "a.bin")), c=ctx(get_file_fails=["d"])),
        Pm("a voice message with a transcript", msg(None, voice=fileobj("v", "uv", None, 5, duration=3)), c=ctx(tg_socket="/run/tg.sock"), transcripts=[{"ok": True, "text": "words"}]),
        Pm("a GIF", msg(None, animation=fileobj("g", "ug", "a.gif.mp4", 5), document=fileobj("g", "ug", "a.gif.mp4", 5))),
        Pm("a GIF with a caption", msg(None, caption="funny", animation=fileobj("g", "ug", None, 5), document=fileobj("g", "ug", None, 5))),
        Pm("an album part (a photo with a caption)", msg(None, photo=photo(("a", "ua", 5)), caption="part one", media_group_id="G1")),
        Pm("an album part without a caption", msg(None, photo=photo(("b", "ub", 5)), media_group_id="G1")),
        Pm("a forwarded album part", msg(None, photo=photo(("b", "ub", 5)), media_group_id="G1", forward_origin=fwd_user())),
        Pm("a forward in a protected chat", msg("hello", forward_origin=fwd_user(), **PROT)),
        Pm("a quote with a dashboard key was scrubbed before it got here", msg("hi", reply_to_message=reply("your link: ?k=" + "x" * 43))),
    ]


family("decode_prompt", "ProfileBot._build_prompt", "src/assistant_bridge/bot.py:848-887",
       "The text Claude is given for one message (empty = nothing to say), and in order what the stub api was asked (get_file, "
       "download_file, transcript). The stamp is pinned as in decode_attachments. `social` is the conversation's social mode.",
       header={"stamp": STAMP})(prompt_inputs)(run_prompt)


# ------------------------------------------------------------------------------------------------------------- press

class Spy:
    def __init__(self, name: str, events: list):
        self.name, self.events = name, events

    async def handle_callback(self, cq):
        self.events.append(["handler", self.name, cq])


def run_press(inp: dict) -> dict:
    async def body(bot, events):
        for name in inp["installed"]:
            setattr(bot, {"info": "info_ui", "watch": "watch_ui", "approvals": "approvals", "permissions": "permissions"}[name], Spy(name, events))
        await bot.handle_callback(inp["cq"])
        return {"events": events}
    return in_bot(inp["ctx"], body)


def press_inputs() -> list:
    def cq(data, message: Any = "default", user: int = OWNER, **extra):
        q = {"id": "cb1", "from": {"id": user, "is_bot": False, "first_name": "Owner"}, "chat_instance": "ci", **extra}
        if data is not None:
            q["data"] = data
        if message == "null":
            q["message"] = None
        elif message == "default":
            q["message"] = {"message_id": 4000, "date": DATE, "chat": {"id": OWNER, "type": "private"}, "text": "buttons",
                            "from": {"id": BOT_ID, "is_bot": True, "first_name": "Ampi", "username": USERNAME}}
        elif message is not None:
            q["message"] = message
        return q
    ALL = ["info", "watch", "approvals", "permissions"]
    out = []
    for prefix, name in (("ap:7:n0nce:y", "approvals"), ("pm:3:ab:y", "permissions"), ("pi:abc", "info"), ("wt:def", "watch")):
        out.append({"note": f"{prefix[:2]} with its handler installed", "ctx": ctx(), "installed": ALL, "cq": cq(prefix)})
        out.append({"note": f"{prefix[:2]} press without `message` reaches its handler (which refuses it)", "ctx": ctx(), "installed": ALL, "cq": cq(prefix, None)})
        out.append({"note": f"{prefix[:2]} with the handler not installed: only the spinner stops", "ctx": ctx(),
                    "installed": [n for n in ALL if n != name], "cq": cq(prefix)})
    out += [
        {"note": "unknown prefix", "ctx": ctx(), "installed": ALL, "cq": cq("zz:1")},
        {"note": "no data", "ctx": ctx(), "installed": ALL, "cq": cq(None)},
        {"note": "null data", "ctx": ctx(), "installed": ALL, "cq": {**cq(None), "data": None}},
        {"note": "empty data", "ctx": ctx(), "installed": ALL, "cq": cq("")},
        {"note": "a press with no id (the spinner stop is skipped)", "ctx": ctx(), "installed": [], "cq": {"data": "zz", "from": {"id": OWNER}}},
        {"note": "prefix match is case sensitive", "ctx": ctx(), "installed": ALL, "cq": cq("AP:1:a:y")},
        {"note": "pi: takes precedence over the others (order of the checks)", "ctx": ctx(), "installed": ALL, "cq": cq("pi:wt:ap:pm:")},
        {"note": "a stranger's press is still dispatched (the handler refuses it)", "ctx": ctx(), "installed": ALL, "cq": cq("ap:7:n:y", user=222)},
        {"note": "a press whose message is null", "ctx": ctx(), "installed": ALL, "cq": cq("ap:7:n:y", message="null")},
        {"note": "a press on an edited message", "ctx": ctx(), "installed": ALL, "cq": cq("ap:7:n:y", message={"message_id": 4000, "edit_date": DATE + 5,
                                                                                                        "chat": {"id": OWNER, "type": "private"}, "text": "t"})},
        {"note": "an inline-mode press has inline_message_id and no message", "ctx": ctx(), "installed": ALL,
         "cq": {"id": "cb2", "from": {"id": OWNER}, "inline_message_id": "abc", "data": "ap:7:n:y", "chat_instance": "ci"}},
    ]
    return out


family("decode_press", "ProfileBot.handle_callback", "src/assistant_bridge/bot.py:679-693",
       "Which handler a callback press reaches (the installed ones are spies), or that only answerCallbackQuery(id, None) is "
       "called. A press without `message` is dispatched like any other: each handler's refusal is a contract test.")(press_inputs)(run_press)


# ------------------------------------------------------------------------------------------------------------- quiet

def run_quiet(inp: dict) -> dict:
    async def body(bot, events):
        if inp["approvals_running"] is not None:
            bot.approvals = SimpleNamespace(running=set(inp["approvals_running"]))
        q = inp["quiet"]
        if q is not None:
            async def check():
                return q["check"]
            bot.device_quiet = SimpleNamespace(check=check, configured=q["configured"])
        update = inp["update"]
        already = await bot._already_running(update)
        typed = None if already else await bot._typed_on_ampis_phone(update)
        return {"already_running": already, "typed_on_phone": typed, "held": bool(already or typed), "events": events}
    return in_bot(inp["ctx"], body)


def quiet_inputs() -> list:
    def press(data, user=OWNER, message=True):
        q = {"id": "cb9", "from": {"id": user, "first_name": "Owner"}, "data": data, "chat_instance": "ci"}
        if message:
            q["message"] = {"message_id": 4000, "chat": {"id": OWNER, "type": "private"}, "text": "t"}
        return {"update_id": 5, "callback_query": q}

    def say(text, user=OWNER, **extra):
        return {"update_id": 6, "message": msg(text, user=user, **extra)}

    DEV = lambda since, last, configured=True: {"configured": configured, "check": {"since": since, "last": last}}  # noqa: E731
    cases: list[dict] = []

    def Q(note, update, quiet=None, running=None, c=None):
        cases.append({"note": note, "ctx": c or ctx(), "approvals_running": running, "quiet": quiet, "update": update})

    # --- _already_running
    Q("approval being carried out: answered, held", press("ap:7:n0nce:y"), None, [7])
    Q("approval of another id is not running", press("ap:8:n0nce:y"), None, [7])
    Q("a second tap on the high-risk choice", press("ap:7:n0nce:xgo"), None, [7])
    Q("not an ap: press", press("pm:7:n0nce:y"), None, [7])
    Q("ap: data that does not fit the pattern (too many parts)", press("ap:7:a:b:y"), None, [7])
    Q("ap: data with a non-word nonce", press("ap:7:no-nce:y"), None, [7])
    Q("ap: data with a Unicode digit id", press("ap:\u0667:n:y"), None, [7])
    Q("ap: data with a Unicode word nonce", press("ap:7:n\u00e9:y"), None, [7])
    Q("ap: data with a trailing newline (fullmatch)", press("ap:7:n0nce:y\n"), None, [7])
    Q("ap: press without a relay at all", press("ap:7:n0nce:y"), None, None)
    Q("ap: press with an empty set", press("ap:7:n0nce:y"), None, [])
    Q("ap: press without data", {"update_id": 5, "callback_query": {"id": "c", "from": {"id": OWNER}}}, None, [7])
    Q("ap: press with null data", {"update_id": 5, "callback_query": {"id": "c", "from": {"id": OWNER}, "data": None}}, None, [7])
    Q("ap: press without a message", press("ap:7:n0nce:y", message=False), None, [7])
    Q("a message update is never 'already running'", say("ap:7:n0nce:y"), None, [7])
    Q("a stranger's tap on a running request is answered too", press("ap:7:n0nce:y", user=222), None, [7])
    Q("an update with neither message nor press", {"update_id": 5}, None, [7])
    # --- _typed_on_ampis_phone: no phone configured -> not asked
    Q("no device_quiet: never held", say("hello"))
    Q("stranger is never held", say("hi", user=222), DEV(1.0, 1.0))
    Q("the owner's text while the tools cannot be asked and a phone is set up", say("hello"), {"configured": True, "check": None})
    Q("the owner's text while the tools cannot be asked and no phone is set up", say("hello"), {"configured": False, "check": None})
    Q("/cancel is never held", say("/cancel"), {"configured": True, "check": None})
    Q("/cancel@bot is never held", say("/cancel@test_bot"), {"configured": True, "check": None})
    Q("/cancel@bot with spaces around is never held", say("  /cancel@test_bot  "), {"configured": True, "check": None})
    Q("/cancel with arguments is held (the pattern is a full match)", say("/cancel now"), {"configured": True, "check": None})
    Q("/cancel in the caption is not the exemption", {"update_id": 6, "message": msg(None, photo=photo(("a", "u", 5)), caption="/cancel")}, {"configured": True, "check": None})
    Q("a rejecting tap is never held", press("ap:7:n0nce:n"), {"configured": True, "check": None})
    Q("a 'reject' choice tap is never held", press("ap:7:n0nce:xreject"), {"configured": True, "check": None})
    Q("an approving tap is held while the tools cannot be asked", press("ap:7:n0nce:y"), {"configured": True, "check": None})
    Q("an 'always' tap is held too", press("ap:7:n0nce:a"), {"configured": True, "check": None})
    Q("a pm: tap is held (only ap: reject is let through)", press("pm:7:n0nce:n"), {"configured": True, "check": None})
    Q("a wt: tap is held", press("wt:abc"), {"configured": True, "check": None})
    Q("the tap's answer is cut to 190 characters", press("pi:x"), {"configured": True, "check": None})
    Q("a tap with no data is held", {"update_id": 5, "callback_query": {"id": "c", "from": {"id": OWNER}}}, {"configured": True, "check": None})
    Q("a press without a message is held and answered", press("ap:7:n0nce:y", message=False), {"configured": True, "check": None})
    # --- with an answer from the tools
    Q("an action on the phone 3 s ago holds a text", say("hello"), DEV(3.0, DATE - 3.0))
    Q("an action 3.7 s ago: the wait shown is 17 s", say("hello"), DEV(3.7, None))
    Q("exactly 20 s ago is no longer quiet", say("hello"), DEV(20.0, None))
    Q("19.999 s ago holds", say("hello"), DEV(19.999, None))
    Q("since 0", say("hello"), DEV(0.0, None))
    Q("since is null and the text is old", say("hello"), DEV(None, None))
    Q("since is null and last is null", say("hello"), DEV(None, None, False))
    Q("sent within 5 s before the last action", say("hello"), DEV(500.0, float(DATE + 4)))
    Q("sent 6 s before the last action is let through", say("hello"), DEV(500.0, float(DATE + 6)))
    Q("sent exactly 5 s before the last action", say("hello"), DEV(500.0, float(DATE + 5)))
    Q("sent at the last action", say("hello"), DEV(500.0, float(DATE)))
    Q("sent within 20 s after the last action", say("hello"), DEV(500.0, float(DATE - 10)))
    Q("sent exactly 20 s after the last action", say("hello"), DEV(500.0, float(DATE - 20)))
    Q("sent 21 s after the last action", say("hello"), DEV(500.0, float(DATE - 21)))
    Q("a message with no date is not held by the clock", {"update_id": 6, "message": {k: v for k, v in msg("hello").items() if k != "date"}}, DEV(500.0, float(DATE)))
    Q("a message with a float date is not held by the clock", {"update_id": 6, "message": msg("hello", date=float(DATE))}, DEV(500.0, float(DATE)))
    Q("a message with a boolean date counts as the integer 1", {"update_id": 6, "message": msg("hello", date=True)}, DEV(500.0, 1.0))
    Q("a tap is not held by the clock", press("pi:x"), DEV(500.0, float(DATE)))
    Q("a tap is held by 'since'", press("pi:x"), DEV(3.0, float(DATE)))
    Q("is_from_offline with a phone set up", say("hello", is_from_offline=True), DEV(500.0, None))
    Q("is_from_offline with no phone set up", say("hello", is_from_offline=True), DEV(500.0, None, False))
    Q("is_from_offline false", say("hello", is_from_offline=False), DEV(500.0, None))
    Q("is_from_offline on a tap does not matter", press("pi:x"), DEV(500.0, None))
    Q("quiet and /cancel: never held, even when since is small", say("/cancel"), DEV(0.0, float(DATE)))
    Q("quiet and a rejecting tap: never held", press("ap:7:n0nce:n"), DEV(0.0, float(DATE)))
    Q("quiet: a message in a group is answered in the group", {"update_id": 6, "message": gmsg("hello", thread=4)}, DEV(2.0, None))
    Q("quiet: a message in a reply thread is answered in that thread (the raw thread id)", {"update_id": 6, "message": msg("hello", thread=9, topic=False)}, DEV(2.0, None))
    Q("quiet: a message in a topic", {"update_id": 6, "message": msg("hello", thread=9)}, DEV(2.0, None))
    Q("quiet: thread id 0", {"update_id": 6, "message": msg("hello", thread=0)}, DEV(2.0, None))
    Q("quiet: a message with no chat answers to chat null", {"update_id": 6, "message": {"from": {"id": OWNER}, "text": "x", "date": DATE}}, DEV(2.0, None))
    Q("quiet: a message with no text (a photo)", {"update_id": 6, "message": msg(None, photo=photo(("a", "u", 5)))}, DEV(2.0, None))
    Q("quiet: a message with no `from` is not the owner", {"update_id": 6, "message": msg("hello", user=None)}, DEV(2.0, None))
    Q("a callback from a stranger is not held", press("ap:7:n:y", user=222), DEV(2.0, None))
    Q("an update with neither message nor press", {"update_id": 5}, DEV(2.0, None))
    Q("the owner's second id", say("hello", user=43), DEV(2.0, None), c=ctx(owner_ids=[OWNER, 43]))
    Q("a running request and a quiet phone: the running answer wins", press("ap:7:n0nce:y"), DEV(2.0, None), [7])
    return cases


family("decode_quiet", "ProfileBot._already_running, ProfileBot._typed_on_ampis_phone", "src/assistant_bridge/bot.py:249-303",
       "The two filters the poll loop runs on every update, in its order (`already_running or typed_on_phone`; the second is not "
       "evaluated, null, when the first holds). `events` are the stub api's answerCallbackQuery / sendMessage calls (the note "
       "for a held message goes to the message's chat and its raw message_thread_id or 0). The device tools are a stub "
       "returning `check`.", header={"device_quiet_seconds": bot_mod.DEVICE_QUIET})(quiet_inputs)(run_quiet)


# ----------------------------------------------------------------------------------------------------------- others

def safe_name_inputs() -> list:
    names = [
        "report.pdf", "My Report (final).pdf", "../../etc/passwd", "/abs/path/x.txt", "a/b/c.txt", "dir/", "/", "", ".", "..", "...",
        "._x_.", "__init__.py", "   ", " a ", "a b", "a\tb", "a\nb", "a\u0000b", "***", "x" * 99 + "y" * 5, "x" * 100, "x" * 101, "\u00e9" * 150,
        "\U0001F600.png", "\U0001F600" * 120, "Zo\u00eb.txt", "\u7530\u4e2d.txt", "\u05e9\u05dc\u05d5\u05dd.txt", "caf\u00e9\u0301.txt",
        "a\u202eb.txt", "a\u200bb", "C:\\Users\\a\\x.txt", "..\\..\\x.txt", "a..b", "-.-", ".hidden", "name.", ".name.", "_", "_a_",
        "a-b_c.d", "a+b=c.txt", "\u0660\u0661.txt", "\u00aa\u00b2.txt", "\u2160.txt", "a\u3000b", "\u00b5.txt", "x\u0301" * 60, "\u0130stanbul.txt",
        "tab\t\u00a0nbsp", "file.tar.gz", "FILE.TXT", "a%20b.txt", "a:b.txt", "a;b.txt", "a'b\".txt", "~/x", "$HOME.txt", "\ufe0f.txt", "\u0e01\u0e32.txt",
        "\u1100\u1161.txt", "\u2603.txt", "\U00010000.txt", "\U0001d7ce.txt", "a\u2028b", "a\x85b", "\x7f.txt",
    ]
    return [{"name": n} for n in names]


family("decode_safe_name", "bot._safe_name", "src/assistant_bridge/bot.py:1328-1330",
       "The file name an attachment is saved under (after inbox/<stamp>_): the last path component, runs of characters outside "
       "`[\\w.-]` (Unicode `\\w`) become `_`, leading and trailing dots and underscores go, at most 100 code points, `file` if nothing is left.")(safe_name_inputs)(
    lambda inp: bot_mod._safe_name(inp["name"]))


def message_time_inputs() -> list:
    dates: list[Any] = [DATE, 0, 1, -1, -86400, 86399, 1_000_000_000, 4_102_444_800, 253402300799, 253402300800, 10 ** 12, 10 ** 20,
                        -62135596800, -62135596801, 1700000000.0, 1700000000.5, "1700000000", None, True, False, [], {}, "", -(10 ** 12)]
    out = [{"msg": {"date": d}} for d in dates]
    out.append({"msg": {}})
    out.append({"msg": {"text": "x"}})
    return out


def run_message_time(inp: dict) -> Any:
    when = chatlog.message_time(inp["msg"])
    return None if when is None else when.isoformat()


family("decode_message_time", "chatlog.message_time", "src/assistant_bridge/chatlog.py:42-44",
       "The time of a message for the chat log: UTC ISO text, or null when `date` is not an integer (a boolean is an integer; "
       "dates outside the supported range raise).")(message_time_inputs)(run_message_time)


def join_inputs() -> list:
    return [{"items": i} for i in ([], ["one"], ["a", "b"], ["a", "b", "c"], ["", ""], ["\U0001F600", "x\ny"], ["only"] * 10)]


family("decode_join_items", "bot._join_items", "src/assistant_bridge/bot.py:1282-1285",
       "How the prompts of the messages of one batch are joined (a single prompt is left as it is).")(join_inputs)(
    lambda inp: bot_mod._join_items(inp["items"]))
