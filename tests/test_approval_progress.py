"""The "⏳ working on it" message of a long approved request (the contract tests cover the usual timeline)."""

import asyncio

from test_bot import OWNER, setup  # noqa: F401 (setup is a fixture)
from test_watchers import ButtonAPI, callback

from assistant_bridge.approvals import ApprovalRelay, progress_text


class ProgressAPI(ButtonAPI):
    def __init__(self, send_takes: float = 0.0):
        super().__init__()
        self.send_takes = send_takes
        self.deleted: list[tuple[int, int]] = []

    async def send_message(self, chat_id, text, thread_id=None, parse_mode=None):
        await asyncio.sleep(self.send_takes)
        await super().send_message(chat_id, text, thread_id, parse_mode)
        return {"message_id": 900 + len(self.sent)}

    async def delete_message(self, chat_id, message_id):
        self.deleted.append((chat_id, message_id))


def decide_after(seconds: float):
    async def ask(path, payload, timeout=300):
        await asyncio.sleep(seconds)
        return {"ok": True, "status": "done", "text": "Ordered."}
    return ask


def relay_for(bot, ask, after=0.05):
    relay = ApprovalRelay(bot, "sock", ask)
    relay.progress_after = after
    return relay


def test_a_result_that_comes_while_the_progress_message_is_being_sent_still_deletes_it(setup):
    # The decision ends 0.05 s into a 0.2 s send: the send is let finish, and then the message is deleted.
    bot, api, _, _ = setup(api=ProgressAPI(send_takes=0.2))
    asyncio.run(relay_for(bot, decide_after(0.1)).handle_callback(callback()))
    progress = [m for m in api.sent if m["text"] == progress_text(5)]
    assert len(progress) == 1
    assert api.deleted == [(OWNER, 901)]
    assert api.edits and api.sent[-1]["text"] == "✅ Done (request #5)\nOrdered."  # (the outcome, as was promised)


def test_a_quick_result_sends_no_progress_message(setup):
    bot, api, _, _ = setup(api=ProgressAPI())
    asyncio.run(relay_for(bot, decide_after(0.0), after=0.5).handle_callback(callback()))
    assert api.sent == [] and api.deleted == [] and len(api.edits) == 1


def test_a_reject_never_gets_a_progress_message(setup):
    bot, api, _, _ = setup(api=ProgressAPI())
    asyncio.run(relay_for(bot, decide_after(0.2)).handle_callback(callback(data="ap:5:abcdef0123456789:n")))
    assert api.sent == [] and api.deleted == []
