import asyncio
import json
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS

import pytest

from tg_reader import client
from tg_reader.reader import Reader, format_message, parse_when

T0 = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)
ANNA = NS(id=11, first_name="Anna", last_name="K", username="anna_k", bot=False)
CLIP = NS(id=9876543210, title="Clipboard", username=None)
NEWS = NS(id=300, title="News Channel", username="newsch")
CLIP2 = NS(id=400, title="Clipboard old", username=None)


def dialog(entity, name, *, is_user=False, is_group=False, is_channel=False, unread=0, days=0):
    return NS(entity=entity, name=name, id=-1000000000000 - entity.id if not is_user else entity.id,
              is_user=is_user, is_group=is_group, is_channel=is_channel, unread_count=unread,
              date=T0 + timedelta(days=days))


def message(i, text="", minutes=0, sender=ANNA, **extra):
    base = dict(id=i, date=T0 + timedelta(minutes=minutes), message=text, sender=sender, out=False,
                action=None, media=None, forward=None, reply_to_msg_id=None, entities=None, chat=CLIP)
    base.update(extra)
    return NS(**base)


class FakeClient:
    def __init__(self, dialogs, messages):
        self.dialogs = dialogs
        self.messages = messages  # entity id -> list oldest first
        self.calls = []

    async def iter_dialogs(self, limit=None):
        for d in self.dialogs[:limit]:
            yield d

    def __getattr__(self, name):
        # Read-only by construction: any other Telethon method (send_message, delete_messages,
        # send_read_acknowledge, ...) fails the test.
        raise AssertionError(f"the reader must not call client.{name}")

    async def iter_messages(self, entity, limit=None, offset_date=None, search=None, min_id=0, offset_id=0,
                            reverse=False):
        self.calls.append(dict(entity=entity, limit=limit, offset_date=offset_date, search=search))
        pool = [m for msgs in self.messages.values() for m in msgs] if entity is None else \
            list(self.messages.get(getattr(entity, "id", entity), []))
        count = 0
        for m in sorted(pool, key=lambda m: m.date, reverse=not reverse):  # newest first, like Telegram
            if m.id <= min_id or (offset_id and m.id >= offset_id):
                continue
            if offset_date and m.date >= offset_date:
                continue
            if search and search.lower() not in (m.message or "").lower():
                continue
            if limit is not None and count >= limit:
                return
            count += 1
            yield m


@pytest.fixture
def reader():
    dialogs = [
        dialog(CLIP, "Clipboard", is_group=True, is_channel=True, unread=3, days=5),
        dialog(ANNA, "Anna K", is_user=True, days=4),
        dialog(NEWS, "News Channel", is_channel=True, days=3),
        dialog(CLIP2, "Clipboard old", is_group=True, days=1),
    ]
    msgs = {CLIP.id: [message(i, f"item {i}", minutes=i * 60) for i in range(1, 6)],
            ANNA.id: [message(50, "the flat is ready", minutes=10), message(51, "ok", minutes=20, out=True)]}
    return Reader(FakeClient(dialogs, msgs))


def run(coro):
    return asyncio.run(coro)


def test_chats_lists_kinds_and_filters(reader):
    text = run(reader.chats())
    assert "- Clipboard · group · id" in text and "3 unread" in text
    assert "Anna K · person · id 11 · @anna_k" in text
    assert "News Channel · channel" in text
    assert run(reader.chats(query="news")).count("\n") == 0


def test_resolve_by_exact_name_beats_partial(reader):
    entity, name, peer_id = run(reader.resolve("clipboard"))
    assert entity is CLIP and peer_id == -1009876543210


def test_resolve_ambiguous_lists_ids(reader):
    res = run(reader.handle({"cmd": "history", "chat": "clip"}))
    assert not res["ok"] and "2 chats match" in res["error"] and "Clipboard old" in res["error"]


def test_resolve_by_id_and_username(reader):
    assert run(reader.resolve("11"))[0] is ANNA
    assert run(reader.resolve("@newsch"))[0] is NEWS
    assert run(reader.resolve("me"))[0] == "me"
    assert run(reader.resolve("-1009876543210"))[0] is CLIP
    for bad in ("@", "@x", "9876543210"):  # empty/short usernames, unmarked channel id
        assert not run(reader.handle({"cmd": "history", "chat": bad}))["ok"]


def test_history_newest_n_printed_oldest_first(reader):
    text = run(reader.history("Clipboard", limit=3))
    assert text.index("item 3") < text.index("item 4") < text.index("item 5")
    assert "item 2" not in text
    assert "limit 3 reached" in text
    assert text.startswith("# Clipboard — 3 messages, 2026-11-01 15:00 to 2026-11-01 17:00 UTC")


def test_history_range_and_search(reader):
    text = run(reader.history("Clipboard", since="2026-11-01T14:00", until="2026-11-01T16:30"))
    assert [n for n in range(1, 6) if f"item {n}" in text] == [2, 3, 4]
    assert "limit" not in text
    text = run(reader.history("Anna", search="flat"))
    assert "the flat is ready" in text and "ok" not in text.split("\n", 1)[1]


