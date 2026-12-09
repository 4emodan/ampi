"""MCP contract: the social server (`social`: the `instagram` and `threads` commands as MCP tools), Python only.

Social stays Python (docs/rust/stage2-bridge.md S7, option B recommended), so this file tests `assistant_bridge.social_mcp` as it is
and nothing swaps it for another implementation. It is here so that the day social moves, the behaviour is already pinned.

Faked: the commands themselves. `social_mcp` calls `ampi_tools.client.instagram_main` and `threads_main` in process, so the server is
started as `python -I -c <wrapper>`: the wrapper puts a fake `ampi_tools.client` into `sys.modules` and then runs the real module
(`runpy.run_module("assistant_bridge.social_mcp", run_name="__main__")`), i.e. the very `main()` claude would start with
`-I -m assistant_bridge.social_mcp`. The fake commands act on their first argument (see FAKE).

Pinned: the response lines byte for byte, `AMPI_SOCIAL_TOOLS` filtering, the result text rules (`out + err-if-failed`, stripped,
else "failed" / "Done."), the exception text `"{name} failed (ExcName)"` (never the exception's own text), argument validation.
"""

from __future__ import annotations

import json
import queue
import signal
import subprocess
import sys
import threading

import pytest

TOOL_DESCRIPTION = "Runs the `{name}` command with these arguments (one per list item, no shell), e.g. [\"feed\", \"-n\", \"10\"]; [\"--help\"] lists what it can do."

FAKE = '''
import os, sys, types
def run(name, args):
    a = args[0]
    if a == "ok":
        print("hello from " + name)
        return 0
    if a == "none":
        print("returns None")
        return None
    if a == "empty":
        return 0
    if a == "fail":
        print("partial out")
        print("the error text", file=sys.stderr)
        return 1
    if a == "fail-quiet":
        return 2
    if a == "fail-err-only":
        print("only on stderr", file=sys.stderr)
        return 3
    if a == "ok-with-err":
        print("out")
        print("err is dropped on success", file=sys.stderr)
        return 0
    if a == "exit-str":
        raise SystemExit("usage: " + name + " <command>")
    if a == "exit-0":
        raise SystemExit(0)
    if a == "exit-none":
        raise SystemExit()
    if a == "exit-3":
        raise SystemExit(3)
    if a == "exit-str-after-out":
        print("before exit")
        raise SystemExit("bye")
    if a == "boom":
        raise RuntimeError("secret detail that must not leak")
    if a == "keyerror":
        raise KeyError("x")
    if a == "origin":
        print(os.environ.get("AMPI_ORIGIN", "(unset)"))
        return 0
    if a == "echo":
        print(name + " " + " ".join(args))
        return 0
    if a == "unicode":
        print("caf\\u00e9 \\U0001F600")
        return 0
    if a == "padded":
        print("  \\n\\n  text  \\n\\n")
        return 0
    if a == "whitespace":
        print("  \\n \\t ")
        return 0
    if a == "big":
        print("x" * 300000)
        return 0
    if a == "code-true":
        return True
    if a == "code-str":
        return "oops"
    return 0
client = types.ModuleType("ampi_tools.client")
client.instagram_main = lambda args: run("instagram", args)
client.threads_main = lambda args: run("threads", args)
sys.modules["ampi_tools.client"] = client
import runpy
runpy.run_module("assistant_bridge.social_mcp", run_name="__main__")
'''

PROTOCOL = "2025-06-18"
INITIALIZE_LINE = ('{"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}}, '
                   '"serverInfo": {"name": "social", "version": "1"}}}')


def tool_line(mid: int, names: list[str]) -> str:
    tools = [{"name": n, "description": TOOL_DESCRIPTION.format(name=n),
              "inputSchema": {"type": "object", "required": ["args"], "additionalProperties": False,
                              "properties": {"args": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 30}}}}
             for n in names]
    return json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"tools": tools}})


