"""Smoke tests of the harness itself: each fake and helper does what the contract tests will rely on."""

from __future__ import annotations

import hashlib
import json
import os
import socket
import sys
import threading
import time

import httpx
import pytest
from contract.fakes.device_agent import MAX_LINE, WOLT
from contract.fakes.tools_socket import CLOSE
from contract.harness import Proc, wait_until

TOKEN = "123456:fake-token"
OWNER = 111


def exchange(path, payload: bytes, timeout: float = 5.0) -> bytes:
    """Sends bytes to a Unix socket and reads until the other side closes."""
    with socket.socket(socket.AF_UNIX) as s:
        s.settimeout(timeout)
        s.connect(str(path))
        s.sendall(payload)
        raw = b""
        try:
            while part := s.recv(65536):
                raw += part
        except (ConnectionResetError, BrokenPipeError):
            pass
        return raw


def ask(path, request: dict) -> dict:
    return json.loads(exchange(path, json.dumps(request).encode() + b"\n"))


def run(ct, argv, **env) -> tuple[int, str]:
    proc = ct.start(argv, "cmd", env=ct.env(**ct.fake_tool_env, **env))
    code = proc.wait_exit()
    return code, proc.stdout_text()


# --- the process helper -------------------------------------------------------------------------------------

def test_proc_waits_for_stderr_and_stops_with_sigterm(ct):
    code = "import sys, time; print('ready now', file=sys.stderr, flush=True); time.sleep(60)"
    proc = ct.start([sys.executable, "-c", code], "sleeper")
    proc.wait_stderr(r"ready \w+")
    assert proc.stop() == -15


def test_proc_wait_for_fails_fast_when_the_process_exits(ct):
    proc = ct.start([sys.executable, "-c", "import sys; print('boom', file=sys.stderr); sys.exit(3)"], "dies")
    with pytest.raises(AssertionError, match="exited with 3"):
        proc.wait_for(lambda: False, timeout=5, what="never")


def test_proc_wait_socket_and_environment(ct):
    path = ct.sock("probe.sock")
    code = ("import os, socket, sys; s = socket.socket(socket.AF_UNIX); s.bind(sys.argv[1]); s.listen(); "
            "c, _ = s.accept(); c.sendall(repr(sorted(os.environ)).encode()); c.close()")
    proc = ct.start([sys.executable, "-c", code, str(path)], "env-probe")
    proc.wait_socket(path)
    env = ct.env()
    assert env["HOME"] == str(ct.home) and env["RUNTIME_DIRECTORY"] == str(ct.runtime_dir)
    assert env["PATH"].split(os.pathsep)[0].endswith("fakes/bin")
    assert env["HTTPS_PROXY"].startswith("http://127.0.0.1:") and env["NO_PROXY"] == "127.0.0.1,localhost"
    assert "AMPI_CT_ADB_STATE" not in env and "AMPI_CT_ADB_STATE" in ct.env(**ct.fake_tool_env)
    assert "ANTHROPIC_API_KEY" not in env


# --- the fake Telegram Bot API ------------------------------------------------------------------------------

@pytest.fixture
def api(tg, monkeypatch):
    """An httpx client that trusts the fake only through SSL_CERT_FILE, as the bridge does."""
    monkeypatch.setenv("SSL_CERT_FILE", str(tg.ca_file))
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    with httpx.Client(base_url=f"{tg.url}/bot{TOKEN}", timeout=15) as client:
        yield client


def test_telegram_fake_answers_getme_over_tls(tg, api):
    body = api.post("/getMe", json={}).json()
    assert body["ok"] and body["result"]["username"] == "fake_bot" and body["result"]["id"] == 123456
    assert [c.method for c in tg.calls()] == ["getMe"]


def _openssl_text(path) -> str:
    import subprocess
    return subprocess.run(["openssl", "x509", "-noout", "-text", "-in", str(path)], check=True, capture_output=True, text=True).stdout


