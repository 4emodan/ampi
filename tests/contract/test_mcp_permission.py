"""MCP contract: the permission server (`ampi`: tools `approve` and `install_system_packages`), spawned as claude spawns it.

Group D1 of docs/rust/stage2-bridge.md (section 9, 11.1). The server is started from the command the bridge writes into
`--mcp-config` (`mcp_setup`): by default the Python module from the venv, `python -I -m assistant_bridge.permission_mcp`;
`AMPI_CT_PERMISSION_MCP=<path to a binary>` (shlex-split, like the other AMPI_CT_* variables) swaps in the Rust `permission-mcp`.
The same tests must pass unchanged against both.

What is faked: the bridge's permission socket (`AMPI_PERMISSION_SOCKET`, a Unix socket in the test, the bridge's side of the
protocol: one JSON line in, one JSON line out, one request per connection). Claude is played by the test: JSON-RPC lines over stdio.

Pinned as the Python server does it, including quirks (listed in each test's comment): response lines byte for byte (`json.dumps`
defaults: `", "` and `": "` separators, non-ASCII escaped as \\uXXXX), the request line the socket receives byte for byte (key order
`cmd, tool, input, run` / `cmd, packages, reason, run`), error texts built from Python's OSError text (`[Errno 111] Connection
refused`), and that the server never half-closes its write side (S4: the bridge's permission socket treats EOF as "the run is
gone" and withdraws the request).

Not testable without real time: the 1800 s wait (`WAIT` in permission_mcp.py has no override). What is checked instead: that a call
is still waiting after a few seconds, that the connection is open and not half-closed meanwhile, and that pings are answered.
"""

from __future__ import annotations

import json
import os
import queue
import shlex
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from contract.bridge_util import PERMISSION_MCP_ENV, PYTHON_MCP_ARGS
from contract.harness import wait_until

TOKEN = "0123456789abcdef0123456789abcdef"
PROTOCOL = "2025-06-18"

# --- the exact lines of the Python server (json.dumps defaults) ---------------------------------------------------------------

INITIALIZE_LINE = ('{"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}, '
                   '"serverInfo": {"name": "ampi", "version": "1"}}}')

TOOLS_LIST_LINE = (
    '{"jsonrpc": "2.0", "id": 2, "result": {"tools": [{"name": "approve", "description": "Permission prompt for Claude Code '
    '(used automatically; don\'t call it yourself).", "inputSchema": {"type": "object", "properties": {"tool_name": {"type": '
    '"string"}, "input": {"type": "object"}, "tool_use_id": {"type": "string"}}, "required": ["tool_name", "input"]}}, '
    '{"name": "install_system_packages", "description": "Ask the owner to install Ubuntu packages on the server with apt (e.g. '
    'librsvg2-bin, ffmpeg). The owner sees the packages, what apt would add with them, and your reason, and approves or rejects '
    'in Telegram; this call waits for the answer. Use it only for programs or system libraries; install Python packages into a '
    'virtualenv in your workspace instead.", "inputSchema": {"type": "object", "properties": {"packages": {"type": "array", '
    '"items": {"type": "string"}, "minItems": 1, "maxItems": 10, "description": "Ubuntu package names"}, "reason": {"type": '
    '"string", "description": "One sentence for the owner: what you need them for"}}, "required": ["packages", "reason"]}}]}}')


def initialize(mid=1, version=PROTOCOL) -> dict:
    return {"jsonrpc": "2.0", "id": mid, "method": "initialize",
            "params": {"protocolVersion": version, "capabilities": {}, "clientInfo": {"name": "claude-code", "version": "2"}}}


def call(mid, name, arguments=None, **extra) -> dict:
    params = {"name": name, **({"arguments": arguments} if arguments is not None else {}), **extra}
    return {"jsonrpc": "2.0", "id": mid, "method": "tools/call", "params": params}


def approve(mid, tool="Bash", tool_input=None, **extra) -> dict:
    return call(mid, "approve", {"tool_name": tool, "input": {"command": "ls"} if tool_input is None else tool_input, **extra})


def text_result(mid, text: str, is_error: bool = False) -> str:
    """The server's line for a tool result (json.dumps defaults)."""
    return json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": text}], "isError": is_error}})


def decision(**d) -> str:
    return json.dumps(d)


# --- the fake permission socket -----------------------------------------------------------------------------------------------

class Conn:
    """One connection the server made: its request line, anything after it, whether the server closed (or half-closed) its end."""

    def __init__(self, sock: socket.socket):
        self.sock, self.raw, self.extra, self.eof = sock, b"", b"", False
        self.requested = threading.Event()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        try:
            while True:
                chunk = self.sock.recv(65536)
                if not chunk:
                    self.eof = True
                    return
                if self.requested.is_set():
                    self.extra += chunk
                    continue
                self.raw += chunk
                if b"\n" in self.raw:
                    head, _, tail = self.raw.partition(b"\n")
                    self.raw, self.extra = head + b"\n", tail
                    self.requested.set()
        except OSError:
            self.eof = True

    @property
    def request(self) -> dict:
        return json.loads(self.raw)

    def answer(self, data: bytes | dict) -> None:
        if isinstance(data, dict):
            data = json.dumps(data).encode() + b"\n"
        self.sock.sendall(data)

    def close(self) -> None:
        """Hangs up for real: shutdown first, because close() alone does not end a connection a reader thread is blocked on."""
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.sock.close()


