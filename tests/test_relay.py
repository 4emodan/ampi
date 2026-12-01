"""The Ampi relay (src/ampi_relay): a phone reaches its box's gateway through it, with the phone's own mutual TLS inside.
Real TLS over loopback with throwaway certificates (needs the openssl command)."""

from __future__ import annotations

import asyncio
import json
import socket
import ssl
import struct
import subprocess

import pytest
from test_companion import JAVA, JAVAC, ROOT
from test_phone_gateway import OPENSSL, Running, make_cert, pair

from ampi_phone import gateway, trust
from ampi_relay import relay as rl
from ampi_relay.box import BoxConfig, BoxLink


@pytest.fixture(scope="module")
def tls(tmp_path_factory):
    if OPENSSL is None:
        pytest.skip("needs openssl")
    d = tmp_path_factory.mktemp("relaycerts")
    subprocess.run([OPENSSL, "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256", "-nodes", "-days", "30",
                    "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost", "-keyout", "relay.key", "-out",
                    "relay.crt"], cwd=d, check=True, capture_output=True)
    ders = {"server": make_cert(d, "server", "/CN=ampi-phone"), "a": make_cert(d, "a"), "stranger": make_cert(d, "stranger")}
    return d, ders


@pytest.fixture
def world(tls, tmp_path):
    d, ders = tls
    c = tmp_path / "conf"
    (c / "devices").mkdir(parents=True)
    for f in ("server.key", "server.crt"):
        (c / f).write_bytes((d / f).read_bytes())
    (c / "config.json").write_text('{"host": "ampi-box", "port": 1}')
    pair(c, "a", ders["a"])
    boxes = tmp_path / "boxes"
    box, key = rl.add(boxes, "home")
    return d, ders, c, boxes, box, key


class Up:
    """The relay, the gateway and the box's link, all on loopback."""

    def __init__(self, world, key=None, gateway_port=None):
        self.d, self.ders, self.conf, self.boxes, self.box, self.key = world
        self.wrong_key = key
        self.gateway_port = gateway_port  # another server than the phone gateway

    async def __aenter__(self):
        self.relay = rl.Relay(rl.Boxes(self.boxes), rl.tls_context(str(self.d / "relay.crt"), str(self.d / "relay.key")))
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.sock.setblocking(False)
        self.port = self.sock.getsockname()[1]
        self.tasks = [asyncio.create_task(self.relay.accept(self.sock))]
        self.gw = None if self.gateway_port else await Running(self.conf).__aenter__()
        self.link = BoxLink(BoxConfig(host="localhost", port=self.port, box=self.box, key=self.wrong_key or self.key,
                                      gateway=f"tcp:127.0.0.1:{self.gateway_port or self.gw.port}",
                                      cafile=str(self.d / "relay.crt")))
        self.tasks.append(asyncio.create_task(self.link.control()))
        for _ in range(200):
            if self.box in self.relay.online or self.tasks[-1].done():
                break
            await asyncio.sleep(0.01)
        return self

    async def __aexit__(self, *a):
        for t in self.tasks + list(self.relay._tasks) + list(self.link._tasks):
            t.cancel()
        await asyncio.gather(*self.tasks, *self.relay._tasks, *self.link._tasks, return_exceptions=True)
        if self.gw is not None:
            await self.gw.__aexit__()
        self.sock.close()

    def relay_ctx(self):
        return ssl.create_default_context(cafile=str(self.d / "relay.crt"))

    def phone_ctx(self, cert="a"):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE  # pinned below, as the app does
        ctx.minimum_version = ssl.TLSVersion.TLSv1_3
        ctx.load_cert_chain(self.d / f"{cert}.crt", self.d / f"{cert}.key")
        return ctx

    async def phone(self, box=None, cert="a"):
        """The companion: TLS to the relay, its line, then its own TLS with the gateway inside."""
        rd, wr = await asyncio.open_connection("localhost", self.port, ssl=self.relay_ctx(), server_hostname="localhost")
        wr.write(json.dumps({"v": 1, "phone": box or self.box}).encode() + b"\n")
        await wr.drain()
        answer = json.loads(await asyncio.wait_for(rd.readline(), 15))
        if not answer.get("ok"):
            wr.close()
            return answer, None, None
        await wr.start_tls(self.phone_ctx(cert), server_hostname="ampi-box")
        assert wr.get_extra_info("ssl_object").getpeercert(True) == self.ders["server"]
        n = struct.unpack(">I", await asyncio.wait_for(rd.readexactly(4), 5))[0]
        return json.loads(await rd.readexactly(n)), rd, wr