def test_telegram_fake_presents_a_leaf_signed_by_a_separate_ca(tg):
    """The chain a client that is strict about CA certificates accepts (rustls-webpki: CaUsedAsEndEntity): SSL_CERT_FILE names
    a CA certificate, the server presents another one, a leaf (CA:FALSE, serverAuth, the SANs) signed by it."""
    import ssl
    import subprocess
    assert tg.ca_file != tg.cert_file
    ca, leaf = _openssl_text(tg.ca_file), _openssl_text(tg.cert_file)
    assert "CA:TRUE" in ca and "CA:FALSE" in leaf and "CA:TRUE" not in leaf
    assert "TLS Web Server Authentication" in leaf and "IP Address:127.0.0.1" in leaf and "DNS:localhost" in leaf
    assert "Certificate Sign" in ca and "Certificate Sign" not in leaf
    assert "CN = Ampi contract test CA" in ca and "CN = localhost" in leaf  # (different subjects)
    subprocess.run(["openssl", "verify", "-x509_strict", "-purpose", "sslserver", "-CAfile", str(tg.ca_file), str(tg.cert_file)],
                   check=True, capture_output=True)
    host, port = tg.url.removeprefix("https://").split(":")
    served = ssl.get_server_certificate((host, int(port)))  # (PEM of what the server really presents)
    assert served.strip() == tg.cert_file.read_text().strip()


def test_telegram_fake_is_not_trusted_without_its_certificate(tg, monkeypatch):
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    with pytest.raises(httpx.ConnectError):
        httpx.post(f"{tg.url}/bot{TOKEN}/getMe", json={})


def test_telegram_fake_scripted_faults(tg, api):
    tg.fail_429("sendMessage", retry_after=1)
    r = api.post("/sendMessage", json={"chat_id": OWNER, "text": "a"})
    assert r.status_code == 429 and r.json()["parameters"] == {"retry_after": 1}
    assert api.post("/sendMessage", json={"chat_id": OWNER, "text": "a"}).json()["ok"]  # used up

    tg.fail_400("sendMessage", "Bad Request: can't parse entities", when=lambda c: c.params.get("parse_mode") == "HTML")
    r = api.post("/sendMessage", json={"chat_id": OWNER, "text": "<b>", "parse_mode": "HTML"})
    assert r.status_code == 400 and "can't parse entities" in r.json()["description"]
    assert api.post("/sendMessage", json={"chat_id": OWNER, "text": "<b>"}).json()["ok"]  # plain text goes through

    tg.fail_500("getMe")
    assert api.post("/getMe", json={}).status_code == 500
    assert [c.status for c in tg.calls("sendMessage")] == [429, 200, 400, 200]


def test_telegram_fake_drops_a_connection(tg, api):
    tg.drop_connection("getMe")
    with pytest.raises(httpx.TransportError):
        api.post("/getMe", json={})
    assert api.post("/getMe", json={}).json()["ok"]


def test_telegram_fake_get_updates_offsets_and_long_poll(tg, api):
    first = tg.push_private(TOKEN, OWNER, "one")
    second = tg.push_topic(TOKEN, OWNER, 7, "two")
    got = api.post("/getUpdates", json={"timeout": 0, "allowed_updates": ["message"]}).json()["result"]
    assert [u["update_id"] for u in got] == [first["update_id"], second["update_id"]]
    assert got[1]["message"]["message_thread_id"] == 7 and got[0]["message"]["chat"]["type"] == "private"
    assert tg.calls("getUpdates")[0].params["allowed_updates"] == ["message"]

    # the offset confirms what is below it
    got = api.post("/getUpdates", json={"offset": second["update_id"], "timeout": 0}).json()["result"]
    assert [u["update_id"] for u in got] == [second["update_id"]]
    assert [u["update_id"] for u in tg.pending(TOKEN)] == [second["update_id"]]
    assert api.post("/getUpdates", json={"offset": second["update_id"] + 1, "timeout": 0}).json()["result"] == []

    # a long poll is woken by a push
    threading.Timer(0.3, tg.push_callback, args=(TOKEN, OWNER, 1001, "ap:1:x")).start()
    started = time.monotonic()
    got = api.post("/getUpdates", json={"offset": second["update_id"] + 1, "timeout": 8}).json()["result"]
    assert time.monotonic() - started < 5
    assert got[0]["callback_query"]["data"] == "ap:1:x" and got[0]["callback_query"]["message"]["message_id"] == 1001

    # ... and gives up empty when nothing comes
    assert api.post("/getUpdates", json={"offset": got[0]["update_id"] + 1, "timeout": 1}).json()["result"] == []


def test_telegram_fake_group_message_and_other_tokens_are_separate(tg, api):
    tg.push_group(TOKEN, -100123, OWNER, "hi all", thread_id=4)
    assert api.post("/getUpdates", json={"timeout": 0}).json()["result"][0]["message"]["chat"]["id"] == -100123
    other = httpx.post(f"{tg.url}/bot999:other/getUpdates", json={"timeout": 0}, timeout=15).json()
    assert other["result"] == []