def text_result(mid, text: str, is_error: bool) -> str:
    return json.dumps({"jsonrpc": "2.0", "id": mid, "result": {"content": [{"type": "text", "text": text}], "isError": is_error}})


def call(mid, name, args) -> dict:
    return {"jsonrpc": "2.0", "id": mid, "method": "tools/call", "params": {"name": name, "arguments": {"args": args}}}


class Social:
    def __init__(self, ct, tools: str | None):
        env = ct.env(**({"AMPI_SOCIAL_TOOLS": tools} if tools is not None else {}))
        self.p = subprocess.Popen([sys.executable, "-I", "-c", FAKE], env=env, cwd=ct.root, stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)
        self.q: queue.Queue = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        for raw in iter(self.p.stdout.readline, b""):
            self.q.put(raw)
        self.q.put(None)

    def raw(self, data: bytes) -> None:
        self.p.stdin.write(data)
        self.p.stdin.flush()

    def send(self, msg: dict) -> None:
        self.raw((json.dumps(msg) + "\n").encode())

    def line(self, timeout: float = 10.0) -> str:
        raw = self.q.get(timeout=timeout)
        assert raw is not None and raw.endswith(b"\n"), raw
        return raw[:-1].decode()

    def rpc(self, msg: dict) -> str:
        self.send(msg)
        return self.line()

    def silent(self, seconds: float = 0.5) -> None:
        try:
            raw = self.q.get(timeout=seconds)
        except queue.Empty:
            assert self.p.poll() is None
            return
        raise AssertionError(f"unexpected output: {raw!r}")

    def stop(self) -> None:
        if self.p.poll() is None:
            self.p.kill()
        self.p.wait()
        self.p.stdin.close()
        self.p.stdout.close()


@pytest.fixture
def start(ct):
    made: list[Social] = []

    def go(tools: str | None = "instagram,threads") -> Social:
        s = Social(ct, tools)
        made.append(s)
        return s
    yield go
    for s in made:
        s.stop()


def test_initialize_and_the_two_tools(start):
    s = start()
    assert s.rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": PROTOCOL}}) == INITIALIZE_LINE
    assert s.rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}) == tool_line(2, ["instagram", "threads"])


def test_the_tools_list_line_is_pinned_literally(start):
    """(Not computed: the schema as text, so a rewrite cannot change both sides at once.)"""
    line = start("instagram").rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
    assert line == (
        '{"jsonrpc": "2.0", "id": 2, "result": {"tools": [{"name": "instagram", "description": "Runs the `instagram` command with these '
        'arguments (one per list item, no shell), e.g. [\\"feed\\", \\"-n\\", \\"10\\"]; [\\"--help\\"] lists what it can do.", '
        '"inputSchema": {"type": "object", "required": ["args"], "additionalProperties": false, "properties": {"args": {"type": '
        '"array", "items": {"type": "string"}, "minItems": 1, "maxItems": 30}}}}]}}')


@pytest.mark.parametrize("env,offered", [
    ("instagram,threads", ["instagram", "threads"]),
    ("threads,instagram", ["instagram", "threads"]),  # (the server's own order, not the variable's)
    ("instagram", ["instagram"]),
    ("threads", ["threads"]),
    ("", []),
    (None, []),
    ("instagram,instagram", ["instagram"]),
    ("instagram, threads", ["instagram"]),  # quirk: no stripping, " threads" is not a name
    ("Instagram,THREADS", []),
    ("instagram;threads", []),
    ("other,threads", ["threads"]),
    ("instagramx", []),
])
def test_ampi_social_tools_selects_the_tools(start, env, offered):
    s = start(env)
    assert s.rpc({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}) == tool_line(2, offered)
    for name in ("instagram", "threads"):
        line = s.rpc(call(3, name, ["ok"]))
        if name in offered:
            assert line == text_result(3, f"hello from {name}", False)
        else:
            assert line == text_result(3, f"unknown tool {name}", True)  # (a tool that is not offered does not exist)


