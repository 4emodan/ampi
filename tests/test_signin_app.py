"""Signing in to an app on Ampi's phone: the channel from ampi-signin to Ampi Device (real TLS against a fake Ampi Device),
the service's part, the tool and its command line, and pairing the two (needs openssl)."""

import asyncio
import base64
import json
import socket
import ssl
import struct
import time

import pytest

from ampi_phone import admin, hands, signin
from ampi_tools import client, ops_device, ops_signin, permissions
from ampi_tools import watch_spec as ws
from ampi_tools.ops import Approvals, Policy, Services, validate
from ampi_tools.server import Daemon
from ampi_tools.todoist import ToolError

from test_phone_gateway import OPENSSL, make_cert

PW = "s3cret pa&ss"
ME = "me@x.example"


@pytest.fixture(scope="module")
def certs(tmp_path_factory):
    if OPENSSL is None:
        pytest.skip("needs openssl")
    d = tmp_path_factory.mktemp("certs")
    return d, {n: make_cert(d, n, f"/CN={n}") for n in ("si", "device", "stranger", "si2")}


@pytest.fixture
def conf(certs, tmp_path):
    """ampi-signin's folder, paired with Ampi Device."""
    d, ders = certs
    for ext in ("key", "crt"):
        (tmp_path / f"server.{ext}").write_bytes((d / f"si.{ext}").read_bytes())
    (tmp_path / "hands.json").write_text(json.dumps({"cert": base64.b64encode(ders["device"]).decode(), "added": "x"}))
    return tmp_path


class Device:
    """Ampi Device's side of the channel (Vault.step): a TLS client that pins ampi-signin, answers one request, then closes."""

    def __init__(self, certs, cert="device", pinned="si", answer=None):
        self.d, self.ders = certs
        self.cert, self.pinned = cert, pinned
        self.answer = answer or (lambda m: {"ok": True, "pressed": m.get("press") is True})
        self.reqs, self.got, self.tls, self.ch = [], [], None, None
        self.wire = b""  # everything that crossed the hub, both ways

    def start(self, ch):
        c = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        c.check_hostname, c.verify_mode = False, ssl.CERT_NONE
        c.minimum_version = ssl.TLSVersion.TLSv1_3
        c.load_cert_chain(self.d / f"{self.cert}.crt", self.d / f"{self.cert}.key")
        self.i, self.o = ssl.MemoryBIO(), ssl.MemoryBIO()
        self.tls, self.ch, self.buf, self.done = c.wrap_bio(self.i, self.o), ch, b"", False

    def __call__(self, req, deadline):
        assert deadline > time.monotonic()
        self.reqs.append({k: v for k, v in req.items() if k != "tls"})
        if req.get("new"):
            self.start(req["ch"])
        if self.tls is None or req["ch"] != self.ch:
            raise hands.Refused("no_channel")
        data = base64.b64decode(req["tls"])
        self.wire += data
        self.i.write(data)
        try:
            self.tls.do_handshake()
            if self.tls.getpeercert(True) != self.ders[self.pinned]:
                self.tls = None
                raise hands.Refused("untrusted")
            if not self.done:
                try:
                    while part := self.tls.read(4096):
                        self.buf += part
                except ssl.SSLWantReadError:
                    pass
                if len(self.buf) >= 4 and len(self.buf) >= 4 + struct.unpack(">I", self.buf[:4])[0]:
                    msg = json.loads(self.buf[4:])
                    self.got.append(msg)
                    body = json.dumps(self.answer(msg)).encode()
                    self.tls.write(struct.pack(">I", len(body)) + body)
                    self.done = True
                    try:
                        self.tls.unwrap()
                    except ssl.SSLWantReadError:
                        pass
        except ssl.SSLWantReadError:
            pass
        except ssl.SSLZeroReturnError:
            pass
        except ssl.SSLError:
            pass  # the alert goes back as it is
        out = self.o.read()
        self.wire += out
        return {"tls": base64.b64encode(out).decode()}


def later(s=30):
    return time.monotonic() + s


# --- the channel ---------------------------------------------------------------------------------------------------


def test_a_login_goes_in_and_nothing_of_it_is_readable_on_the_way(conf, certs):
    dev = Device(certs)
    r = hands.fill(conf, "instagram", {"user": ME, "secret": PW, "press": True}, later(), dev)
    assert r == {"ok": True, "pressed": True}
    assert dev.got == [{"op": "fill", "app": "instagram", "user": ME, "secret": PW, "press": True}]
    assert dev.reqs[0]["new"] is True and all("new" not in q for q in dev.reqs[1:])
    assert {q["cmd"] for q in dev.reqs} == {"vault"} and len({q["ch"] for q in dev.reqs}) == 1
    assert PW.encode() not in dev.wire and ME.encode() not in dev.wire