def test_telegram_fake_methods_files_and_multipart(tg, api):
    sent = api.post("/sendMessage", json={"chat_id": OWNER, "text": "x", "message_thread_id": 7,
                                          "reply_markup": {"inline_keyboard": [[{"text": "ok", "callback_data": "d"}]]}})
    msg = sent.json()["result"]
    assert msg["message_thread_id"] == 7 and msg["text"] == "x" and msg["message_id"] > 1000
    assert api.post("/createForumTopic", json={"chat_id": OWNER, "name": "n"}).json()["result"]["name"] == "n"
    for method in ("setMyCommands", "answerCallbackQuery", "sendChatAction", "setMessageReaction", "deleteMessage"):
        assert api.post(f"/{method}", json={}).json()["result"] is True
    assert api.post("/noSuchMethod", json={}).status_code == 404

    r = api.post("/sendDocument", data={"chat_id": str(OWNER), "message_thread_id": "7"},
                 files={"document": ("a.txt", b"hello")})
    assert r.json()["ok"]
    call = tg.calls("sendDocument")[0]
    assert call.params["chat_id"] == str(OWNER) and call.files["document"] == ("a.txt", b"hello")

    assert api.post("/getFile", json={"file_id": "nope"}).status_code == 400
    tg.add_file("F1", "documents/file_1.txt", b"bytes")
    info = api.post("/getFile", json={"file_id": "F1"}).json()["result"]
    assert info["file_path"] == "documents/file_1.txt" and info["file_size"] == 5
    assert api.get(f"{tg.url}/file/bot{TOKEN}/{info['file_path']}").content == b"bytes"
    assert api.get(f"{tg.url}/file/bot{TOKEN}/nothing").status_code == 404


def test_telegram_fake_wait_call(tg, api):
    threading.Timer(0.2, lambda: api.post("/sendChatAction", json={"chat_id": OWNER, "action": "typing"})).start()
    assert tg.wait_call("sendChatAction", token=TOKEN).params["action"] == "typing"
    with pytest.raises(AssertionError, match="never got call 1 of getMe"):
        tg.wait_call("getMe", timeout=0.2)


def test_bridge_check_reaches_the_fake_through_the_telegram_api_key(ct, tg, targets):
    """The seam end to end: the real bridge's --check with telegram_api, SSL_CERT_FILE and fake claude."""
    config = ct.root / "config.toml"
    config.write_text(f"""
claude_command = {json.dumps(ct.fake_claude)}
db_path = "{ct.root}/bridge.sqlite3"
telegram_api = "{tg.url}"

[[profiles]]
name = "personal"
bot_token_env = "TG_TOKEN"
owner_ids = [{OWNER}]
workspace = "{ct.root}/workspace"
""", encoding="utf-8")
    proc = ct.start([*targets.bridge, "--config", str(config), "--check"], "bridge", env=ct.env(TG_TOKEN=TOKEN))
    assert proc.wait_exit(30) == 0, proc.stderr_tail()
    out = proc.stdout_text()
    assert "claude CLI: 0.0.0 (fake claude)" in out and "profile personal: bot @fake_bot" in out and out.rstrip().endswith("OK")
    assert [c.method for c in tg.calls()] == ["getMe"]
    assert ct.claude_calls()[0]["args"] == ["--version"]


# --- the fake tools socket --------------------------------------------------------------------------------

def test_tools_socket_records_peer_and_answers_from_the_table(tools_sock, ct):
    assert ask(tools_sock.path, {"cmd": "runs.register", "pid": 5}) == {"ok": True}  # the default
    tools_sock.on("web.login", lambda req, seen: {"ok": True, "data": {"echo": req["user"], "pid": seen.pid}})
    tools_sock.on("hub.state", {"ok": False, "error": "nope"})
    assert ask(tools_sock.path, {"cmd": "web.login", "user": "u"}) == {"ok": True, "data": {"echo": "u", "pid": os.getpid()}}
    assert ask(tools_sock.path, {"cmd": "hub.state"}) == {"ok": False, "error": "nope"}
    seen = tools_sock.wait_request("runs.register")
    assert seen.request == {"cmd": "runs.register", "pid": 5}
    assert (seen.pid, seen.uid, seen.gid) == (os.getpid(), os.getuid(), os.getgid())

    tools_sock.on("hub.close", CLOSE)
    assert exchange(tools_sock.path, b'{"cmd": "hub.close"}\n') == b""
    assert exchange(tools_sock.path, b"not json\n") == b'{"ok": true}\n'
    assert tools_sock.seen()[-1].request is None and tools_sock.seen()[-1].raw == b"not json"