class FakeBridge:
    def __init__(self, path: Path):
        self.path = str(path)
        self.conns: list[Conn] = []
        self._srv = socket.socket(socket.AF_UNIX)
        self._srv.bind(self.path)
        self._srv.listen(16)
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                sock, _ = self._srv.accept()
            except OSError:
                return
            self.conns.append(Conn(sock))

    def wait_conn(self, n: int = 1, timeout: float = 10.0) -> Conn:
        """The n-th connection, once its request line has arrived."""
        conn = wait_until(lambda: len(self.conns) >= n and self.conns[n - 1], timeout, f"connection {n} to the permission socket")
        wait_until(conn.requested.is_set, timeout, f"the request line of connection {n}")
        return conn

    def stop(self) -> None:
        self._srv.close()
        for c in self.conns:
            try:
                c.sock.close()
            except OSError:
                pass


# --- the server under test --------------------------------------------------------------------------------------------------

def server_command() -> list[str]:
    override = os.environ.get(PERMISSION_MCP_ENV)
    return shlex.split(override) if override else [sys.executable, *("-I", "-m", "assistant_bridge.permission_mcp")]


class Mcp:
    """The permission server on stdio: claude's side of the conversation."""

    def __init__(self, ct, env: dict[str, str]):
        self.err_path = ct.logs / "permission-mcp.err"
        self._err = open(self.err_path, "wb")
        self.p = subprocess.Popen(server_command(), env=env, cwd=ct.root, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=self._err, start_new_session=True)
        self.q: queue.Queue = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        for raw in iter(self.p.stdout.readline, b""):
            self.q.put(raw)
        self.q.put(None)

    def send(self, msg: dict) -> None:
        self.raw((json.dumps(msg) + "\n").encode())

    def raw(self, data: bytes) -> None:
        self.p.stdin.write(data)
        self.p.stdin.flush()

    def line(self, timeout: float = 10.0) -> str:
        """The next stdout line (without its newline); asserts it ends with one."""
        try:
            raw = self.q.get(timeout=timeout)
        except queue.Empty:
            raise AssertionError(f"no line on stdout within {timeout:g} s\n{self.err_path.read_text(errors='replace')[-2000:]}") from None
        assert raw is not None, "the server closed stdout"
        assert raw.endswith(b"\n"), raw
        return raw[:-1].decode("utf-8")

    def reply(self, timeout: float = 10.0) -> dict:
        return json.loads(self.line(timeout))

    def rpc(self, msg: dict, timeout: float = 10.0) -> dict:
        self.send(msg)
        return self.reply(timeout)

    def silent(self, seconds: float = 0.6) -> None:
        """Nothing on stdout for a while (and the server still running)."""
        try:
            raw = self.q.get(timeout=seconds)
        except queue.Empty:
            assert self.p.poll() is None, f"the server exited ({self.p.returncode})"
            return
        raise AssertionError(f"unexpected output: {raw!r}")

    def close_stdin(self) -> None:
        self.p.stdin.close()

    def exit_code(self, timeout: float = 10.0) -> int:
        try:
            return self.p.wait(timeout)
        except subprocess.TimeoutExpired:
            raise AssertionError(f"the server did not exit within {timeout:g} s") from None

    def cleanup(self) -> None:
        if self.p.poll() is None:
            self.p.kill()
            self.p.wait()
        try:
            os.killpg(self.p.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        for f in (self.p.stdin, self.p.stdout, self._err):
            try:
                f.close()
            except (OSError, ValueError):
                pass


@pytest.fixture
def bridge(ct):
    fake = FakeBridge(ct.sock("perm.sock"))
    yield fake
    fake.stop()


@pytest.fixture
def start(ct, bridge):
    """start(socket=<the fake>, run=TOKEN) -> Mcp; every server started is stopped at the end of the test."""
    made: list[Mcp] = []

    def go(socket_path: str | None = None, run: str | None = TOKEN, **env) -> Mcp:
        e = ct.env(AMPI_PERMISSION_SOCKET=bridge.path if socket_path is None else socket_path, AMPI_RUN=run, **env)
        mcp = Mcp(ct, e)
        made.append(mcp)
        return mcp
    yield go
    for m in made:
        m.cleanup()


@pytest.fixture
def mcp(start):
    """A server that has been through the handshake (initialize, notifications/initialized) with the fake bridge's socket."""
    m = start()
    assert m.rpc(initialize())["result"]["protocolVersion"] == PROTOCOL
    m.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
    return m


def answered(mcp: Mcp, bridge: FakeBridge, msg: dict, reply: bytes | dict | None, n: int = 1) -> tuple[str, Conn]:
    """Sends a tools/call, answers on the fake socket (None: closes without a word), returns the server's line and the connection."""
    mcp.send(msg)
    conn = bridge.wait_conn(n)
    if reply is None:
        conn.close()
    else:
        conn.answer(reply)
    return mcp.line(), conn


# --- what is started ---------------------------------------------------------------------------------------------------------

@pytest.mark.skipif(PERMISSION_MCP_ENV in os.environ, reason="a Rust binary is under test")
def test_the_default_command_is_the_one_mcp_setup_writes():
    assert server_command() == [sys.executable, *PYTHON_MCP_ARGS["ampi"]]


# --- initialize and the handshake ----------------------------------------------------------------------------------------------

def test_initialize_answers_with_the_pinned_line(start):
    m = start()
    m.send(initialize())
    assert m.line() == INITIALIZE_LINE


@pytest.mark.parametrize("version,echoed", [("2025-06-18", "2025-06-18"), ("2024-11-05", "2024-11-05"), ("2025-03-26", "2025-03-26"),
                                            ("", PROTOCOL), (None, PROTOCOL), ("anything", "anything")])
def test_initialize_echoes_the_clients_protocol_version(start, version, echoed):
    """Quirk: whatever text the client names is echoed; only a missing, null or empty one gives 2025-06-18."""
    m = start()
    got = m.rpc({"jsonrpc": "2.0", "id": 7, "method": "initialize", "params": {"protocolVersion": version}})
    assert got == {"jsonrpc": "2.0", "id": 7, "result": {"protocolVersion": echoed, "capabilities": {"tools": {}},
                                                         "serverInfo": {"name": "ampi", "version": "1"}}}


def test_initialize_without_params_gives_the_default_version(start):
    got = start().rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize"})
    assert got["result"]["protocolVersion"] == PROTOCOL


@pytest.mark.parametrize("mid", ["abc", 0, 1.5, 12345678901234567890, {"a": 1}, [1, 2], True, ""])
def test_the_id_is_echoed_as_it_came(start, mid):
    m = start()
    m.send({"jsonrpc": "2.0", "id": mid, "method": "ping"})
    assert m.line() == json.dumps({"jsonrpc": "2.0", "id": mid, "result": {}})


def test_the_tools_list_is_pinned_byte_for_byte(mcp):
    mcp.send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    line = mcp.line()
    assert line == TOOLS_LIST_LINE
    tools = json.loads(line)["result"]["tools"]
    assert [t["name"] for t in tools] == ["approve", "install_system_packages"]


def test_tools_list_does_not_need_the_handshake(start):
    m = start()
    m.send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert m.line() == TOOLS_LIST_LINE


def test_notifications_get_no_answer(mcp):
    for method in ("notifications/initialized", "notifications/cancelled", "notifications/progress", "notifications/roots/list_changed",
                   "whatever/unknown", "tools/list_changed"):
        mcp.send({"jsonrpc": "2.0", "method": method, "params": {"requestId": 1}})
    mcp.silent()
    assert mcp.rpc({"jsonrpc": "2.0", "id": 3, "method": "ping"}) == {"jsonrpc": "2.0", "id": 3, "result": {}}  # (still serving)


@pytest.mark.parametrize("method,line", [
    ("tools/list", TOOLS_LIST_LINE.replace('"id": 2', '"id": null')),
    ("initialize", INITIALIZE_LINE.replace('"id": 1', '"id": null')),
])
def test_quirk_these_methods_answer_even_without_an_id(start, method, line):
    """Python answers `initialize` and `tools/list` whatever the id (a request without one gets "id": null back); every other
    method without an id is a notification and gets nothing."""
    m = start()
    m.send({"jsonrpc": "2.0", "method": method})
    assert m.line() == line
    m.send({"jsonrpc": "2.0", "id": None, "method": method})
    assert m.line() == line


def test_quirk_a_null_id_on_any_other_method_is_a_notification(start):
    m = start()
    m.send({"jsonrpc": "2.0", "id": None, "method": "foo"})
    m.send({"jsonrpc": "2.0", "id": None, "method": "ping"})
    m.silent()


@pytest.mark.parametrize("method", ["ping", "resources/list", "prompts/list", "resourceTemplates/list", "roots/list", "server/discover",
                                    "x/list", "/list"])
def test_ping_lists_and_discovery_answer_with_an_empty_result(start, method):
    m = start()
    assert m.rpc({"jsonrpc": "2.0", "id": 4, "method": method}) == {"jsonrpc": "2.0", "id": 4, "result": {}}


@pytest.mark.parametrize("method", ["foo", "resources/read", "completion/complete", "logging/setLevel", "tools/callx", "Ping", "list", "tools/list "])
def test_an_unknown_method_is_error_32601(start, method):
    m = start()
    m.send({"jsonrpc": "2.0", "id": 5, "method": method})
    assert m.line() == '{"jsonrpc": "2.0", "id": 5, "error": {"code": -32601, "message": "method not found"}}'


def test_a_request_without_a_method_is_method_not_found(start):
    m = start()
    m.send({"jsonrpc": "2.0", "id": 5})
    assert m.line() == '{"jsonrpc": "2.0", "id": 5, "error": {"code": -32601, "message": "method not found"}}'


# --- malformed input ---------------------------------------------------------------------------------------------------------------

def test_garbage_lines_are_skipped_and_the_server_goes_on(start):
    """Blank lines, invalid JSON, JSON that is not an object (arrays, numbers, strings, null) and `{}` get no answer at all."""
    m = start()
    for junk in (b"\n", b"   \n", b"\t\n", b"not json\n", b"{\n", b'{"id": 1,\n', b"[1, 2]\n", b'[{"id": 1, "method": "ping"}]\n', b"5\n", b'"x"\n',
                 b"null\n", b"true\n", b"{}\n", b"\xff\xfe\n", b"{'id': 1}\n"):
        m.raw(junk)
    m.silent()
    m.raw(b'{"jsonrpc": "2.0", "id": 9, "method": "ping"}\n')
    assert m.reply() == {"jsonrpc": "2.0", "id": 9, "result": {}}


def test_crlf_lines_and_surrounding_spaces_are_accepted(start):
    m = start()
    m.raw(b'{"id": 1, "method": "ping"}\r\n')
    assert m.reply()["id"] == 1
    m.raw(b'   {"id": 2, "method": "ping"}   \n')
    assert m.reply()["id"] == 2


def test_two_messages_in_one_write_and_one_message_in_two_writes(start):
    m = start()
    m.raw(b'{"id": 1, "method": "ping"}\n{"id": 2, "method": "ping"}\n')
    assert (m.reply()["id"], m.reply()["id"]) == (1, 2)
    m.raw(b'{"id": 3, "meth')
    m.silent(0.3)
    m.raw(b'od": "ping"}\n')
    assert m.reply()["id"] == 3


def test_a_long_line_is_read(start):
    m = start()
    m.send({"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {"pad": "x" * 2_000_000}})
    assert m.reply() == {"jsonrpc": "2.0", "id": 1, "result": {}}


def test_nothing_but_json_rpc_lines_reach_stdout(mcp, bridge):
    lines = [mcp.rpc({"id": 1, "method": "tools/list"})]
    line, _conn = answered(mcp, bridge, approve(2), {"allow": True})
    lines.append(json.loads(line))
    lines.append(mcp.rpc({"id": 3, "method": "foo"}))
    assert all(isinstance(m, dict) and m["jsonrpc"] == "2.0" and ("result" in m) != ("error" in m) for m in lines)
    mcp.close_stdin()
    assert mcp.exit_code(10) == 0 and mcp.q.get(timeout=2) is None  # (no stray output at the end)


# --- approve: what the socket gets and what claude gets ------------------------------------------------------------------------------

def test_approve_sends_one_request_line_and_returns_an_allow(mcp, bridge):
    mcp.send(approve(3, "Bash", {"command": "ls -la", "description": "list"}, tool_use_id="toolu_1"))
    conn = bridge.wait_conn()
    # the exact bytes: key order cmd, tool, input, run; tool_use_id is not forwarded (quirk); one newline, nothing after it
    assert conn.raw == (b'{"cmd": "permission", "tool": "Bash", "input": {"command": "ls -la", "description": "list"}, '
                        b'"run": "' + TOKEN.encode() + b'"}\n')
    conn.answer({"allow": True})
    assert mcp.line() == text_result(3, decision(behavior="allow", updatedInput={"command": "ls -la", "description": "list"}))
    wait_until(lambda: conn.eof, 5, "the server to close its end after the answer")  # one request per connection
    assert conn.extra == b""


def test_approve_escapes_non_ascii_in_the_request_and_in_the_answer(mcp, bridge):
    tool_input = {"command": "echo \u00e9 \U0001F600", "k\u00e4": ["\u4e2d", {"n": None, "t": True, "f": 1.5, "i": 10 ** 20}]}
    mcp.send(approve(3, "B\u00e4sh", tool_input))
    conn = bridge.wait_conn()
    assert conn.raw == (b'{"cmd": "permission", "tool": "B\\u00e4sh", "input": {"command": "echo \\u00e9 \\ud83d\\ude00", '
                        b'"k\\u00e4": ["\\u4e2d", {"n": null, "t": true, "f": 1.5, "i": 100000000000000000000}]}, "run": "'
                        + TOKEN.encode() + b'"}\n')
    conn.answer({"allow": True})
    line = mcp.line()
    assert line == text_result(3, decision(behavior="allow", updatedInput=tool_input))
    assert "\u00e9" not in line and "\\\\u00e9" in line  # (escaped twice: inside the decision text, then as a JSON string)


@pytest.mark.parametrize("reply,expected", [
    (b'{"allow": true}\n', decision(behavior="allow", updatedInput={"command": "ls"})),
    (b'{"allow": true, "message": "ignored"}\n', decision(behavior="allow", updatedInput={"command": "ls"})),
    (b'{"allow": 1}\n', decision(behavior="allow", updatedInput={"command": "ls"})),
    (b'{"allow": "yes"}\n', decision(behavior="allow", updatedInput={"command": "ls"})),
    (b'{"allow": [0]}\n', decision(behavior="allow", updatedInput={"command": "ls"})),
    (b'{"allow": false, "message": "The owner rejected this."}\n', decision(behavior="deny", message="The owner rejected this.")),
    (b'{"allow": false, "error": "not a running task"}\n', decision(behavior="deny", message="not a running task")),
    (b'{"allow": false, "message": "m", "error": "e"}\n', decision(behavior="deny", message="m")),
    (b'{"allow": false, "message": "", "error": "e"}\n', decision(behavior="deny", message="e")),
    (b'{"allow": false, "message": null, "error": null}\n', decision(behavior="deny", message="Not approved.")),
    (b'{"allow": false}\n', decision(behavior="deny", message="Not approved.")),
    (b'{"allow": 0}\n', decision(behavior="deny", message="Not approved.")),
    (b'{"allow": ""}\n', decision(behavior="deny", message="Not approved.")),
    (b'{"allow": null}\n', decision(behavior="deny", message="Not approved.")),
    (b'{}\n', decision(behavior="deny", message="Not approved.")),
    (b'{"message": "no allow key"}\n', decision(behavior="deny", message="no allow key")),
    (b'{"allow": false, "message": 5}\n', decision(behavior="deny", message=5)),
    (b'{"allow": false, "message": {"a": 1}}\n', decision(behavior="deny", message={"a": 1})),
    (b'{"allow": false, "message": "\\u00e9 \\ud83d\\ude00 \\n"}\n', decision(behavior="deny", message="\u00e9 \U0001F600 \n")),
    (b'{"allow": true, "extra": 1}\n', decision(behavior="allow", updatedInput={"command": "ls"})),
])
def test_the_decision_follows_the_bridges_reply(mcp, bridge, reply, expected):
    line, _ = answered(mcp, bridge, approve(3), reply)
    assert line == text_result(3, expected)  # (isError is false for every decision, deny included)


@pytest.mark.parametrize("reply", [b"", None, b"[]\n", b"[1]\n", b'"text"\n', b"5\n", b"null\n", b"true\n"])
def test_no_reply_or_a_reply_that_is_not_an_object_is_a_deny(mcp, bridge, reply):
    """Closed without a word (b"" and None), or a JSON value that is not an object: treated as `{}`."""
    if reply == b"":
        mcp.send(approve(3))
        conn = bridge.wait_conn()
        conn.sock.shutdown(socket.SHUT_WR)  # (EOF without any data)
        line = mcp.line()
    else:
        line, _ = answered(mcp, bridge, approve(3), reply)
    assert line == text_result(3, decision(behavior="deny", message="Not approved."))


@pytest.mark.parametrize("reply", [b"garbage\n", b"{\n", b'{"allow": tr\n', b'{"allow": true}\n{"allow": true}\n', b"\xff\n"])
def test_a_reply_that_is_not_json_is_a_deny_with_a_reason(mcp, bridge, reply):
    """The reason is `the bridge didn't answer (` + Python's own JSON error text + `)`; only that frame is a contract."""
    line, _ = answered(mcp, bridge, approve(3), reply)
    msg = json.loads(line)
    (item,) = msg["result"]["content"]
    d = json.loads(item["text"])
    assert d["behavior"] == "deny" and d["message"].startswith("the bridge didn't answer (") and d["message"].endswith(")")
    assert msg["result"]["isError"] is False and msg["id"] == 3


def test_a_reply_that_arrives_in_pieces_and_without_a_final_newline(mcp, bridge):
    mcp.send(approve(3))
    conn = bridge.wait_conn()
    conn.answer(b'{"allow"')
    time.sleep(0.3)
    conn.answer(b": tr")
    time.sleep(0.3)
    conn.answer(b'ue}\n')
    assert json.loads(json.loads(mcp.line())["result"]["content"][0]["text"])["behavior"] == "allow"
    # without the newline the server reads until the bridge closes
    mcp.send(approve(4))
    conn = bridge.wait_conn(2)
    conn.answer(b'{"allow": true}')
    mcp.silent(0.5)
    conn.close()
    assert json.loads(json.loads(mcp.line())["result"]["content"][0]["text"])["behavior"] == "allow"


def test_a_large_reply_is_read_whole(mcp, bridge):
    message = "x" * 300_000
    line, _ = answered(mcp, bridge, approve(3), {"allow": False, "message": message})
    assert line == text_result(3, decision(behavior="deny", message=message))


# --- approve: arguments of odd shapes -------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("arguments,request_tool,request_input,allowed_input", [
    ({"tool_name": "Bash", "input": {"command": "ls"}}, "Bash", {"command": "ls"}, {"command": "ls"}),
    ({"input": {"command": "ls"}}, "", {"command": "ls"}, {"command": "ls"}),
    ({"tool_name": "Bash"}, "Bash", {}, {}),
    ({"tool_name": None, "input": {}}, "None", {}, {}),  # quirk: str(None)
    ({"tool_name": 5, "input": {}}, "5", {}, {}),
    ({"tool_name": True, "input": {}}, "True", {}, {}),
    ({"tool_name": ["a"], "input": {}}, "['a']", {}, {}),  # (Python's repr of the value)
    ({"tool_name": "Bash", "input": [1, 2]}, "Bash", {}, {}),  # a non-object input becomes {}, in the request and in updatedInput
    ({"tool_name": "Bash", "input": "ls"}, "Bash", {}, {}),
    ({"tool_name": "Bash", "input": None}, "Bash", {}, {}),
    ({"tool_name": "Bash", "input": {}}, "Bash", {}, {}),
    ({"tool_name": "", "input": {"a": 1}}, "", {"a": 1}, {"a": 1}),
    ({}, "", {}, {}),
])
def test_approve_with_odd_arguments(mcp, bridge, arguments, request_tool, request_input, allowed_input):
    line, conn = answered(mcp, bridge, call(3, "approve", arguments), {"allow": True})
    assert conn.request == {"cmd": "permission", "tool": request_tool, "input": request_input, "run": TOKEN}
    assert line == text_result(3, decision(behavior="allow", updatedInput=allowed_input))


@pytest.mark.parametrize("params", [{"name": "approve"}, {"name": "approve", "arguments": None}, {"name": "approve", "arguments": [1]},
                                    {"name": "approve", "arguments": "x"}, {"name": "approve", "arguments": 5}])
def test_approve_without_usable_arguments_asks_about_nothing(mcp, bridge, params):
    mcp.send({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": params})
    conn = bridge.wait_conn()
    assert conn.request == {"cmd": "permission", "tool": "", "input": {}, "run": TOKEN}
    conn.answer({"allow": True})
    assert mcp.line() == text_result(3, decision(behavior="allow", updatedInput={}))


def test_the_request_line_is_exactly_one_line(mcp, bridge):
    mcp.send(approve(3, "Bash", {"command": "a\nb\r\nc\u2028d\x00e"}))
    conn = bridge.wait_conn()
    assert conn.raw.count(b"\n") == 1 and conn.raw.endswith(b"\n") and b"\\n" in conn.raw and b"\\u2028" in conn.raw and b"\\u0000" in conn.raw
    conn.answer({"allow": False})
    mcp.line()


def test_the_run_token_is_the_environments(start, bridge):
    m = start(run="tok\u00e9n 1")
    m.send(approve(1))
    conn = bridge.wait_conn()
    assert conn.raw.endswith(b'"run": "tok\\u00e9n 1"}\n')
    conn.answer({"allow": False})
    m.line()


def test_without_a_run_token_the_run_is_an_empty_string(start, bridge):
    m = start(run=None)
    m.send(approve(1))
    conn = bridge.wait_conn()
    assert conn.raw.endswith(b'"run": ""}\n')
    conn.answer({"allow": False})
    m.line()


# --- blocking, concurrency, no half-close --------------------------------------------------------------------------------------------------

def test_approve_waits_for_the_bridge_and_keeps_the_socket_open(mcp, bridge):
    mcp.send(approve(3))
    conn = bridge.wait_conn()
    mcp.silent(1.5)  # nothing comes back while the owner has not answered
    assert not conn.eof, "the server closed or half-closed its end while waiting (S4: the bridge would withdraw the request)"
    assert conn.extra == b""  # (and wrote nothing after the request line)
    # meanwhile the server answers other requests
    assert mcp.rpc({"jsonrpc": "2.0", "id": 4, "method": "ping"}) == {"jsonrpc": "2.0", "id": 4, "result": {}}
    assert mcp.rpc({"jsonrpc": "2.0", "id": 5, "method": "tools/list"})["id"] == 5
    conn.answer({"allow": True})
    assert json.loads(mcp.line())["id"] == 3


def test_it_is_still_waiting_after_a_few_seconds(mcp, bridge):
    """The wait is 1800 s in permission_mcp.py (`WAIT`, no override). Real time cannot be used: this checks that three seconds
    pass without an answer, an error, a closed connection or a write on it. (A Rust server must wait as long; propose an
    override variable so the end of the wait can be tested.)"""
    mcp.send(approve(3))
    conn = bridge.wait_conn()
    mcp.silent(3.0)
    assert not conn.eof and conn.extra == b"" and mcp.p.poll() is None
    conn.answer({"allow": False, "message": "late"})
    assert mcp.line() == text_result(3, decision(behavior="deny", message="late"))


def test_calls_are_answered_independently_and_in_the_order_the_bridge_answers(mcp, bridge):
    mcp.send(approve(10, "Bash", {"command": "first"}))
    first = bridge.wait_conn(1)
    mcp.send(approve(11, "Bash", {"command": "second"}))
    second = bridge.wait_conn(2)
    assert first.request["input"] == {"command": "first"} and second.request["input"] == {"command": "second"}
    second.answer({"allow": False, "message": "no to the second"})
    assert mcp.line() == text_result(11, decision(behavior="deny", message="no to the second"))
    mcp.silent(0.3)  # (the first is still open)
    assert not first.eof
    first.answer({"allow": True})
    assert mcp.line() == text_result(10, decision(behavior="allow", updatedInput={"command": "first"}))


def test_each_call_is_its_own_connection(mcp, bridge):
    for n in (1, 2, 3):
        line, conn = answered(mcp, bridge, approve(n), {"allow": True}, n=n)
        assert json.loads(line)["id"] == n
    assert len(bridge.conns) == 3


# --- install_system_packages -----------------------------------------------------------------------------------------------------------

def test_install_sends_the_packages_request_and_returns_the_text(mcp, bridge):
    mcp.send(call(6, "install_system_packages", {"packages": ["ffmpeg", "librsvg2-bin"], "reason": "to convert \u00e9 images"}))
    conn = bridge.wait_conn()
    assert conn.raw == (b'{"cmd": "packages", "packages": ["ffmpeg", "librsvg2-bin"], "reason": "to convert \\u00e9 images", "run": "'
                        + TOKEN.encode() + b'"}\n')
    conn.answer({"ok": True, "text": "Installed: ffmpeg, librsvg2-bin \u2713"})
    assert mcp.line() == text_result(6, "Installed: ffmpeg, librsvg2-bin \u2713", False)
    assert "\\u2713" in text_result(6, "\u2713")  # (the line itself is ASCII)


@pytest.mark.parametrize("reply,text,is_error", [
    ({"ok": True, "text": "done"}, "done", False),
    ({"ok": False, "text": "The owner rejected the installation."}, "The owner rejected the installation.", True),
    ({"ok": True}, "", False),  # quirk: a success without text is an empty text
    ({"ok": False}, "", True),
    ({}, "", True),
    ({"text": "no ok key"}, "no ok key", True),
    ({"error": "No answer in 10 min; not installed."}, "No answer in 10 min; not installed.", True),
    ({"error": "e", "ok": True, "text": "t"}, "e", True),  # (an error wins over everything)
    ({"error": "", "ok": True, "text": "t"}, "t", False),  # (an empty error is none)
    ({"error": None, "ok": True, "text": "t"}, "t", False),
    ({"ok": 1, "text": "truthy"}, "truthy", False),
    ({"ok": "", "text": "falsy"}, "falsy", True),
])
def test_install_results(mcp, bridge, reply, text, is_error):
    line, _ = answered(mcp, bridge, call(6, "install_system_packages", {"packages": ["a"], "reason": "r"}), reply)
    assert line == text_result(6, text, is_error)


@pytest.mark.parametrize("reply", [None, b"[1]\n", b"null\n", b'"x"\n'])
def test_install_without_a_usable_reply(mcp, bridge, reply):
    line, _ = answered(mcp, bridge, call(6, "install_system_packages", {"packages": ["a"], "reason": "r"}), reply)
    assert line == text_result(6, "", True)


def test_install_with_an_unparseable_reply(mcp, bridge):
    line, _ = answered(mcp, bridge, call(6, "install_system_packages", {"packages": ["a"], "reason": "r"}), b"nope\n")
    (item,) = json.loads(line)["result"]["content"]
    assert item["text"].startswith("the bridge didn't answer (") and json.loads(line)["result"]["isError"] is True


@pytest.mark.parametrize("arguments,sent", [
    ({"packages": ["a"], "reason": "r"}, {"packages": ["a"], "reason": "r"}),
    ({"packages": ["a"]}, {"packages": ["a"], "reason": ""}),
    ({"packages": ["a"], "reason": None}, {"packages": ["a"], "reason": "None"}),  # quirk: str(None)
    ({"packages": ["a"], "reason": 5}, {"packages": ["a"], "reason": "5"}),
    ({"packages": [], "reason": "r"}, {"packages": [], "reason": "r"}),  # (no minItems check: the bridge refuses it)
    ({"packages": ["a"] * 12, "reason": "r"}, {"packages": ["a"] * 12, "reason": "r"}),  # (nor maxItems)
    ({"packages": ["Not A Package", ""], "reason": "r"}, {"packages": ["Not A Package", ""], "reason": "r"}),  # (nor the name rules)
])
def test_install_forwards_what_it_is_given(mcp, bridge, arguments, sent):
    line, conn = answered(mcp, bridge, call(6, "install_system_packages", arguments), {"ok": True, "text": "ok"})
    assert conn.request == {"cmd": "packages", **sent, "run": TOKEN}
    assert list(conn.request) == ["cmd", "packages", "reason", "run"]
    assert line == text_result(6, "ok")


@pytest.mark.parametrize("arguments", [{}, {"reason": "r"}, {"packages": "ffmpeg", "reason": "r"}, {"packages": None}, {"packages": ["a", 1]},
                                       {"packages": [None]}, {"packages": [["a"]]}, {"packages": {"a": 1}}, {"packages": 5}])
def test_install_with_bad_packages_never_reaches_the_bridge(mcp, bridge, arguments):
    mcp.send(call(6, "install_system_packages", arguments))
    assert mcp.line() == text_result(6, "packages must be a list of package names", True)
    assert bridge.conns == []


@pytest.mark.parametrize("name,text", [("nope", "unknown tool nope"), ("", "unknown tool "), ("Approve", "unknown tool Approve"),
                                       ("mcp__ampi__approve", "unknown tool mcp__ampi__approve"), (5, "unknown tool 5"),
                                       (None, "unknown tool None"), ("approve ", "unknown tool approve "), ("\u00e9", "unknown tool \u00e9")])
def test_an_unknown_tool_is_an_error_result(mcp, bridge, name, text):
    mcp.send({"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": {"name": name, "arguments": {}}})
    assert mcp.line() == text_result(8, text, True)
    assert bridge.conns == []


def test_a_call_without_params_is_an_unknown_tool(mcp):
    mcp.send({"jsonrpc": "2.0", "id": 8, "method": "tools/call"})
    assert mcp.line() == text_result(8, "unknown tool ", True)
    mcp.send({"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {}})
    assert mcp.line() == text_result(9, "unknown tool ", True)


def test_quirk_a_call_without_an_id_is_still_answered_with_a_null_id(mcp, bridge):
    mcp.send({"jsonrpc": "2.0", "method": "tools/call", "params": {"name": "nope"}})
    assert mcp.line() == text_result(None, "unknown tool nope", True)


def test_quirk_a_call_whose_params_are_not_an_object_is_never_answered(mcp):
    """Python's worker thread dies with an AttributeError (outside its try), so no answer comes: claude would wait. Not a
    behaviour to copy on purpose; pinned so a port makes the choice knowingly. The server itself goes on."""
    mcp.send({"jsonrpc": "2.0", "id": 8, "method": "tools/call", "params": [1]})
    mcp.silent(1.0)
    assert mcp.rpc({"jsonrpc": "2.0", "id": 9, "method": "ping"}) == {"jsonrpc": "2.0", "id": 9, "result": {}}


# --- the socket is missing, refusing, or closes ---------------------------------------------------------------------------------------------

def deny(mid: int, reason: str) -> str:
    return text_result(mid, decision(behavior="deny", message=f"the bridge didn't answer ({reason})"))


def test_a_missing_socket_is_a_deny_with_the_os_error_text(start, ct):
    m = start(str(ct.root / "gone.sock"))
    m.send(approve(1))
    assert m.line() == deny(1, "[Errno 2] No such file or directory")
    m.send(call(2, "install_system_packages", {"packages": ["a"], "reason": "r"}))
    assert m.line() == text_result(2, "the bridge didn't answer ([Errno 2] No such file or directory)", True)


def test_a_socket_nobody_listens_on_is_refused(start, ct):
    dead = socket.socket(socket.AF_UNIX)
    dead.bind(str(ct.sock("dead.sock")))  # (bound, never listening: the file exists, connect is refused)
    try:
        m = start(str(ct.root / "dead.sock"))
        m.send(approve(1))
        assert m.line() == deny(1, "[Errno 111] Connection refused")
        m.send(call(2, "install_system_packages", {"packages": ["a"], "reason": "r"}))
        assert m.line() == text_result(2, "the bridge didn't answer ([Errno 111] Connection refused)", True)
    finally:
        dead.close()


def test_a_regular_file_is_refused_too(start, ct):
    (ct.root / "plain").write_text("x")
    m = start(str(ct.root / "plain"))
    m.send(approve(1))
    assert m.line() == deny(1, "[Errno 111] Connection refused")


def test_an_empty_or_unset_socket_path_is_invalid_argument(start):
    m = start("")
    m.send(approve(1))
    assert m.line() == deny(1, "[Errno 22] Invalid argument")
    m.send(call(2, "install_system_packages", {"packages": ["a"], "reason": "r"}))
    assert m.line() == text_result(2, "the bridge didn't answer ([Errno 22] Invalid argument)", True)


def test_an_unset_socket_variable_is_the_same_as_empty(ct):
    env = ct.env(AMPI_RUN=TOKEN)
    env.pop("AMPI_PERMISSION_SOCKET", None)
    m = Mcp(ct, env)
    try:
        m.send(approve(1))
        assert m.line() == deny(1, "[Errno 22] Invalid argument")
    finally:
        m.cleanup()


def test_a_path_that_is_too_long(start):
    m = start("/" + "x" * 200)
    m.send(approve(1))
    assert m.line() == deny(1, "AF_UNIX path too long")


@pytest.mark.skipif(os.geteuid() == 0, reason="root can connect to a socket whatever its mode")
def test_a_socket_the_user_may_not_open(start, ct, bridge):
    os.chmod(bridge.path, 0o000)
    m = start()
    m.send(approve(1))
    assert m.line() == deny(1, "[Errno 13] Permission denied")


def test_the_server_survives_a_failed_call_and_serves_the_next(start, ct):
    m = start(str(ct.root / "gone.sock"))
    for n in (1, 2, 3):
        m.send(approve(n))
        assert m.line() == deny(n, "[Errno 2] No such file or directory")
    assert m.rpc({"jsonrpc": "2.0", "id": 9, "method": "ping"})["id"] == 9


def test_the_bridge_closing_without_a_reply_is_a_deny(mcp, bridge):
    line, _ = answered(mcp, bridge, approve(3), None)
    assert line == text_result(3, decision(behavior="deny", message="Not approved."))


def test_the_bridge_closing_in_the_middle_of_a_line(mcp, bridge):
    mcp.send(approve(3))
    conn = bridge.wait_conn()
    conn.answer(b'{"allow": tr')
    conn.close()
    msg = json.loads(mcp.line())
    d = json.loads(msg["result"]["content"][0]["text"])
    assert d["behavior"] == "deny" and d["message"].startswith("the bridge didn't answer (") and msg["id"] == 3


# --- the end of the conversation ----------------------------------------------------------------------------------------------------------------

def test_stdin_eof_ends_an_idle_server_with_exit_code_0(start):
    m = start()
    assert m.rpc({"jsonrpc": "2.0", "id": 1, "method": "ping"})["id"] == 1
    m.close_stdin()
    assert m.exit_code(10) == 0
    assert m.q.get(timeout=2) is None  # (stdout closed, nothing more written)


def test_stdin_eof_without_any_input_exits_0(start):
    m = start()
    m.close_stdin()
    assert m.exit_code(10) == 0


def test_stdin_eof_with_a_call_pending_ends_the_server_and_closes_the_socket(mcp, bridge):
    """Claude going away (/cancel, timeout) closes the MCP server's stdin: the server exits at once, without an answer, and the
    bridge sees its connection close, which withdraws the owner's request."""
    mcp.send(approve(3))
    conn = bridge.wait_conn()
    assert not conn.eof
    mcp.close_stdin()
    assert mcp.exit_code(10) == 0
    wait_until(lambda: conn.eof, 5, "the permission socket to close")
    assert mcp.q.get(timeout=2) is None  # (no answer was written)


def test_a_signal_closes_the_socket_too(mcp, bridge):
    """Claude is killed (SIGTERM, then the MCP child): the connection closes, the request is withdrawn."""
    mcp.send(approve(3))
    conn = bridge.wait_conn()
    mcp.p.send_signal(signal.SIGTERM)
    mcp.exit_code(10)
    wait_until(lambda: conn.eof, 5, "the permission socket to close")


def test_a_last_line_without_a_newline_before_eof_is_still_handled(start):
    m = start()
    m.raw(b'{"id": 1, "method": "ping"}')
    m.close_stdin()
    assert m.reply() == {"jsonrpc": "2.0", "id": 1, "result": {}}
    assert m.exit_code(10) == 0