def test_a_code(conf, certs):
    dev = Device(certs)
    r = hands.fill(conf, "threads", {"code": "123456", "press": False}, later(), dev)
    assert r == {"ok": True, "pressed": False}
    assert dev.got == [{"op": "code", "app": "threads", "code": "123456", "press": False}]


def test_each_channel_is_new(conf, certs):
    dev = Device(certs)
    for _ in range(2):
        assert hands.fill(conf, "instagram", {"user": ME, "secret": PW, "press": True}, later(), dev)["ok"]
    assert len({q["ch"] for q in dev.reqs}) == 2


@pytest.mark.parametrize("error,code", [("not_front", "not_front"), ("covered", "covered"), ("listeners", "listeners"),
                                        ("form", "form"), ("something new", "failed"), (7, "failed")])
def test_ampi_device_says_no(conf, certs, error, code):
    dev = Device(certs, answer=lambda m: {"ok": False, "error": error})
    assert hands.fill(conf, "instagram", {"user": ME, "secret": PW, "press": True}, later(), dev) == {"ok": False, "error": code}


def test_only_the_pinned_device_gets_in(conf, certs):
    dev = Device(certs, cert="stranger")
    with pytest.raises(hands.Refused) as e:
        hands.fill(conf, "instagram", {"user": ME, "secret": PW, "press": True}, later(), dev)
    assert e.value.code == "untrusted" and not dev.got


def test_the_device_only_trusts_its_own_signin_service(conf, certs):
    dev = Device(certs, pinned="si2")
    with pytest.raises(hands.Refused) as e:
        hands.fill(conf, "instagram", {"user": ME, "secret": PW, "press": True}, later(), dev)
    assert e.value.code == "untrusted" and not dev.got


def test_not_paired(conf, certs):
    (conf / "hands.json").unlink()
    with pytest.raises(hands.Refused) as e:
        hands.fill(conf, "instagram", {"user": ME, "secret": PW}, later(), Device(certs))
    assert e.value.code == "no_pin"


@pytest.mark.parametrize("reply", [{"tls": "!!not base64"}, {"tls": 5}, {}, {"tls": ""}, {"tls": "A" * 30000}])
def test_nonsense_from_the_link(conf, certs, reply):
    with pytest.raises(hands.Refused) as e:
        hands.fill(conf, "instagram", {"user": ME, "secret": PW}, later(), lambda req, deadline: reply)
    assert e.value.code in ("failed", "untrusted")


def test_the_link_goes_away(conf, certs):
    def call(req, deadline):
        raise hands.Refused("offline")
    with pytest.raises(hands.Refused) as e:
        hands.fill(conf, "instagram", {"user": ME, "secret": PW}, later(), call)
    assert e.value.code == "offline"


def test_pair_code():
    a = hands.pair_code(b"one", b"two")
    assert len(a) == 23 and a.count(" ") == 3 and a == hands.pair_code(b"one", b"two")
    assert a != hands.pair_code(b"two", b"one") and a != hands.pair_code(b"one", b"three")


@pytest.mark.skipif(not hasattr(socket, "AF_UNIX"), reason="Unix sockets")
@pytest.mark.parametrize("line,out", [(b'{"ok": true, "data": {"tls": "AA=="}}\n', {"tls": "AA=="}),
                                      (b'{"ok": false, "error": "stopped"}\n', "stopped"),
                                      (b'{"ok": false, "error": "rm -rf"}\n', "failed"),
                                      (b'[1]\n', "failed"), (b'nope\n', "failed"), (b'', "offline")])
def test_device_call(tmp_path, line, out):
    import threading
    path = str(tmp_path / "d.sock")
    srv = socket.socket(socket.AF_UNIX)
    srv.bind(path)
    srv.listen()
    seen = []

    def serve():
        c, _ = srv.accept()
        with c:
            seen.append(c.makefile().readline())
            c.sendall(line)
    t = threading.Thread(target=serve, daemon=True)
    t.start()
    try:
        if isinstance(out, dict):
            assert hands.device_call({"cmd": "vault_cert"}, later(5), path) == out
        else:
            with pytest.raises(hands.Refused) as e:
                hands.device_call({"cmd": "vault_cert"}, later(5), path)
            assert e.value.code == out
    finally:
        t.join(5)
        srv.close()
    req = json.loads(seen[0])
    assert req["cmd"] == "vault_cert" and req["until"] > time.time() * 1000