def test_tools_socket_sees_the_pid_of_another_process(ct, tools_sock):
    code = ("import json, socket, sys; s = socket.socket(socket.AF_UNIX); s.connect(sys.argv[1]); "
            "s.sendall(b'{\"cmd\": \"hi\"}\\n'); s.recv(100)")
    proc = ct.start([sys.executable, "-c", code, str(tools_sock.path)], "client")
    assert tools_sock.wait_request("hi").pid == proc.pid
    assert proc.wait_exit() == 0


# --- fake systemctl ---------------------------------------------------------------------------------------

def test_fake_systemctl_answers_from_the_map(ct):
    ct.set_systemctl({"claude-assistant.service": 4242})
    show = ["systemctl", "show", "-p", "MainPID", "--value"]
    assert run(ct, [*show, "claude-assistant.service"]) == (0, "4242\n")
    assert run(ct, [*show, "other.service"]) == (0, "0\n")
    ct.set_systemctl({"other.service": 9})  # changed while nothing restarts
    assert run(ct, [*show, "other.service"]) == (0, "9\n")
    assert run(ct, ["systemctl", "restart", "x"])[0] == 1
    assert run(ct, [*show[:-1], "x"])[0] == 1


# --- sd_activate ------------------------------------------------------------------------------------------

def test_sd_activate_hands_over_fd_3_and_listen_pid(ct):
    path = ct.sock("activated.sock")
    code = ("import json, os, socket; s = socket.socket(fileno=3); c, _ = s.accept(); "
            "c.sendall(json.dumps({'pid': os.getpid(), 'listen_pid': os.environ['LISTEN_PID'], "
            "'fds': os.environ['LISTEN_FDS']}).encode()); c.close()")
    proc = ct.start(ct.activated(path, [sys.executable, "-c", code]), "activated")
    wait_until(lambda: path.exists(), what="the activation socket")
    got = json.loads(exchange(path, b"hello\n"))
    assert got == {"pid": proc.pid, "listen_pid": str(proc.pid), "fds": "1"}  # exec kept the pid
    assert oct(path.stat().st_mode & 0o777) == "0o660"
    assert proc.wait_exit() == 0


# --- fake adb ---------------------------------------------------------------------------------------------

def test_fake_adb_phone_and_call_log(ct, tmp_path):
    ct.set_adb_state()
    code, out = run(ct, ["adb", "devices", "-l"])
    assert code == 0 and out.splitlines()[1].startswith("28A1XY0042  device usb:1-1 product:oriole model:Pixel_6")
    assert run(ct, ["adb", "forward", "--list"]) == (0, "")
    assert run(ct, ["adb", "-s", "OTHER", "shell", "getprop x"])[0] == 1

    s = ["adb", "-s", "28A1XY0042"]
    assert run(ct, [*s, "shell", "getprop a; getprop b"]) == (0, "Google\nPixel 6\n16\n36\n2026-10-05\n")
    assert run(ct, [*s, "shell", "dumpsys account"])[1].endswith("  Accounts: 0\n")
    assert run(ct, [*s, "shell", "pm path app.ampi.device"]) == (0, "")
    assert run(ct, [*s, "shell", "dumpsys device_policy"])[1] == "Current Device Policy Manager state:\n"

    apk = tmp_path / "a.apk"
    apk.write_bytes(b"the build")
    assert run(ct, [*s, "install", "-r", "-t", str(apk)]) == (0, "Performing Streamed Install\nSuccess\n")
    path = "/data/app/~~Bm==/app.ampi.device-OD==/base.apk"
    assert run(ct, [*s, "shell", "pm path app.ampi.device"]) == (0, f"package:{path}\n")
    assert run(ct, [*s, "shell", f"sha256sum {path}"])[1] == f"{hashlib.sha256(b'the build').hexdigest()}  {path}\n"
    assert run(ct, [*s, "shell", "dpm set-device-owner app.ampi.device/.Admin"])[0] == 0
    assert "app.ampi.device/app.ampi.device.Admin" in run(ct, [*s, "shell", "dumpsys device_policy"])[1]
    assert run(ct, [*s, "forward", "tcp:7310", "localabstract:ampi-device"]) == (0, "")
    assert run(ct, ["adb", "forward", "--list"]) == (0, "28A1XY0042 tcp:7310 localabstract:ampi-device\n")
    assert run(ct, [*s, "shell", "settings put secure enabled_accessibility_services a/b"])[0] == 0
    assert run(ct, [*s, "shell", "settings get secure enabled_accessibility_services"]) == (0, "a/b\n")

    assert ct.adb_state_now()["owner"] == "app.ampi.device"
    assert ct.adb_calls()[0] == ["devices", "-l"] and ct.adb_calls()[-1][-1].endswith("enabled_accessibility_services")