@pytest.mark.parametrize("arg,text,is_error", [
    ("ok", "hello from instagram", False),
    ("none", "returns None", False),
    ("empty", "Done.", False),  # no output and success
    ("whitespace", "Done.", False),
    ("padded", "text", False),  # stripped
    ("ok-with-err", "out", False),  # stderr is dropped on success
    ("fail", "partial out\nthe error text", True),  # stdout then stderr, stripped
    ("fail-quiet", "failed", True),
    ("fail-err-only", "only on stderr", True),
    ("exit-str", "usage: instagram <command>", True),  # SystemExit(str): the text goes to stderr, the code is 'truthy'
    ("exit-0", "Done.", False),
    ("exit-none", "Done.", False),
    ("exit-3", "failed", True),
    ("exit-str-after-out", "before exit\nbye", True),
    ("boom", "instagram failed (RuntimeError)", True),  # never the exception's own text
    ("keyerror", "instagram failed (KeyError)", True),
    ("unicode", "café \U0001F600", False),
    ("code-true", "failed", True),  # (True is not in (0, None))
    ("code-str", "failed", True),
    ("origin", "forwarded:social", False),  # the server sets AMPI_ORIGIN for the commands
    ("echo", "instagram echo", False),
])
def test_result_text_rules(start, arg, text, is_error):
    s = start()
    assert s.rpc(call(4, "instagram", [arg])) == text_result(4, text, is_error)


def test_the_arguments_reach_the_command_in_order(start):
    assert start().rpc(call(4, "threads", ["echo", "-n", "10", "a b", "é", ""])) == text_result(4, "threads echo -n 10 a b é", False)


def test_a_large_output_is_returned_whole(start):
    assert start().rpc(call(4, "instagram", ["big"])) == text_result(4, "x" * 300000, False)


def test_output_is_ascii_escaped(start):
    line = start().rpc(call(4, "instagram", ["unicode"]))
    assert line.isascii() and "\\u00e9" in line and "\\ud83d\\ude00" in line


@pytest.mark.parametrize("args", [
    [], "ok", None, 5, {"a": "ok"}, [1], ["ok", 2], [None], [["ok"]], ["ok"] * 31, ["x" * 5001], ["ok", "x" * 5001], [True],
])
def test_bad_arguments(start, args):
    assert start().rpc(call(4, "instagram", args)) == text_result(4, "args must be a list of texts", True)


@pytest.mark.parametrize("args", [["ok"] * 30, ["ok"] + ["x" * 5000] * 2, ["ok", "é" * 5000]])
def test_the_limits_are_inclusive(start, args):
    line = start().rpc(call(4, "instagram", args))
    assert json.loads(line)["result"]["isError"] is False