def test_until_bare_date_includes_that_day():
    assert parse_when("2026-11-01", end_of_day=True) == datetime(2026, 11, 2, tzinfo=timezone.utc)
    with pytest.raises(Exception):
        parse_when("yesterday")


def test_global_search_names_chat(reader):
    text = run(reader.search("flat"))
    assert "· Anna K (#50) in Clipboard" in text


def test_format_message_details():
    m = message(7, "see this", out=True, reply_to_msg_id=5,
                forward=NS(chat=NS(title="Tech news"), sender=None),
                entities=[NS(url="https://example.com/a")], photo=True)
    text = format_message(m)
    assert text.splitlines()[0] == "### 2026-11-01 12:00 UTC · Me (#7)"
    assert "(forwarded from Tech news; reply to #5)" in text
    assert "[photo]" in text and "[links: https://example.com/a]" in text


def test_errors_are_returned_not_raised(reader):
    class Boom(Exception):
        pass

    async def broken(*a, **k):
        raise Boom("flood wait 30s")
        yield  # pragma: no cover

    reader.client.iter_messages = broken
    res = run(reader.handle({"cmd": "history", "chat": "Anna"}))
    assert res == {"ok": False, "error": "Boom: flood wait 30s"}
    assert run(reader.handle({"cmd": "send", "chat": "Anna"}))["ok"] is False


