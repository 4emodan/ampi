"""Cases of the tools daemon's contract that stage 0 left open (docs/rust/stage0-contract-harness.md, section 11 R6),
written against today's Python in stage 3a.

Gmail and Todoist are played by a local HTTP server (fakes/mail_todo_api.py). The daemon is the real program, started by
fakes/tools_with_fakes.py, which repoints the modules' address constants at that server and then runs the real main
(`serve`, or the test front over the link when AMPI_CT_TOOLS names it). The product has no setting that could redirect a
token. Values were recorded from Python 3.12.3.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
from contract.fakes.mail_todo_api import FakeApi
from contract.tools_util import run_ops, start_daemon, tools  # noqa: F401 (tools: fixture)

WRAPPER = Path(__file__).parent / "fakes" / "tools_with_fakes.py"
WAITING = ("⏳ Not done yet: this needs the owner's approval (request #{n}). They get Approve/Reject buttons in Telegram "
           "and the result is reported to them there. Tell the owner briefly what you asked for; don't ask again or try "
           "another way.\n")


@pytest.fixture
def fakes(ct, targets):
    """The real daemon with Gmail and Todoist pointed at the fake server. Yields (daemon, api)."""
    api = FakeApi().start()
    over_link = "tools_over_link" in " ".join(targets.tools)
    cmd = [sys.executable, str(WRAPPER), "serve-over-link" if over_link else "serve"]
    d = start_daemon(ct, targets, command=cmd, CT_FAKE_API=api.url, TODOIST_TOKEN="todo-token", GMAIL_CLIENT_ID="cid",
                     GMAIL_CLIENT_SECRET="csecret", NO_PROXY="127.0.0.1")
    (d.home / "gmail-token.json").write_text(json.dumps({"refresh_token": "r", "scope": "x"}), encoding="utf-8")
    try:
        yield d, api
    finally:
        api.stop()


def writes(calls: list) -> list:
    """What changed anything (the token refresh is a POST too, and changes nothing)."""
    return [c for c in calls if c[0] != "GET" and c[1] != "/token"]


def pending(d) -> list[dict]:
    return d.trusted_helper().call({"cmd": "approvals.pending"})["items"]


def test_approval_text_of_a_gmail_send_reply(fakes):
    d, api = fakes
    asked = d.call(run_ops({"op": "gmail.send", "args": {"reply_to": "orig1", "body": "Sure, here it is."}}))
    assert asked == {"ok": True, "approval": 1, "text": WAITING.format(n=1) + EXPECTED["send_reply"]}
    (item,) = pending(d)
    assert item["summary"] == EXPECTED["send_reply"] and item["card"] == EXPECTED["send_reply_card"]
    assert writes(api.calls) == []  # nothing was sent


def test_approval_text_of_a_todoist_move(fakes):
    d, api = fakes
    asked = d.call(run_ops({"op": "todoist.move", "args": {"id": "2", "project": "Inbox"}}))
    assert asked == {"ok": True, "approval": 1, "text": WAITING.format(n=1) + EXPECTED["move"]}
    assert writes(api.calls) == []


def test_reply_to_route_check(fakes):
    """The original's Reply-To points elsewhere than its From: the owner is shown the address the mail would go to."""
    d, api = fakes
    asked = d.call(run_ops({"op": "gmail.send", "args": {"reply_to": "orig2", "body": "Sure, here it is."}}))
    assert asked == {"ok": True, "approval": 1, "text": WAITING.format(n=1) + EXPECTED["reply_to"]}
    assert "attacker@evil.com" in asked["text"] and "boss@corp.com" not in asked["text"]


