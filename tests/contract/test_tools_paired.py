"""The real bridge and the real daemon together (R5): the one place where the two ports' contracts meet.

Owner message in the fake Telegram -> the bridge starts a claude run (fake_claude in script mode) and registers its pid
with the daemon (`runs.register`, from the bridge's own pid, which the fake systemctl names as the trusted unit's
MainPID) -> the run's script asks the daemon for something that needs approval; the daemon finds the run's origin through
/proc -> the bridge's relay polls `approvals.pending` and sends Approve/Reject buttons to the owner (fake Telegram) -> the
owner's tap -> `approvals.decide` -> the run, which has been polling `approvals.status`, gets the outcome, and the bridge
edits the request message.

Only waits on conditions (a call arrived, a log line appeared); the relay polls every 3 s, so each case takes a few seconds.
"""

from __future__ import annotations

import json

import pytest
from contract.tools_util import UNIT, start_daemon

TOKEN = "123456:fake-token"
OWNER = 111
LINK_TEXT = "https://www.google.com/maps/search/?api=1&query=Eiffel+Tower%2C+Paris"

WAITER = """
import json, socket, sys, time
path, approval_id = sys.argv[1], int(sys.argv[2])
deadline = time.monotonic() + 45
while True:
    with socket.socket(socket.AF_UNIX) as s:
        s.connect(path)
        s.sendall(json.dumps({"cmd": "approvals.status", "id": approval_id}).encode() + b"\\n")
        raw = b""
        while part := s.recv(65536):
            raw += part
    reply = json.loads(raw)
    # ("approved" is a moment, between the tap and the work being done; `request --wait` waits through it too)
    if reply.get("status") not in ("pending", "approved") or time.monotonic() > deadline:
        print(json.dumps(reply))
        break
    time.sleep(0.1)
"""


@pytest.fixture
def paired(ct, targets, tg):
    """Daemon, then bridge (telegram_api = the fake, the daemon's socket, approvals on), then the fake systemctl map."""
    daemon = start_daemon(ct, targets, 'require_approval = ["maps.link"]\n')
    waiter = ct.root / "waiter.py"
    waiter.write_text(WAITER)
    script = ct.root / "script.json"
    script.write_text(json.dumps([
        {"socket": str(daemon.sock),
         "send": {"cmd": "run", "ops": [{"op": "maps.link", "args": {"query": "Eiffel Tower, Paris"}}], "reason": "map for the owner"}},
        {"run": [__import__("sys").executable, str(waiter), str(daemon.sock), "1"], "timeout": 60},
    ]))
    config = ct.root / "bridge.toml"
    config.write_text(
        f"claude_command = {json.dumps(ct.fake_claude)}\n"
        f'db_path = "data/bridge.sqlite3"\n'
        f'telegram_api = "{tg.url}"\n'
        "[tools]\n"
        f'socket = "{daemon.sock}"\n'
        f'tg_reader_socket = "{ct.root / "no-tg-reader.sock"}"\n'
        'pkg_socket = ""\n'
        "approvals = true\n"
        "[[profiles]]\n"
        'name = "personal"\n'
        'bot_token_env = "TG_TOKEN_PERSONAL"\n'
        f"owner_ids = [{OWNER}]\n"
        'workspace = "profiles/personal"\n'
        'allowed_tools = ["Read"]\n'
    )
    env = ct.env(TG_TOKEN_PERSONAL=TOKEN, FAKE_CLAUDE_SCRIPT=script)
    bridge = ct.start([*targets.bridge, "--config", str(config)], "bridge", env=env)
    bridge.wait_for(lambda: tg.calls("getUpdates", TOKEN), 30, "the bridge to poll getUpdates")  # (up and serving)
    ct.set_systemctl({UNIT: bridge.pid})  # after the bridge started: its pid is the trusted unit's MainPID
    return daemon, bridge


def buttons_of(call) -> list[dict]:
    markup = call.param("reply_markup")
    return [b for row in markup["inline_keyboard"] for b in row]


def request_sent(tg) -> object:
    return tg.wait_call("sendMessage", token=TOKEN, where=lambda c: "reply_markup" in c.params, timeout=30)


def run_log(ct) -> dict:
    """The fake claude's log line of the run whose script has finished."""
    from contract.harness import wait_until
    return wait_until(lambda: next((c for c in ct.claude_calls() if "script" in c and c["args"] != ["--version"]), None),
                      60, "the claude run's script to finish")


@pytest.mark.slow
def test_owner_message_to_approved_tool_call_and_back(ct, tg, paired):
    daemon, bridge = paired
    tg.push_private(TOKEN, OWNER, "show me the Eiffel Tower on a map")
    sent = request_sent(tg)
    # The daemon found the run's origin by walking up /proc from the claude process the bridge registered:
    text = sent.params["text"]
    assert "Approval needed" in text and "Ampi, in your chat" in text and "map for the owner" in text
    assert [b["text"] for b in buttons_of(sent)] == ["✅ Approve", "❌ Reject"]
    approve = buttons_of(sent)[0]["callback_data"]
    assert approve.startswith("ap:1:") and approve.endswith(":y")
    # The run is still waiting; the owner taps Approve.
    assert daemon.call({"cmd": "approvals.status", "id": 1})["status"] == "pending"
    tg.push_callback(TOKEN, OWNER, sent.result["message_id"], approve)
    edit = tg.wait_call("editMessageText", token=TOKEN, where=lambda c: "request #1" in c.params.get("text", ""), timeout=30)
    assert "✅ Done (request #1)" in edit.params["text"] and LINK_TEXT in edit.params["text"]
    # The run's script saw the whole exchange: it asked, then waited, then got the outcome.
    line = run_log(ct)
    asked, waited = line["script"]
    assert asked["reply"]["ok"] is True and asked["reply"]["approval"] == 1
    assert json.loads(waited["stdout"]) == {"ok": True, "status": "done", "text": LINK_TEXT}
    assert line["origin"] is None  # (a private run has no AMPI_ORIGIN; only runs.register says "private")


@pytest.mark.slow
def test_owner_rejects_and_the_run_is_told(ct, tg, paired):
    daemon, bridge = paired
    tg.push_private(TOKEN, OWNER, "show me the Eiffel Tower on a map")
    sent = request_sent(tg)
    reject = buttons_of(sent)[1]["callback_data"]
    assert reject.startswith("ap:1:") and reject.endswith(":n")
    tg.push_callback(TOKEN, OWNER, sent.result["message_id"], reject)
    edit = tg.wait_call("editMessageText", token=TOKEN, where=lambda c: "request #1" in c.params.get("text", ""), timeout=30)
    assert "❌ Rejected (request #1)" in edit.params["text"]
    line = run_log(ct)
    assert json.loads(line["script"][1]["stdout"]) == {"ok": True, "status": "rejected", "text": ""}