def test_fake_adb_refusals_and_state(ct):
    ct.set_adb_state(accounts=2, state="unauthorized", refuse_owner="java.lang.IllegalStateException: accounts")
    assert " unauthorized " in run(ct, ["adb", "devices", "-l"])[1]
    assert run(ct, ["adb", "-s", "28A1XY0042", "shell", "dumpsys account"])[1].endswith("Accounts: 2\n")
    code, out = run(ct, ["adb", "-s", "28A1XY0042", "shell", "dpm set-device-owner app.ampi.device/.Admin"])
    assert code == 255 and "IllegalStateException" in out
    assert run(ct, ["adb", "-s", "28A1XY0042", "shell", "rm -rf /"])[0] == 1


# --- fake device agent ------------------------------------------------------------------------------------

def test_device_agent_framing_and_replies(device_agent):
    path = device_agent.path
    state = ask(path, {"cmd": "state"})
    assert state["ok"] and state["data"]["app"] == WOLT and state["data"]["owner"] is True
    assert ask(path, {"cmd": "layout"})["data"]["windows"][1]["app"] == WOLT
    assert ask(path, {"cmd": "nonsense"}) == {"ok": False, "error": "bad_request"}
    assert ask(path, {"cmd": "at"}) == {"ok": False, "error": "bad_request"}  # a missing field
    assert exchange(path, b"[1]\n") == b'{"ok": false, "error": "bad_request"}\n'
    assert exchange(path, b"not json\n") == b'{"ok": false, "error": "bad_request"}\n'
    assert ask(path, {"cmd": "at", "x": 500, "y": 2050}) == {"ok": True, "data": {"app": WOLT, "label": "Add to order"}}
    assert [c["cmd"] for c in device_agent.calls()] == ["state", "layout", "nonsense", "at", "at"][:5]


def test_device_agent_line_limit_closes_without_an_answer(device_agent):
    pad = MAX_LINE - len(json.dumps({"cmd": "state", "pad": ""}))
    just_fits = json.dumps({"cmd": "state", "pad": "x" * pad}).encode()
    assert len(just_fits) == MAX_LINE and json.loads(exchange(device_agent.path, just_fits + b"\n"))["ok"]
    assert exchange(device_agent.path, just_fits + b"x\n") == b""  # one byte over (Hands.readLine)
    assert ask(device_agent.path, {"cmd": "state"})["ok"]  # and the agent goes on


def test_device_agent_until_refuses_late_requests(device_agent):
    path, now = device_agent.path, int(time.time() * 1000)
    assert ask(path, {"cmd": "layout", "until": now - 1000}) == {"ok": False, "error": "late"}
    assert ask(path, {"cmd": "layout", "until": now + 60_000})["ok"]
    assert ask(path, {"cmd": "state", "until": now - 1000})["ok"]  # state, apps, info and stop never refuse as late
    assert ask(path, {"cmd": "tap", "app": WOLT, "x": 500, "y": 2050, "until": now - 1000})["error"] == "late"


def test_device_agent_checks_app_and_expected_label(device_agent):
    path = device_agent.path
    tap = {"cmd": "tap", "app": WOLT, "x": 500, "y": 2050}
    assert ask(path, {**tap, "expect": "Add to order"}) == {"ok": True, "data": {"done": True}}
    assert ask(path, {**tap, "expect": "Remove"})["error"] == "changed"
    assert ask(path, {**tap, "app": "com.other"})["error"] == "app_changed"
    assert ask(path, {**tap, "app": "app.ampi.device"})["error"] == "own_app"
    assert ask(path, {**tap, "x": 50, "y": 50})["error"] == "system_ui"
    device_agent.guarded.add(WOLT)
    assert ask(path, tap)["error"] == "guarded"
    assert ask(path, {"cmd": "screenshot"})["error"] == "guarded"


