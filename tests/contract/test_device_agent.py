"""The fake Ampi Device agent, beyond what test_fakes.py already checks (framing, line limit, `until`, app/expect checks,
stop, scripted refusals), and the one daemon case (design 8.5, R15): a read op through the real `ampi-tools serve` reaches
the agent as a request with an `until` field.
"""

from __future__ import annotations

import json
import socket
import sys
import time

import pytest
from contract.fakes.device_agent import OWN, WOLT
from contract.tools_util import start_daemon


def exchange(path, payload: bytes, *, half_close: bool = False, timeout: float = 15.0) -> bytes:
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(timeout)
        s.connect(str(path))
        s.sendall(payload)
        if half_close:
            s.shutdown(socket.SHUT_WR)
        raw = b""
        try:
            while part := s.recv(65536):
                raw += part
        except (ConnectionResetError, BrokenPipeError):
            pass
        return raw


def ask(path, request: dict) -> dict:
    return json.loads(exchange(path, json.dumps(request).encode() + b"\n"))


# --- the fake agent's protocol, what test_fakes.py does not cover ---------------------------------------------------------

def test_apps_and_info_answer_with_the_phones_lists(device_agent):
    apps = ask(device_agent.path, {"cmd": "apps"})["data"]["apps"]
    assert {"app": WOLT, "label": "Wolt", "system": False} in apps
    info = ask(device_agent.path, {"cmd": "info"})["data"]
    assert info["model"] == "Google Pixel 6" and info["battery"] == 80 and info["charging"] is True


def test_a_line_ends_at_the_end_of_the_connection_too(device_agent):
    assert ask(device_agent.path, {"cmd": "state"})["ok"]
    assert json.loads(exchange(device_agent.path, b'{"cmd": "state"}', half_close=True))["ok"]
    assert json.loads(exchange(device_agent.path, b"", half_close=True)) == {"ok": False, "error": "bad_request"}
    assert json.loads(exchange(device_agent.path, b"\n")) == {"ok": False, "error": "bad_request"}
    assert json.loads(exchange(device_agent.path, b"\xff\xfe\n")) == {"ok": False, "error": "bad_request"}


@pytest.mark.slow
def test_a_line_that_never_ends_is_closed_after_ten_seconds_without_an_answer(device_agent):
    started = time.monotonic()
    assert exchange(device_agent.path, b'{"cmd": "state"}', timeout=20) == b""  # (no newline, no end of stream)
    assert 8 <= time.monotonic() - started <= 14
    assert ask(device_agent.path, {"cmd": "state"})["ok"]


def test_until_zero_or_absent_never_refuses(device_agent):
    assert ask(device_agent.path, {"cmd": "layout"})["ok"]
    assert ask(device_agent.path, {"cmd": "layout", "until": 0})["ok"]
    assert ask(device_agent.path, {"cmd": "layout", "until": int(time.time() * 1000) + 1})["ok"]


def test_key_and_wake(device_agent):
    path = device_agent.path
    assert ask(path, {"cmd": "key", "key": "back"}) == {"ok": True, "data": {"done": True}}
    assert ask(path, {"cmd": "key", "key": "home"})["ok"]
    assert ask(path, {"cmd": "key", "key": "power"}) == {"ok": False, "error": "bad_request"}
    assert ask(path, {"cmd": "key"}) == {"ok": False, "error": "bad_request"}
    device_agent.screen_on = False
    assert ask(path, {"cmd": "wake"}) == {"ok": True, "data": {"screen_on": True}}
    assert ask(path, {"cmd": "state"})["data"]["screen_on"] is True


def test_open_an_app_or_a_link(device_agent):
    path = device_agent.path
    assert ask(path, {"cmd": "open", "app": WOLT})["ok"]
    assert ask(path, {"cmd": "open", "app": WOLT, "link": "https://wolt.com/x"})["ok"]
    assert ask(path, {"cmd": "open", "app": WOLT, "link": "intent://x"})["error"] == "no_link"
    assert ask(path, {"cmd": "open", "app": OWN})["error"] == "own_app"
    assert ask(path, {"cmd": "open", "app": "com.nothing.here"})["error"] == "no_app"
    assert ask(path, {"cmd": "open"})["error"] == "bad_request"


def test_events_resume_after_a_cursor_and_start_over_after_a_reboot(device_agent):
    device_agent.events = [{"seq": 1, "text": "a"}, {"seq": 2, "text": "b"}, {"seq": 3, "text": "c"}]
    first = ask(device_agent.path, {"cmd": "events", "boot": "b0", "after": 1})["data"]
    assert [e["seq"] for e in first["events"]] == [2, 3] and first["last"] == 3 and first["newest"] == 3
    again = ask(device_agent.path, {"cmd": "events", "boot": "b0", "after": 3})["data"]
    assert again["events"] == [] and again["last"] == 3
    rebooted = ask(device_agent.path, {"cmd": "events", "boot": "other", "after": 3})["data"]
    assert [e["seq"] for e in rebooted["events"]] == [1, 2, 3] and rebooted["boot"] == "b0"


