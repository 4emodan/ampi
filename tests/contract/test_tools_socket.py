"""The tools daemon's socket: framing and mode (docs/rust/stage0-contract-harness.md, section 8.2).

One request is one JSON line; the daemon answers with one line and closes. What Python does today is pinned, quirks
included (marked as such), so the Rust daemon makes each of them a decision.
"""

from __future__ import annotations

import json
import socket
import time

import pytest
from contract.tools_util import BAD_REQUEST, call, mode_of, raw_exchange, start_daemon, tools  # noqa: F401 (tools: fixture)

UNKNOWN_X = {"ok": False, "error": "unknown command 'x'"}


def reply_of(raw: bytes) -> dict:
    assert raw.endswith(b"\n") and raw.count(b"\n") == 1, f"not exactly one line: {raw[:200]!r}"
    return json.loads(raw)


# --- the socket -----------------------------------------------------------------------------------------------

def test_socket_mode_is_0660(tools):
    assert mode_of(tools.sock) == 0o660


def test_a_stale_file_at_the_socket_path_is_replaced(ct, targets):
    d = start_daemon(ct, targets, stale_socket=True)
    # (the daemon binds the socket, then sets its mode: look for the mode for a few seconds, not at the first instant)
    deadline = time.monotonic() + 5
    while mode_of(d.sock) != 0o660 and time.monotonic() < deadline:
        time.sleep(0.05)
    assert mode_of(d.sock) == 0o660
    assert d.call({"cmd": "x"}) == UNKNOWN_X


def test_a_client_that_connects_and_leaves_changes_nothing(tools):
    with socket.socket(socket.AF_UNIX) as s:
        s.connect(str(tools.sock))
    assert tools.call({"cmd": "x"}) == UNKNOWN_X
    assert tools.proc.alive()


# --- one line in, one line out, close --------------------------------------------------------------------------

def test_one_line_in_one_line_out_then_close(tools):
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(10)
        s.connect(str(tools.sock))
        s.sendall(b'{"cmd": "x"}\n')
        raw = b""
        while part := s.recv(4096):  # (the empty read is the daemon closing)
            raw += part
    assert reply_of(raw) == UNKNOWN_X


def test_a_non_ascii_command_is_refused_and_named(tools):
    reply = reply_of(raw_exchange(tools.sock, '{"cmd": "é✓"}\n'.encode()))  # (the reply is read as JSON: either escaping is fine)
    assert reply["ok"] is False and "é✓" in reply["error"]


def test_quirk_the_reply_is_json_dumps_text_with_ascii_escapes_and_a_python_repr(tools):
    """Today's wire text, byte for byte: json.dumps defaults (", " and ": " separators, every non-ASCII character as \\uXXXX)
    around an error written with Python's repr of the command. A client that parses JSON cannot tell; the port decides."""
    raw = raw_exchange(tools.sock, '{"cmd": "é✓"}\n'.encode())
    assert raw == b'{"ok": false, "error": "unknown command \'\\u00e9\\u2713\'"}\n'


def test_only_the_first_line_is_read(tools):
    raw = raw_exchange(tools.sock, b'{"cmd": "x"}\n{"cmd": "y"}\n')
    assert reply_of(raw) == UNKNOWN_X


def test_a_crlf_line_ending_is_accepted(tools):
    assert reply_of(raw_exchange(tools.sock, b'{"cmd": "x"}\r\n')) == UNKNOWN_X


def test_a_partial_line_at_eof_is_served(tools):
    raw = raw_exchange(tools.sock, b'{"cmd": "x"}', half_close=True)
    assert reply_of(raw) == UNKNOWN_X


def test_a_large_valid_line_is_served(tools):
    request = {"cmd": "x", "padding": "a" * (4 * 1024 * 1024)}
    assert reply_of(raw_exchange(tools.sock, json.dumps(request).encode() + b"\n", timeout=30)) == UNKNOWN_X