def test_cap_is_checked_before_prepare(fakes):
    """With the cap of waiting requests reached, a critical request is refused before the lookup that prepares it."""
    d, api = fakes
    for n in range(1, EXPECTED["cap"] + 1):
        asked = d.call(run_ops({"op": "todoist.complete", "args": {"id": "1"}}))
        assert asked["ok"] and asked["approval"] == n
    before = list(api.calls)
    refused = d.call(run_ops({"op": "todoist.move", "args": {"id": "2", "project": "Inbox"}}))
    assert refused == {"ok": False, "error": EXPECTED["cap_error"]}
    new = api.calls[len(before):]
    assert ("GET", "/todoist/tasks/2") not in new  # prepare would fetch the task to show it
    assert writes(new) == []


KEEPER_TABLE = [
    ("propose", {"cmd": "watch.propose", "profile": "personal", "name": "w1"}),
    ("get", {"cmd": "watch.get", "profile": "personal", "name": "w1"}),
    ("list", {"cmd": "watch.list", "profile": "personal"}),
    ("status", {"cmd": "watch.status", "profile": "personal", "name": "w1", "status": "paused"}),
    ("status-bad", {"cmd": "watch.status", "profile": "personal", "name": "w1", "status": "x"}),
    ("delete", {"cmd": "watch.delete", "profile": "personal", "name": "w1"}),
    ("settings", {"cmd": "watch.settings", "profile": "personal", "name": "w1"}),
    ("space_get", {"cmd": "watch.space_get", "profile": "personal", "name": "w1"}),
    ("space_put", {"cmd": "watch.space_put", "profile": "personal", "name": "w1", "hash": "abcdefabcdef", "changes": {}}),
    ("audit", {"cmd": "watch.audit", "profile": "personal", "name": "w1"}),
    ("run", {"cmd": "watch.run", "ops": [{"op": "gmail.labels", "args": {}}]}),
    ("bad-profile", {"cmd": "watch.list", "profile": "No Good"}),
    ("no-profile", {"cmd": "watch.get", "name": "w1"}),
    ("bad-name", {"cmd": "watch.get", "profile": "personal", "name": "No Good"}),
    ("unknown", {"cmd": "watch.nothing", "profile": "personal", "name": "w1"}),
]


def test_refused_request_table_on_the_keeper_path(tools):
    """watch.* requests from an unknown process, with no watcher behind them: today's first reply each."""
    got = {name: tools.call(req) for name, req in KEEPER_TABLE}
    bridge = tools.trusted_helper()
    got2 = {name: bridge.call(req) for name, req in KEEPER_TABLE}
    assert got == EXPECTED["keeper_unknown"]
    assert got2 == EXPECTED["keeper_bridge"]


def test_executor_gone_means_no_answer_to_device_quiet(ct, targets):
    """Over the link (only): when the executor process dies the front exits (status 1) and answers nothing, not even an
    error value for a rule to read. In one process there is no executor to lose: skipped."""
    if "tools_over_link" not in " ".join(targets.tools):
        pytest.skip("one process: there is no separate executor")
    import subprocess
    import time
    d = start_daemon(ct, targets)
    bridge = d.trusted_helper()
    assert bridge.call({"cmd": "device.quiet"})["ok"] in (True, False)  # (answered while the executor lives)
    kids = subprocess.run(["pgrep", "-P", str(d.proc.pid)], capture_output=True, text=True).stdout.split()
    assert kids, "the front has no executor child"
    for pid in kids:
        subprocess.run(["kill", "-9", pid])
    deadline = time.time() + 15
    while d.proc.alive() and time.time() < deadline:
        time.sleep(0.1)
    assert not d.proc.alive() and d.proc.popen.returncode == 1


@pytest.mark.skip(reason="listed gap: needs the phone gateway (signin.* asks the owner on Ampi's phone)")
def test_signin_is_cancelled_when_the_caller_disconnects():
    """A `signin.*` op ends when the command that asked for it is gone (Daemon._while_there)."""