def test_settings_permissions_removal_and_the_owner_check(device_agent):
    path = device_agent.path
    assert ask(path, {"cmd": "settings", "setting": "brightness", "level": 50})["ok"]
    assert ask(path, {"cmd": "settings", "setting": "nuclear", "level": 1})["error"] == "no_setting"
    assert ask(path, {"cmd": "settings", "setting": "wifi"})["error"] == "bad_request"
    assert ask(path, {"cmd": "permission", "app": WOLT, "perm": "camera", "grant": "deny"})["ok"]
    assert ask(path, {"cmd": "permission", "app": WOLT, "perm": "camera", "grant": "maybe"})["error"] == "bad_request"
    assert ask(path, {"cmd": "permission", "app": WOLT, "perm": "root", "grant": "grant"})["error"] == "bad_request"
    assert ask(path, {"cmd": "clear", "app": WOLT})["ok"] and ask(path, {"cmd": "remove", "app": WOLT})["ok"]
    assert ask(path, {"cmd": "clear", "app": OWN})["error"] == "own_app"
    device_agent.owner = False
    assert ask(path, {"cmd": "remove", "app": WOLT})["error"] == "not_owner"
    assert ask(path, {"cmd": "settings", "setting": "wifi", "level": 1})["error"] == "not_owner"
    assert ask(path, {"cmd": "state"})["data"]["owner"] is False


def test_a_stopped_agent_still_answers_state_apps_info_and_stop(device_agent):
    path = device_agent.path
    ask(path, {"cmd": "stop"})
    for cmd in ("state", "apps", "info", "stop"):
        assert ask(path, {"cmd": cmd, "until": 1})["ok"], cmd
    for cmd in ("layout", "screenshot", "events"):
        assert ask(path, {"cmd": cmd})["error"] == "stopped", cmd
    assert ask(path, {"cmd": "layout", "until": 1})["error"] == "stopped"  # stopped is checked before late


def test_the_call_log_keeps_every_parsed_request_in_order(device_agent):
    ask(device_agent.path, {"cmd": "state"})
    ask(device_agent.path, {"cmd": "key", "key": "back", "until": 5})
    exchange(device_agent.path, b"not json\n")  # (not a request: not logged)
    assert device_agent.calls() == [{"cmd": "state"}, {"cmd": "key", "key": "back", "until": 5}]
    assert device_agent.wait_call("key") == {"cmd": "key", "key": "back", "until": 5}


# --- through the real daemon ----------------------------------------------------------------------------------------------

HELPER = r"""
import json, os, socket, sys
path = sys.argv[1]
for line in sys.stdin:
    req = json.loads(line)
    if req.get("pid") == "self":
        req["pid"] = os.getpid()
    with socket.socket(socket.AF_UNIX) as s:
        s.connect(path)
        s.sendall(json.dumps(req).encode() + b"\n")
        raw = b""
        while not raw.endswith(b"\n"):
            part = s.recv(65536)
            if not part:
                break
            raw += part
    print(raw.decode().strip(), flush=True)
"""


class Client:
    """A process the fake systemctl names as the bridge: it registers itself as a private run, then asks the daemon."""

    def __init__(self, ct, sock):
        self.proc = ct.start([sys.executable, "-c", HELPER, str(sock)], "bridge-like", stdin=True)
        ct.set_systemctl({"claude-assistant.service": self.proc.pid})
        self.sent = 0

    def ask(self, request: dict) -> dict:
        self.proc.popen.stdin.write(json.dumps(request).encode() + b"\n")
        self.proc.popen.stdin.flush()
        self.sent += 1
        self.proc.wait_for(lambda: len(self.proc.stdout_text().splitlines()) >= self.sent, 30, "the daemon's answer")
        return json.loads(self.proc.stdout_text().splitlines()[self.sent - 1])


@pytest.fixture
def daemon(ct, targets, device_agent):
    # (start_daemon also sets TG_WRITER_SOCKET and the runtime folder, so the daemon cannot reach a real Telegram writer;
    # unit=None: no trusted_unit line, the daemon's default unit "claude-assistant.service" is the one the fake systemctl names)
    d = start_daemon(ct, targets, f'[device]\naddress = "unix:{device_agent.path}"\ndefault = "ask"\n', unit=None)
    return Client(ct, d.sock)


def test_a_device_read_through_the_daemon_reaches_the_agent_with_an_until(daemon, device_agent):
    assert daemon.ask({"cmd": "runs.register", "pid": "self", "origin": "private"}) == {"ok": True}
    before = int(time.time() * 1000)
    reply = daemon.ask({"cmd": "run", "ops": [{"op": "device.state", "args": {}}], "reason": "contract test"})
    assert reply["ok"] is True, reply
    assert f"on screen: {WOLT}" in reply["text"]
    (call,) = device_agent.calls("state")
    assert isinstance(call["until"], int) and before < call["until"] <= int(time.time() * 1000) + 120_000

    reply = daemon.ask({"cmd": "run", "ops": [{"op": "device.apps", "args": {}}], "reason": "contract test"})
    assert reply["ok"] is True and "Wolt" in reply["text"]
    assert all(isinstance(c["until"], int) for c in device_agent.calls())
    assert [c["cmd"] for c in device_agent.calls()] == ["state", "apps"]


def test_a_device_read_from_an_unregistered_process_never_reaches_the_agent(daemon, device_agent):
    reply = daemon.ask({"cmd": "run", "ops": [{"op": "device.state", "args": {}}], "reason": "contract test"})
    assert reply["ok"] is False
    assert reply["error"] == "Ampi's phone is only for the owner's own chat and approved watchers"
    assert device_agent.calls() == []