def test_client_saves_long_output(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert client.deliver("short", None, "x") == "short"
    long = "# Clipboard — 900 messages\n" + "x" * 30_000
    out = client.deliver(long, None, "Clipboard", now=T0)
    saved = tmp_path / "telegram" / "20261101-120000-clipboard.md"
    assert saved.read_text(encoding="utf-8").startswith("# Clipboard")
    assert "Saved" in out and "telegram" in out


@pytest.mark.skipif(sys.platform == "win32", reason="Unix sockets")
def test_socket_round_trip(reader, tmp_path):
    from tg_reader.server import serve_socket

    path = str(tmp_path / "s.sock")

    async def go():
        server = await serve_socket(reader, path)
        async with server:
            return await asyncio.to_thread(client.request, {"cmd": "history", "chat": "Anna"}, path, 5)

    res = run(go())
    assert res["ok"] and "the flat is ready" in res["text"]


def test_client_reports_missing_daemon(tmp_path):
    if sys.platform == "win32":
        pytest.skip("Unix sockets")
    res = client.request({"cmd": "chats"}, str(tmp_path / "none.sock"))
    assert res["ok"] is False and "isn't running" in res["error"]


def test_bridge_prompt_mentions_skill_when_installed(tmp_path):
    from assistant_bridge.bot import TELEGRAM_SKILL, _conversations_prompt

    profile = NS(workspace=tmp_path, groups=(), watchers=())
    assert "Telegram doesn't let you fetch" in _conversations_prompt(profile)
    (tmp_path / TELEGRAM_SKILL).parent.mkdir(parents=True)
    (tmp_path / TELEGRAM_SKILL).write_text("x")
    assert "telegram skill" in _conversations_prompt(profile)


def test_json_payload_shape():
    args = client.build_parser().parse_args(["history", "Clipboard", "-n", "5"])
    payload = {k: v for k, v in vars(args).items() if k != "out" and v is not None}
    assert json.loads(json.dumps(payload)) == {"cmd": "history", "chat": "Clipboard", "limit": 5}


def test_since_reports_only_newer_messages(reader):
    base = run(reader.handle({"cmd": "since", "chat": "Clipboard"}))
    assert base == {"ok": True, "text": "", "count": 0, "last_id": 5, "chat": "Clipboard",
                    "peer_id": -1009876543210, "more": False}
    new = run(reader.handle({"cmd": "since", "chat": -1009876543210, "after_id": 3}))
    assert new["count"] == 2 and new["last_id"] == 5 and not new["more"]
    assert new["text"].index("item 4") < new["text"].index("item 5") and "item 3" not in new["text"]


def test_since_in_a_burst_takes_the_oldest_first_and_loses_nothing(reader):
    out = run(reader.since("Clipboard", after_id=0, limit=2))
    assert out["more"] and out["last_id"] == 2 and "item 1" in out["text"] and "item 3" not in out["text"]
    out = run(reader.since("Clipboard", after_id=out["last_id"], limit=2))
    assert out["last_id"] == 4 and "item 3" in out["text"]


def test_paging_hint_uses_message_ids(reader):
    text = run(reader.history("Clipboard", limit=2))
    assert "--before-id 4" in text
    older = run(reader.history("Clipboard", limit=2, before_id=4))
    assert "item 2" in older and "item 3" in older and "item 4" not in older


def test_requests_are_rate_limited_and_flood_waits_respected(reader):
    now = [1000.0]
    reader.clock = lambda: now[0]
    for _ in range(20):
        assert run(reader.handle({"cmd": "chats"}))["ok"]
    res = run(reader.handle({"cmd": "chats"}))
    assert not res["ok"] and "too many" in res["error"]
    now[0] += 61

    class FloodWait(Exception):
        seconds = 120

    async def flood(*a, **k):
        raise FloodWait("wait")
        yield  # pragma: no cover

    reader.client.iter_messages = flood
    assert not run(reader.handle({"cmd": "history", "chat": "Anna"}))["ok"]
    res = run(reader.handle({"cmd": "chats"}))
    assert not res["ok"] and "slow down" in res["error"]


def test_dialogs_are_cached(reader):
    calls = []
    original = reader.client.iter_dialogs

    def counting(limit=None):
        calls.append(limit)
        return original(limit)

    reader.client.iter_dialogs = counting
    run(reader.handle({"cmd": "chats"}))
    run(reader.handle({"cmd": "history", "chat": "Anna"}))
    assert len(calls) == 1


@pytest.mark.parametrize("bad", [
    {"cmd": "history", "chat": 5}, {"cmd": "history", "chat": "Anna", "search": {"x": 1}},
    {"cmd": "since", "chat": "Anna", "after_id": -1}, {"cmd": "since", "chat": "Anna", "after_id": "5"},
    {"cmd": "history", "chat": "Anna", "before_id": True}, {"cmd": "chats", "limit": "lots"},
])
def test_bad_field_types_are_errors(reader, bad):
    assert run(reader.handle(bad))["ok"] is False


@pytest.mark.parametrize("out", ["../x.md", "/home/assistant/.ssh/authorized_keys", "~/.bashrc", "sub/x.md", ".hidden"])
def test_client_never_writes_outside_its_folder(tmp_path, monkeypatch, out):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(SystemExit):
        client.deliver("x", out, "x")
    assert client.deliver("x", "notes.md", "x").endswith("read it with the Read tool.")
    assert (tmp_path / "telegram" / "notes.md").is_file()


def test_login_code_chat_is_never_readable():
    service = NS(id=777000, first_name="Telegram", last_name=None, username=None, bot=False)
    d = dialog(service, "Telegram", is_user=True)
    code = message(1, "Login code: 12345", chat=None, sender=service)
    code.chat_id = 777000
    r = Reader(FakeClient([d], {777000: [code]}))
    assert "Telegram" not in run(r.chats())
    assert not run(r.handle({"cmd": "history", "chat": "Telegram"}))["ok"]
    assert not run(r.handle({"cmd": "history", "chat": "777000"}))["ok"]
    assert "12345" not in run(r.search("Login code"))


AMPI_BOT = NS(id=777, first_name="Ampi", last_name=None, username="ampi_bot", bot=True)


def _voice_reader(msgs, got):
    d = dialog(AMPI_BOT, "Ampi", is_user=True)
    asked = []

    async def transcribe(entity, msg_id):
        asked.append((entity, msg_id))
        return got

    r = Reader(FakeClient([d], {AMPI_BOT.id: msgs}), transcribe=transcribe)
    r.wall = lambda: T0.timestamp() + 60
    r.set_own_bots([AMPI_BOT.id], social=True)  # Ampi's own chat is off limits for reading
    return r, asked


def voice_msg(i, *, out=True, seconds=4, **extra):
    return message(i, minutes=0, out=out, voice=NS(), file=NS(duration=seconds), **extra)


def test_voice_transcribes_the_owners_own_voice_even_in_ampis_chat():
    r, asked = _voice_reader([message(1, "hi"), voice_msg(2)], NS(pending=False, text="buy milk", trial_remains_num=None))
    got = run(r.handle({"cmd": "voice", "chat": 777, "date": int(T0.timestamp()), "duration": 4}))
    assert got == {"ok": True, "pending": False, "text": "buy milk"}
    assert asked == [(AMPI_BOT, 2)]
    assert not run(r.handle({"cmd": "history", "chat": "777"}))["ok"]  # reading that chat stays refused


def test_voice_reports_pending_and_free_tries_left():
    r, _ = _voice_reader([voice_msg(2)], NS(pending=True, text="", trial_remains_num=1))
    got = run(r.handle({"cmd": "voice", "chat": 777, "date": int(T0.timestamp()), "duration": 4}))
    assert got == {"ok": True, "pending": True, "text": "", "trial_left": 1}


@pytest.mark.parametrize("msg", [
    voice_msg(2, out=False),                                     # someone else's voice
    voice_msg(2, forward=NS(sender_id=11, chat_id=None)),        # forwarded by the owner
    voice_msg(2, seconds=30),                                    # another length
    message(2, "text only", out=True),                           # no voice
])
def test_voice_only_for_the_owners_own_matching_voice(msg):
    r, asked = _voice_reader([msg], NS(pending=False, text="x"))
    got = run(r.handle({"cmd": "voice", "chat": 777, "date": int(T0.timestamp()), "duration": 4}))
    assert not got["ok"] and asked == []


def test_voice_refuses_old_messages_and_denied_chats():
    r, asked = _voice_reader([voice_msg(2)], NS(pending=False, text="x"))
    old = run(r.handle({"cmd": "voice", "chat": 777, "date": int(T0.timestamp()) - 10 * 86400, "duration": 4}))
    assert "recent" in old["error"]
    assert not run(r.handle({"cmd": "voice", "chat": 777000, "date": int(T0.timestamp()), "duration": 4}))["ok"]
    assert asked == []