def test_a_phone_reaches_its_gateway_through_the_relay(world):
    async def go():
        async with Up(world) as up:
            welcome, rd, wr = await up.phone()
            assert welcome["t"] == "welcome"
            wr.write(gateway.frame({"t": "hello", "app": "0.1", "sdk": "36", "zone": "UTC", "warn": []}))
            await wr.drain()
            await up.gw.ready("a")
            got = await asyncio.gather(up.gw.gw.ask("status", {}), answer(rd, wr))
            assert got[0]["ok"] and up.relay.counts["joined"] == 1
            wr.close()

    async def answer(rd, wr):
        n = struct.unpack(">I", await asyncio.wait_for(rd.readexactly(4), 5))[0]
        m = json.loads(await rd.readexactly(n))
        wr.write(gateway.frame({"t": "res", "id": m["id"], "ok": True, "data": {}}))
        await wr.drain()

    asyncio.run(go())


def test_a_stranger_gets_through_the_relay_but_not_the_gateway(world):
    async def go():
        async with Up(world) as up:
            with pytest.raises((ConnectionError, asyncio.IncompleteReadError, ssl.SSLError, OSError)):
                await up.phone(cert="stranger")
            assert "a" not in up.gw.gw.links

    asyncio.run(go())


def test_an_unknown_box_is_simply_offline(world):
    async def go():
        async with Up(world) as up:
            answer, _, _ = await up.phone(box="a" * 20)
            assert answer == {"ok": False, "code": "offline"}

    asyncio.run(go())


def test_a_wrong_box_key_is_refused(world):
    async def go():
        async with Up(world, key="x" * 43) as up:
            assert up.box not in up.relay.online
            from ampi_relay.box import Refused
            with pytest.raises(Refused):
                await up.tasks[-1]
            answer, _, _ = await up.phone()
            assert answer["code"] == "offline"

    asyncio.run(go())


def test_a_removed_box_stops_at_once(world):
    _, _, _, boxes, box, key = world
    b = rl.Boxes(boxes)
    assert b.check(box, key) and not b.check(box, "y" * 43) and not b.check("z" * 20, key)
    assert rl.remove(boxes, box) and not b.check(box, key)
    assert key not in boxes.read_text() and rl.key_hash(key) not in boxes.read_text()


def test_box_data_needs_a_ticket_the_relay_gave(world):
    async def go():
        async with Up(world) as up:
            rd, wr = await asyncio.open_connection("localhost", up.port, ssl=up.relay_ctx(), server_hostname="localhost")
            wr.write(json.dumps({"v": 1, "box": up.box, "key": up.key, "ticket": "A" * 22}).encode() + b"\n")
            await wr.drain()
            assert await asyncio.wait_for(rd.read(100), 5) == b""  # closed without a word

    asyncio.run(go())


def test_limits():
    g = rl.Gate(clock=lambda: 0.0)
    assert all(g.enter("1.2.3.4") for _ in range(rl.PER_ADDR)) and not g.enter("1.2.3.4") and g.enter("5.6.7.8")
    assert rl.Gate.key("2001:db8::1") == rl.Gate.key("2001:db8:0:ff::2") == "2001:db8::/56"
    t = [0.0]
    g = rl.Gate(clock=lambda: t[0])
    for _ in range(rl.PER_ADDR_PER_MINUTE):
        assert g.enter("9.9.9.9")
        g.leave("9.9.9.9")
    assert not g.enter("9.9.9.9")
    t[0] = 61.0
    assert g.enter("9.9.9.9")


def test_a_flood_of_addresses_keeps_neither_boxes_nor_new_phones_out(monkeypatch):
    monkeypatch.setattr(rl, "RECENT_MAX", 50)
    g = rl.Gate(clock=lambda: 0.0)
    g.boxed("10.0.0.1")
    for i in range(rl.CONNECTIONS - rl.RESERVED):
        assert g.enter(f"198.51.{i // 250}.{i % 250}")  # every ordinary slot taken
    assert not g.enter("203.0.113.7") and g.enter("10.0.0.1")  # a box's address still gets in
    g2 = rl.Gate(clock=lambda: 0.0)
    for i in range(200):  # many addresses seen: the oldest are forgotten, nobody is refused for it
        assert g2.enter(f"100.64.{i // 250}.{i % 250}")
        g2.leave(f"100.64.{i // 250}.{i % 250}")
    assert len(g2.recent) <= 50


def test_the_box_counts_joins_before_they_start(world):
    _, _, _, _, box, key = world
    link = BoxLink(BoxConfig(host="localhost", port=1, box=box, key=key, gateway="tcp:127.0.0.1:1"))

    class Burst:
        def __init__(self):
            self.lines = [json.dumps({"open": f"{i:022d}"}).encode() + b"\n" for i in range(20)]

        async def readline(self):
            return self.lines.pop(0) if self.lines else b""

    async def go():
        async def opened(hello):
            return Burst(), type("W", (), {"transport": type("T", (), {"abort": lambda s: None})()})(), {"ok": True}

        link._open = opened
        started = []

        async def join(ticket, pair=False):
            started.append(ticket)
            await asyncio.sleep(0.05)
            link.joins -= 1

        link.join = join
        with pytest.raises(ConnectionError):
            await link.control()
        assert link.joins <= 8 and len(link._tasks) <= 8
        await asyncio.gather(*link._tasks, return_exceptions=True)
        return started

    assert len(asyncio.run(go())) == 8