def test_device_call_late_or_absent(tmp_path):
    with pytest.raises(hands.Refused) as e:
        hands.device_call({}, time.monotonic() - 1, str(tmp_path / "none"))
    assert e.value.code == "late"
    if hasattr(socket, "AF_UNIX"):
        with pytest.raises(hands.Refused) as e:
            hands.device_call({}, later(2), str(tmp_path / "none"))
        assert e.value.code == "offline"


# --- what the owner's phone sends ---------------------------------------------------------------------------------


def test_an_app_login_is_only_for_apps():
    r = {"ok": True, "user": ME, "secret": PW, "hosts": ["instagram.com"]}
    assert signin.login_of(r, "instagram.com", "app").secret == PW
    assert signin.login_of({**r, "code": "123456"}, "instagram.com", "app_code").code == "123456"
    assert signin.login_of({**r, "hosts": ["instagram.com", "example.com"]}, "instagram.com", "app") is None
    assert signin.login_of({**r, "hosts": ["example.com"]}, "example.com", "app") is None
    assert signin.login_of(r, "example.com", "app") is None
    assert signin.refused("instagram.com")  # never in a browser


@pytest.mark.parametrize("host,purpose,app", [("instagram.com", "app", ""), ("instagram.com", "fill", "instagram"),
                                              ("example.com", "app", "instagram"), ("instagram.com", "app", "tiktok")])
def test_asking_for_the_wrong_thing(host, purpose, app):
    assert signin.ask(host, None, purpose=purpose, app=app) == ("bad_request", None)


def test_an_app_site_is_refused_for_the_browser():
    assert signin.ask("instagram.com", None, purpose="fill") == ("refused_site", None)


# --- the service ------------------------------------------------------------------------------------------------------


class Asked:
    def __init__(self, reply=("ok", signin.Login(ME, PW, frozenset({"instagram.com"}), "654321"))):
        self.reply, self.calls = reply, []

    def __call__(self, host, conn, purpose="test", app=""):
        self.calls.append((host, purpose, app))
        return self.reply


class Typed:
    def __init__(self, reply=None, error=None):
        self.reply, self.error, self.calls = reply or {"ok": True, "pressed": True}, error, []

    def __call__(self, conf, app, values, deadline):
        self.calls.append((app, dict(values)))
        if self.error:
            raise hands.Refused(self.error)
        return self.reply


def svc(asked=None, typed=None):
    asked, typed = asked or Asked(), typed or Typed()
    return signin.Service(frozenset({9}), asked, hands_fill=typed), asked, typed


def test_the_service_types_a_login_into_an_app():
    s, asked, typed = svc()
    assert s.handle({"cmd": "app", "app": "threads", "press": True}, None) == {"ok": True, "code": "ok", "pressed": True}
    assert asked.calls == [("instagram.com", "app", "threads")]  # the site comes from the app, never from the caller
    assert typed.calls == [("threads", {"user": ME, "secret": PW, "press": True})]


def test_the_service_types_a_code():
    s, asked, typed = svc()
    r = s.handle({"cmd": "app_code", "app": "instagram", "host": "example.com"}, None)
    assert r["ok"] and asked.calls == [("instagram.com", "app_code", "instagram")]
    assert typed.calls == [("instagram", {"code": "654321", "press": False})]


@pytest.mark.parametrize("req", [{"cmd": "app"}, {"cmd": "app", "app": "tiktok"}, {"cmd": "app", "app": "instagram", "press": "yes"},
                                 {"cmd": "app_code", "app": ["instagram"]}])
def test_bad_requests(req):
    s, asked, typed = svc()
    assert s.handle(req, None) == {"ok": False, "code": "bad_request"}
    assert not asked.calls and not typed.calls


def test_the_owner_says_no():
    s, _, typed = svc(Asked(("declined", None)))
    assert s.handle({"cmd": "app", "app": "instagram"}, None) == {"ok": False, "code": "declined"}
    assert not typed.calls


@pytest.mark.parametrize("typed,code", [(Typed(error="offline"), "hands_offline"), (Typed(error="no_pin"), "hands_no_pin"),
                                        (Typed({"ok": False, "error": "covered"}), "hands_covered")])
def test_the_phone_says_no(typed, code):
    s, _, _ = svc(typed=typed)
    assert s.handle({"cmd": "app", "app": "instagram"}, None) == {"ok": False, "code": code}


def test_every_code_has_words():
    for c in hands.CODES | {"offline"}:
        assert "hands_" + c in ops_signin.WORDS, c
    from ampi_tools import ops_device
    assert "guarded" in ops_device.REFUSALS


# --- the tool ------------------------------------------------------------------------------------------------------


class FakeSignin:
    def __init__(self, reply):
        self.reply, self.calls = reply, []

    async def call(self, req, timeout=None):
        self.calls.append(req)
        return self.reply