def test_device_agent_stop_and_scripted_refusals(device_agent):
    path = device_agent.path
    device_agent.refuse("screenshot", "too_soon")
    assert ask(path, {"cmd": "screenshot"})["error"] == "too_soon"
    assert ask(path, {"cmd": "screenshot"})["data"]["width"] == 720
    assert ask(path, {"cmd": "remove", "app": "com.android.settings"})["error"] == "system_app"
    assert ask(path, {"cmd": "remove", "app": "com.nothing.here"})["error"] == "no_app"
    assert ask(path, {"cmd": "open", "app": WOLT, "link": "intent://x"})["error"] == "no_link"
    assert ask(path, {"cmd": "stop"}) == {"ok": True, "data": {"stopped": True}}
    assert ask(path, {"cmd": "layout"})["error"] == "stopped"
    assert ask(path, {"cmd": "state"})["data"]["stopped"] is True


# --- fake claude ------------------------------------------------------------------------------------------

def test_fake_claude_version_and_empty_stdin(ct):
    proc = ct.start([*ct.fake_claude, "--version"], "claude-version")
    assert proc.wait_exit() == 0 and proc.stdout_text() == "0.0.0 (fake claude)\n"
    proc = ct.start([*ct.fake_claude, "-p"], "claude-empty-stdin")  # stdin is /dev/null: no waiting
    assert proc.wait_exit() == 0 and json.loads(proc.stdout_text())["result"] == "echo: "


def test_fake_claude_env_names_never_values(ct):
    secret = "s3cret-value"
    env = ct.env(ANTHROPIC_API_KEY=secret, CLAUDE_CODE_X=secret, GH_TOKEN=secret, SOME_KEY=secret, MY_SECRET=secret,
                 AMPI_ORIGIN="private", AMPI_TOOLS_SOCKET="/x", UNRELATED=secret, TOKEN_NOT=secret)
    proc = ct.start([*ct.fake_claude, "-p"], "claude-env", env=env)
    assert proc.wait_exit() == 0
    (line,) = ct.claude_calls()
    assert line["env_names"] == ["AMPI_ORIGIN", "AMPI_TOOLS_SOCKET", "ANTHROPIC_API_KEY", "CLAUDE_CODE_X", "GH_TOKEN",
                                 "MY_SECRET", "SOME_KEY"]
    assert secret not in json.dumps(line) and line["origin"] == "private" and line["env_has_api_key"] is True


def test_fake_claude_script_mode(ct, tools_sock):
    tools_sock.on("runs.register", {"ok": True, "data": {"origin": "private"}})
    script = ct.root / "script.json"
    script.write_text(json.dumps([
        {"socket": "AMPI_TOOLS_SOCKET", "send": {"cmd": "runs.register", "pid": 1}},
        {"socket": "$AMPI_TOOLS_SOCKET", "send": "raw text"},
        {"socket": "/nonexistent/sock", "send": {}},
        {"run": [sys.executable, "-c", "import sys; print('out'); print('err', file=sys.stderr); sys.exit(4)"]},
        {"run": ["/nonexistent/binary"]},
        {"nothing": 1},
    ]))
    env = ct.env(FAKE_CLAUDE_SCRIPT=script, AMPI_TOOLS_SOCKET=tools_sock.path)
    proc = ct.start([*ct.fake_claude, "-p"], "claude-script", env=env, stdin=True)
    proc.popen.stdin.write(b"the prompt")
    proc.popen.stdin.close()
    assert proc.wait_exit() == 0
    assert json.loads(proc.stdout_text())["result"] == "echo: the prompt"
    results = ct.claude_calls()[0]["script"]
    assert results[0]["reply"] == {"ok": True, "data": {"origin": "private"}}
    assert results[1]["reply"] == {"ok": True}  # the default answer to a line that is not JSON
    assert "error" in results[2]
    assert (results[3]["rc"], results[3]["stdout"], results[3]["stderr"]) == (4, "out\n", "err\n")
    assert "error" in results[4] and "error" in results[5]
    assert [s.raw for s in tools_sock.seen()][1] == b"raw text"
    assert tools_sock.seen()[0].pid == proc.pid


def test_fake_claude_modes_still_behave(ct):
    env = ct.env(FAKE_CLAUDE_MODE="missing")
    proc = ct.start([*ct.fake_claude, "-p", "--resume", "abc"], "claude-missing", env=env)
    assert proc.wait_exit() == 1 and "No conversation found" in proc.stderr_text()
    assert isinstance(proc, Proc)