def test_a_quiet_pair_ends():
    async def go():
        a_r, b_r = asyncio.StreamReader(), asyncio.StreamReader()

        class W:
            def __init__(self):
                self.transport = type("T", (), {"abort": lambda s: None})()

            def write(self, d): pass

            async def drain(self): pass

            def is_closing(self): return False

        await asyncio.wait_for(rl.splice(a_r, W(), b_r, W(), rl.Bucket(), idle=0.2), 3)

    asyncio.run(go())


def test_the_box_config_and_the_pairing_offer(world, tmp_path):
    _, _, c, _, box, key = world
    (tmp_path / "k").write_text(key + "\n")
    (tmp_path / "box.toml").write_text(f'relay = "relay.example.net:443"\nbox = "{box}"\nkey_file = "{(tmp_path / "k").as_posix()}"\n')
    conf = BoxConfig.load(tmp_path / "box.toml")
    assert conf.key == key and conf.gateway == "/run/ampi-phone-relay.sock"
    (c / "config.json").write_text(json.dumps({"host": "ampi-box", "port": 1, "relay": "relay.example.net:443", "box": box}))
    assert trust.load_config(c)["box"] == box
    (c / "config.json").write_text(json.dumps({"host": "ampi-box", "port": 1, "relay": "relay.example.net", "box": box}))
    with pytest.raises(ValueError):
        trust.load_config(c)


def test_the_apps_own_relay_code(world, tmp_path):
    """Relay.java (the companion's) through the real relay and box link, to a server with the gateway's kind of TLS."""
    if not (JAVAC and JAVA):
        pytest.skip("needs a JDK")
    d, ders, conf, *_ = world
    classes = tmp_path / "classes"
    src = ROOT / "src/app/ampi/companion"
    subprocess.run([JAVAC, "-encoding", "UTF-8", "--release", "17", "-d", str(classes), str(src / "Frames.java"),
                    str(src / "Relay.java"), str(src / "Tls.java"), str(ROOT / "test/app/ampi/companion/RelayTest.java")],
                   check=True)
    subprocess.run([OPENSSL, "pkcs12", "-export", "-inkey", "a.key", "-in", "a.crt", "-out", "a.p12", "-passout", "pass:test"],
                   cwd=d, check=True, capture_output=True)
    texts = ["{}", "é" * 20000, "x" * 60000]
    seen = []

    async def server(rd, wr):
        try:
            assert wr.get_extra_info("ssl_object").getpeercert(True) == ders["a"]
            for text in texts:
                b = text.encode()
                wr.write(struct.pack(">I", len(b)) + b)
                await wr.drain()
                n = struct.unpack(">I", await asyncio.wait_for(rd.readexactly(4), 10))[0]
                seen.append((await rd.readexactly(n)).decode() == text)
        finally:
            wr.close()

    async def go():
        ctx = trust.make_context([trust.Device("a", ders["a"])], conf)
        srv = await asyncio.start_server(server, "127.0.0.1", 0, ssl=ctx)
        async with srv, Up(world, gateway_port=srv.sockets[0].getsockname()[1]) as up:
            proc = await asyncio.create_subprocess_exec(
                JAVA, "-cp", str(classes), "app.ampi.companion.RelayTest", f"localhost:{up.port}", up.box,
                str(d / "relay.crt"), str(d / "a.p12"), str(d / "server.crt"), stdout=asyncio.subprocess.PIPE)
            out, _ = await asyncio.wait_for(proc.communicate(), 60)
            bad = await asyncio.create_subprocess_exec(
                JAVA, "-cp", str(classes), "app.ampi.companion.RelayTest", f"localhost:{up.port}", "b" * 20,
                str(d / "relay.crt"), str(d / "a.p12"), str(d / "server.crt"), stdout=asyncio.subprocess.PIPE)
            out_bad, _ = await asyncio.wait_for(bad.communicate(), 60)
            # Another name than the relay's certificate has (here: its address): not the relay.
            wrong = await asyncio.create_subprocess_exec(
                JAVA, "-cp", str(classes), "app.ampi.companion.RelayTest", f"127.0.0.1:{up.port}", up.box,
                str(d / "relay.crt"), str(d / "a.p12"), str(d / "server.crt"), stdout=asyncio.subprocess.PIPE)
            out_wrong, _ = await asyncio.wait_for(wrong.communicate(), 60)
            return out.decode().strip(), out_bad.decode().strip(), out_wrong.decode().strip()

    said, said_bad, said_wrong = asyncio.run(go())
    assert seen == [True, True, True] and said == "goodbye", said
    assert said_bad == "error Ampi's box isn't connected to the relay"
    assert said_wrong.startswith("error") and len(seen) == 3