def test_arguments_of_the_wrong_shape_are_args_none(start):
    s = start()
    for params in ({"name": "instagram"}, {"name": "instagram", "arguments": None}, {"name": "instagram", "arguments": [1]},
                   {"name": "instagram", "arguments": {}}, {"name": "instagram", "arguments": {"args": []}}):
        assert s.rpc({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": params}) == text_result(4, "args must be a list of texts", True)


@pytest.mark.parametrize("params", [{}, {"arguments": {"args": ["ok"]}}, {"name": "nope", "arguments": {"args": ["ok"]}},
                                    {"name": 5}, {"name": None}, {"name": "browse", "arguments": {"args": ["ok"]}}])
def test_an_unknown_tool(start, params):
    name = str(params.get("name", ""))
    assert start().rpc({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": params}) == text_result(4, f"unknown tool {name}", True)


def test_a_call_without_params(start):
    assert start().rpc({"jsonrpc": "2.0", "id": 4, "method": "tools/call"}) == text_result(4, "unknown tool ", True)


@pytest.mark.parametrize("method", ["ping", "resources/list", "prompts/list", "x/list", "/list"])
def test_ping_and_lists(start, method):
    assert start().rpc({"jsonrpc": "2.0", "id": 5, "method": method}) == '{"jsonrpc": "2.0", "id": 5, "result": {}}'


@pytest.mark.parametrize("method", ["foo", "server/discover", "resources/read", "tools/callx", ""])
def test_unknown_methods(start, method):
    assert start().rpc({"jsonrpc": "2.0", "id": 5, "method": method}) == (
        '{"jsonrpc": "2.0", "id": 5, "error": {"code": -32601, "message": "method not found"}}')


def test_a_request_without_a_method(start):
    assert start().rpc({"jsonrpc": "2.0", "id": 5}) == '{"jsonrpc": "2.0", "id": 5, "error": {"code": -32601, "message": "method not found"}}'


def test_any_message_without_an_id_gets_no_answer(start):
    """Unlike the permission server, this one answers nothing without an id, `initialize` and `tools/list` included."""
    s = start()
    for method in ("initialize", "tools/list", "tools/call", "ping", "notifications/initialized", "foo"):
        s.send({"jsonrpc": "2.0", "method": method, "params": {"name": "instagram", "arguments": {"args": ["ok"]}}})
        s.send({"jsonrpc": "2.0", "id": None, "method": method})
    s.silent()
    assert s.rpc({"jsonrpc": "2.0", "id": 9, "method": "ping"}) == '{"jsonrpc": "2.0", "id": 9, "result": {}}'


@pytest.mark.parametrize("mid", ["abc", 0, 1.5, {"a": 1}, True])
def test_the_id_is_echoed_as_it_came(start, mid):
    assert start().rpc({"jsonrpc": "2.0", "id": mid, "method": "ping"}) == json.dumps({"jsonrpc": "2.0", "id": mid, "result": {}})


@pytest.mark.parametrize("version,echoed", [("2025-06-18", "2025-06-18"), ("2024-11-05", "2024-11-05"), ("", PROTOCOL), (None, PROTOCOL)])
def test_initialize_echoes_the_clients_version(start, version, echoed):
    line = start().rpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": version}})
    assert json.loads(line)["result"]["protocolVersion"] == echoed


def test_garbage_lines_are_skipped(start):
    s = start()
    for junk in (b"\n", b"  \n", b"not json\n", b"[1]\n", b"5\n", b'"x"\n', b"null\n", b"{}\n", b"\xff\n"):
        s.raw(junk)
    s.silent()
    s.raw(b'  {"jsonrpc": "2.0", "id": 9, "method": "ping"}  \r\n')  # (json.loads allows the spaces and the CR)
    assert s.line() == '{"jsonrpc": "2.0", "id": 9, "result": {}}'


def test_calls_are_answered_one_at_a_time_in_order(start):
    s = start()
    s.send(call(1, "instagram", ["ok"]))
    s.send(call(2, "threads", ["ok"]))
    s.send({"jsonrpc": "2.0", "id": 3, "method": "ping"})
    assert [json.loads(s.line())["id"] for _ in range(3)] == [1, 2, 3]


def test_stdin_eof_exits_0(start):
    s = start()
    s.p.stdin.close()
    assert s.p.wait(10) == 0
    assert s.q.get(timeout=2) is None


def test_the_origin_is_set_whatever_the_environment(ct):
    """`main()` sets AMPI_ORIGIN=forwarded:social for the commands, over any value the server was started with."""
    env = ct.env(AMPI_SOCIAL_TOOLS="instagram", AMPI_ORIGIN="private")
    p = subprocess.Popen([sys.executable, "-I", "-c", FAKE], env=env, cwd=ct.root, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        p.stdin.write((json.dumps(call(1, "instagram", ["origin"])) + "\n").encode())
        p.stdin.flush()
        assert p.stdout.readline().decode().rstrip("\n") == text_result(1, "forwarded:social", False)
    finally:
        p.send_signal(signal.SIGKILL)
        p.wait()
        p.stdin.close()
        p.stdout.close()