@pytest.mark.parametrize("payload, half_close", [
    pytest.param(b"{bad\n", False, id="not-json"),
    pytest.param(b"[1]\n", False, id="array"),
    pytest.param(b'"text"\n', False, id="string"),
    pytest.param(b"null\n", False, id="null"),
    pytest.param(b"123\n", False, id="number"),
    pytest.param(b"\n", False, id="empty-line"),
    pytest.param(b"", True, id="eof-without-a-byte"),
    pytest.param(b"\xff\xfe\n", False, id="not-utf8"),
    pytest.param(b'{"cmd": "x"', True, id="truncated-json-at-eof"),
])
def test_a_request_that_is_not_a_json_object_gets_bad_request(tools, payload, half_close):
    assert reply_of(raw_exchange(tools.sock, payload, half_close=half_close)) == BAD_REQUEST
    assert tools.call({"cmd": "x"}) == UNKNOWN_X  # (and the daemon goes on)


def test_a_command_that_is_not_text_is_refused(tools):
    for request in ({"cmd": 5}, {"cmd": None}, {}):
        reply = tools.call(request)
        assert reply["ok"] is False and isinstance(reply["error"], str) and reply["error"], request
    assert tools.call({"cmd": "x"}) == UNKNOWN_X


def test_quirk_the_refusal_of_a_command_that_is_not_text_is_python_repr_text(tools):
    """The error text is "unknown command " plus Python's repr of the value: 5, None (also for a missing cmd)."""
    assert tools.call({"cmd": 5}) == {"ok": False, "error": "unknown command 5"}
    assert tools.call({"cmd": None}) == {"ok": False, "error": "unknown command None"}
    assert tools.call({}) == {"ok": False, "error": "unknown command None"}


@pytest.mark.parametrize("cmd", [["a"], {}])
def test_quirk_an_unhashable_command_is_closed_on_without_a_reply(tools, cmd):
    """Python today: `cmd in HUB` raises TypeError outside the request handler, the connection is dropped, nothing is sent.
    (Almost certainly unintended; pinned so the port decides on purpose.)"""
    assert raw_exchange(tools.sock, json.dumps({"cmd": cmd}).encode() + b"\n") == b""
    assert tools.call({"cmd": "x"}) == UNKNOWN_X


# --- slow: the daemon's patience and its line limit ------------------------------------------------------------

@pytest.mark.slow
@pytest.mark.parametrize("payload", [b"", b'{"cmd": "x"}'], ids=["silent", "partial-line"])
def test_a_client_that_sends_no_newline_for_10_seconds_gets_bad_request(tools, payload):
    """readline() is given 10 s: a silent client, or one that sent half a line and stays, is answered "bad request"
    (a partial line is NOT served unless the client closes its side)."""
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(30)
        s.connect(str(tools.sock))
        s.sendall(payload)
        started = time.monotonic()
        raw = b""
        while part := s.recv(4096):
            raw += part
        waited = time.monotonic() - started
    assert reply_of(raw) == BAD_REQUEST
    assert 9.0 <= waited <= 15.0, waited


@pytest.mark.slow
def test_a_line_over_32_mib_is_refused_and_the_daemon_goes_on(tools):
    """The reader's limit is 32 MiB: streaming past it without a newline ends in "bad request" (or a reset, when the
    daemon closes while the client is still sending). Never a crash."""
    chunk = b"a" * (1024 * 1024)
    sent, reply = 0, b""
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(30)
        s.connect(str(tools.sock))
        try:
            while sent < 40 * len(chunk):
                s.sendall(chunk)
                sent += len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass
        try:
            while part := s.recv(4096):
                reply += part
        except (ConnectionResetError, BrokenPipeError):
            pass
    assert sent > 32 * len(chunk) - len(chunk) or reply, "the daemon hung up before the limit, and said nothing"
    assert reply in (b"", json.dumps(BAD_REQUEST).encode() + b"\n"), reply[:100]
    assert tools.proc.alive()
    assert call(tools.sock, {"cmd": "x"}) == UNKNOWN_X
