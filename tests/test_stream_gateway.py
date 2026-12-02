"""The screen channel: a fake phone, the real gateway, a caller on the control socket (TCP here), over loopback."""

import asyncio
import contextlib
import json
import socket
import ssl
import struct
import threading
import time

import pytest

from ampi_phone import gateway

from test_phone_gateway import OPENSSL, make_cert, pair


@pytest.fixture(scope="module")
def certs(tmp_path_factory):
    if OPENSSL is None:
        pytest.skip("needs openssl")
    d = tmp_path_factory.mktemp("certs")
    return d, {n: make_cert(d, n, f"/CN={n}") for n in ("gw", "phone")}


@pytest.fixture
def conf(certs, tmp_path):
    d, ders = certs
    c = tmp_path / "gw"
    (c / "devices").mkdir(parents=True)
    for ext in ("key", "crt"):
        (c / f"server.{ext}").write_bytes((d / f"gw.{ext}").read_bytes())
    (c / "config.json").write_text('{"host": "192.0.2.1", "port": 28471}')
    pair(c, "phone", ders["phone"])
    return c


@pytest.fixture(autouse=True)
def uid(monkeypatch):
    monkeypatch.setattr(gateway, "peer_uid", lambda w: 7)


class Server:
    def __init__(self, conf):
        self.conf, self.up = conf, threading.Event()

    def __enter__(self):
        self.thread = threading.Thread(target=lambda: asyncio.run(self._main()))
        self.thread.start()
        assert self.up.wait(10)
        return self

    def __exit__(self, *a):
        self.loop.call_soon_threadsafe(self.stop.set)
        self.thread.join(10)
        assert not self.thread.is_alive()

    async def _main(self):
        self.loop, self.stop, self.gw = asyncio.get_running_loop(), asyncio.Event(), gateway.Gateway(self.conf)
        public = socket.create_server(("127.0.0.1", 0))
        public.setblocking(False)
        self.port = public.getsockname()[1]
        accept = asyncio.create_task(self.gw.accept(public))
        server = await asyncio.start_server(lambda r, w: self.gw.control_connection(r, w, frozenset({7})),
                                            "127.0.0.1", 0)
        self.control_port = server.sockets[0].getsockname()[1]
        self.up.set()
        await self.stop.wait()
        accept.cancel()
        server.close()
        for t in list(self.gw._tasks):
            t.cancel()
        await asyncio.gather(*self.gw._tasks, return_exceptions=True)
        public.close()

    def ready(self):
        for _ in range(300):
            if any(x.hello for x in list(self.gw.links.values())):
                return
            time.sleep(0.01)
        raise AssertionError("not connected")

    def open(self, **req):
        """The caller's side: the first line back, and the socket (a byte pipe to the phone after ok)."""
        s = socket.create_connection(("127.0.0.1", self.control_port), timeout=10)
        s.sendall(json.dumps({"cmd": "stream", "site": "example.com", **req}).encode() + b"\n")
        line = b""
        while not line.endswith(b"\n"):
            part = s.recv(1)
            if not part:
                break
            line += part
        return (json.loads(line) if line else None), s

    def closed(self):
        for _ in range(500):
            if self.gw.stream is None:
                return True
            time.sleep(0.01)
        return False


def big_frame(msg):
    b = json.dumps(msg).encode()
    return struct.pack(">I", len(b)) + b


def read(s, most=1 << 16):
    def exactly(n):
        out = b""
        while len(out) < n:
            part = s.recv(n - len(out))
            if not part:
                raise ConnectionError("ended")
            out += part
        return out
    n = struct.unpack(">I", exactly(4))[0]
    assert n <= most
    return json.loads(exactly(n))


class Phone(threading.Thread):
    """Echoes on a screen channel: every frame it gets comes back as {"t": "got", "n": ...}."""

    def __init__(self, certs, server, stream=True, joins=True, ch=None):
        super().__init__(daemon=True)
        self.d, self.ders = certs
        self.server, self.joins, self.ch = server, joins, ch
        self.saw, self.got = [], []
        self.link = self.connect({"t": "hello", "app": "0.7", "vault": True, "stream": stream})
        self.start()
        server.ready()

    def connect(self, first):
        c = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        c.check_hostname, c.verify_mode = False, ssl.CERT_NONE
        c.load_cert_chain(self.d / "phone.crt", self.d / "phone.key")
        s = c.wrap_socket(socket.create_connection(("127.0.0.1", self.server.port), timeout=10))
        s.settimeout(30)
        read(s)
        s.sendall(gateway.frame(first))
        return s

    def run(self):
        with contextlib.suppress(OSError, ConnectionError):
            while True:
                m = read(self.link)
                self.saw.append(m)
                if m["t"] == "stream.open" and self.joins:
                    threading.Thread(target=self.join, args=(m,), daemon=True).start()

    def join(self, m):
        with contextlib.suppress(OSError, ConnectionError):
            c = self.connect({"t": "stream", "ch": self.ch or m["ch"]})
            while True:
                f = read(c, 1 << 20)
                self.got.append(f)
                c.sendall(gateway.frame({"t": "got", "n": len(self.got)}))