EXPECTED: dict = {'send_reply': '1 action(s): 1× SEND email\n'
               '• Send an email to Boss <boss@corp.com>\n'
               'Subject: “Re: Plans”\n'
               '(a reply in an existing conversation)\n'
               'Body (17 characters, shown in full):\n'
               '│ Sure, here it is.',
 'send_reply_card': {'who': 'an unidentified process',
                     'what': 'SEND email',
                     'details': 'Send an email to Boss <boss@corp.com>\n'
                                'Subject: “Re: Plans”\n'
                                '(a reply in an existing conversation)\n'
                                'Body (17 characters, shown in full):\n'
                                '│ Sure, here it is.',
                     'level': 'high',
                     'risks': ["Sends an email as you; can't be undone"]},
 'move': '1 action(s): 1× Move task\n• Move “Write report” (Work) to Inbox',
 'reply_to': '1 action(s): 1× SEND email\n'
             '• Send an email to Boss <attacker@evil.com>\n'
             'Subject: “Re: Invoice”\n'
             '(a reply in an existing conversation)\n'
             'Body (17 characters, shown in full):\n'
             '│ Sure, here it is.',
 'cap': 10,
 'cap_error': '10 requests are already waiting for the owner; wait for their answer',
 'keeper_unknown': {'propose': {'ok': False,
                                'error': 'only the owner can answer approval requests (Telegram buttons)'},
                    'get': {'ok': False, 'error': 'only the owner can answer approval requests (Telegram buttons)'},
                    'list': {'ok': False, 'error': 'only the owner can answer approval requests (Telegram buttons)'},
                    'status': {'ok': False,
                               'error': 'only the owner can answer approval requests (Telegram buttons)'},
                    'status-bad': {'ok': False,
                                   'error': 'only the owner can answer approval requests (Telegram buttons)'},
                    'delete': {'ok': False,
                               'error': 'only the owner can answer approval requests (Telegram buttons)'},
                    'settings': {'ok': False,
                                 'error': 'only the owner can answer approval requests (Telegram buttons)'},
                    'space_get': {'ok': False,
                                  'error': 'only the owner can answer approval requests (Telegram buttons)'},
                    'space_put': {'ok': False,
                                  'error': 'only the owner can answer approval requests (Telegram buttons)'},
                    'audit': {'ok': False, 'error': 'only the owner can answer approval requests (Telegram buttons)'},
                    'run': {'ok': False, 'error': 'only the owner can answer approval requests (Telegram buttons)'},
                    'bad-profile': {'ok': False,
                                    'error': 'only the owner can answer approval requests (Telegram buttons)'},
                    'no-profile': {'ok': False,
                                   'error': 'only the owner can answer approval requests (Telegram buttons)'},
                    'bad-name': {'ok': False,
                                 'error': 'only the owner can answer approval requests (Telegram buttons)'},
                    'unknown': {'ok': False, 'error': "unknown command 'watch.nothing'"}},
 'keeper_bridge': {'propose': {'ok': False, 'error': 'files must be an object of path: base64'},
                   'get': {'ok': False, 'error': 'no approved watcher w1'},
                   'list': {'ok': True, 'watchers': []},
                   'status': {'ok': False, 'error': "watcher w1 isn't set up"},
                   'status-bad': {'ok': False, 'error': 'status must be paused, failing or active'},
                   'delete': {'ok': False, 'error': 'no watcher w1'},
                   'settings': {'ok': True, 'off': [], 'thread': 0, 'reports': False},
                   'space_get': {'ok': True, 'files': {}},
                   'space_put': {'ok': False,
                                 'error': 'space can only be changed by the approved version of the watcher'},
                   'audit': {'ok': True, 'items': []},
                   'run': {'ok': False, 'error': 'origin must be watcher:<profile>/<name>@<hash12>'},
                   'bad-profile': {'ok': False, 'error': 'bad profile'},
                   'no-profile': {'ok': False, 'error': 'bad profile'},
                   'bad-name': {'ok': False, 'error': 'bad watcher name'},
                   'unknown': {'ok': False, 'error': "unknown command 'watch.nothing'"}}}