def side():
    return ops_device.DeviceSide(type("C", (), {"lock": asyncio.Lock()})(), ops_device.DeviceRules())


def run_op(tmp_path, reply, op, args, origin="private"):
    svc = FakeSignin(reply)

    async def trusted(pid):
        return False
    services = Services(signin_client=svc)
    d = Daemon(services, Approvals(tmp_path / "a.sqlite3"), Policy(), trusted)
    services.device_side = side()  # (after: the daemon would read its modes)

    async def go():
        services.device_side.client.lock = asyncio.Lock()
        return await d.run(validate([{"op": op, "args": args}]), None, None, origin)
    try:
        r = asyncio.run(go())
    except ToolError as e:
        return svc, str(e)
    return svc, (r["error"] if r.get("ok") is False else r)


def test_the_tool(tmp_path):
    svc, r = run_op(tmp_path, {"ok": True, "code": "ok", "pressed": True}, "signin.app", {"signin_app": "Instagram", "press_button": True})
    assert svc.calls == [{"cmd": "app", "app": "instagram", "press": True}]
    assert "typed into Instagram" in r["text"] and "app-code instagram" in r["text"]
    svc, r = run_op(tmp_path, {"ok": True, "code": "ok", "pressed": False}, "signin.app_code", {"signin_app": "threads"})
    assert svc.calls == [{"cmd": "app_code", "app": "threads", "press": False}] and "not pressed" in r["text"]


def test_the_tool_says_why_not(tmp_path):
    _, r = run_op(tmp_path, {"ok": False, "code": "hands_not_front"}, "signin.app", {"signin_app": "instagram"})
    assert "no login was typed in: that app wasn't in front" in r
    _, r = run_op(tmp_path, {"ok": False, "code": "hands_offline"}, "signin.app", {"signin_app": "instagram"})
    assert "unclear: " in r


@pytest.mark.parametrize("args", [{"signin_app": "tiktok"}, {}, {"signin_app": "instagram", "press_button": "yes"}])
def test_the_tool_refuses_bad_arguments(tmp_path, args):
    svc, r = run_op(tmp_path, {"ok": True}, "signin.app", args)
    assert isinstance(r, str) and not svc.calls


def test_only_the_owners_chat(tmp_path):
    svc, r = run_op(tmp_path, {"ok": True}, "signin.app", {"signin_app": "instagram"}, origin="group:family")
    assert isinstance(r, str) and not svc.calls
    for op in ("signin.app", "signin.app_code"):
        assert op in ws.NOT_FOR_WATCHERS and op in permissions.NO_ASK and op in permissions.CHANGES


def test_the_command_line():
    p = client.signin_parser()
    assert client.signin_ops(p.parse_args(["app", "instagram", "--press"])) == [
        {"op": "signin.app", "args": {"signin_app": "instagram", "press_button": True}}]
    assert client.signin_ops(p.parse_args(["app-code", "threads"])) == [
        {"op": "signin.app_code", "args": {"signin_app": "threads"}}]


# --- pairing ----------------------------------------------------------------------------------------------------------


class Pairing:
    def __init__(self, ders, shown=None, pinned=True):
        self.ders, self.shown, self.pinned, self.calls = ders, shown, pinned, []

    def __call__(self, req, deadline):
        self.calls.append(req)
        if req["cmd"] == "vault_cert":
            return {"cert": base64.b64encode(self.ders["device"]).decode(), "pinned": self.pinned and len(self.calls) > 2}
        assert req["cmd"] == "vault_pin"
        return {"code": self.shown or hands.pair_code(base64.b64decode(req["cert"]), self.ders["device"])}


def test_pairing(conf, certs, capsys):
    (conf / "hands.json").unlink()
    _, ders = certs
    call = Pairing(ders)
    assert admin.hands_pair(conf, call, ask=lambda q: "yes") == "paired"
    assert hands.pinned(conf) == ders["device"]
    assert hands.pair_code(ders["si"], ders["device"]) in capsys.readouterr().out
    assert call.calls[1]["cert"] == base64.b64encode(ders["si"]).decode()


@pytest.mark.parametrize("kw,answer,why", [({"shown": "AAAAA BBBBB CCCCC DDDDD"}, "yes", "another code"),
                                           ({}, "no", "not confirmed"), ({"pinned": False}, "yes", "hasn't pinned")])
def test_pairing_refused(conf, certs, kw, answer, why):
    (conf / "hands.json").unlink()
    assert why in admin.hands_pair(conf, Pairing(certs[1], **kw), ask=lambda q: answer)
    assert not (conf / "hands.json").exists()