def test_pictures_go_and_touches_come_back(conf, certs):
    with Server(conf) as s:
        p = Phone(certs, s)
        first, c = s.open(site="Shop.Example.com", source="phone")
        with c:
            assert first == {"ok": True}
            opened = [m for m in p.saw if m["t"] == "stream.open"][0]
            assert opened["site"] == "shop.example.com" and opened["source"] == "phone" and len(opened["ch"]) == 32
            big = {"t": "frame", "jpg": "x" * 200_000}  # bigger than any sign-in channel may carry
            for _ in range(3):
                c.sendall(big_frame(big))
            assert [read(c) for _ in range(3)] == [{"t": "got", "n": n} for n in (1, 2, 3)]
        assert s.closed()
        assert p.got[0] == big


def test_no_stream_without_a_phone_that_can(conf, certs):
    with Server(conf) as s:
        assert s.open()[0] == {"ok": False, "code": "offline"}
        Phone(certs, s, stream=False)
        assert s.open()[0] == {"ok": False, "code": "no_stream"}


@pytest.mark.parametrize("site", ["", "a b", "x/y", 5, None, "a" * 254])
def test_the_site_must_be_a_host(conf, certs, site):
    with Server(conf) as s:
        Phone(certs, s)
        assert s.open(site=site)[0] == {"ok": False, "code": "bad_request"}


def test_one_at_a_time_and_ten_an_hour(conf, certs):
    with Server(conf) as s:
        Phone(certs, s)
        first, c = s.open()
        with c:
            assert first == {"ok": True}
            assert s.open()[0] == {"ok": False, "code": "busy"}
        assert s.closed()
        for _ in range(gateway.STREAM_PER_HOUR - 1):
            first, c = s.open()
            c.close()
            assert first == {"ok": True} and s.closed()
        assert s.open()[0] == {"ok": False, "code": "limit"}


def test_the_phone_does_not_come(conf, certs, monkeypatch):
    monkeypatch.setattr(gateway, "STREAM_DIAL", 0.3)
    with Server(conf) as s:
        Phone(certs, s, joins=False)
        assert s.open()[0] == {"ok": False, "code": "no_answer"}
        assert s.closed()
    with Server(conf) as s:
        Phone(certs, s, ch="0" * 32)  # another channel's number
        assert s.open()[0] == {"ok": False, "code": "no_answer"}


def test_a_sign_in_channel_number_does_not_open_a_screen(conf, certs, monkeypatch):
    monkeypatch.setattr(gateway, "STREAM_DIAL", 0.5)

    class VaultPhone(Phone):
        def join(self, m):
            with contextlib.suppress(OSError, ConnectionError):
                c = self.connect({"t": "vault", "ch": m["ch"]})
                self.got.append(c.recv(1))
    with Server(conf) as s:
        p = VaultPhone(certs, s)
        assert s.open()[0] == {"ok": False, "code": "no_answer"}
        for _ in range(100):
            if p.got:
                break
            time.sleep(0.05)
        assert p.got == [b""]


def test_the_time_runs_out(conf, certs, monkeypatch):
    monkeypatch.setattr(gateway, "STREAM_LIFE", 0.5)
    with Server(conf) as s:
        Phone(certs, s)
        first, c = s.open()
        with c:
            assert first == {"ok": True}
            c.settimeout(5)
            t = time.monotonic()
            assert c.recv(10) == b""
            assert time.monotonic() - t < 3
        assert s.closed()


def test_the_caller_leaving_ends_it_for_the_phone(conf, certs):
    with Server(conf) as s:
        p = Phone(certs, s)
        first, c = s.open()
        assert first == {"ok": True}
        c.sendall(gateway.frame({"t": "frame"}))
        assert read(c) == {"t": "got", "n": 1}
        c.close()
        assert s.closed()
        assert s.gw.links  # the phone's own link goes on
