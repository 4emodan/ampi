"""Pairing by QR code (src/ampi_phone/pairing.py, qr.py): through the real relay and box link, with real TLS on loopback."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import socket
import ssl
import subprocess

import pytest
from test_companion import JAVA, JAVAC, ROOT
from test_relay import tls, world  # noqa: F401 (fixtures)

from ampi_phone import admin, pairing, qr, trust
from ampi_relay import relay as rl
from ampi_relay.box import BoxConfig, BoxLink


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Pair:
    """The relay, the box's link and `ampi-phone pair`'s server, on loopback."""

    def __init__(self, world, owner=True, cert="stranger"):
        self.d, self.ders, self.conf, self.boxes, self.box, self.key = world
        self.owner = owner
        self.added = []
        self.asked = []
        self.ticket = pairing.new_ticket()
        self.cert = cert

    async def owner_types(self):
        """The owner types what their phone (the one with self.cert) shows."""
        if self.owner == "wait":
            await asyncio.sleep(3600)
        code = pairing.short(trust.pair_code(trust.server_der(self.conf), self.ders[self.cert], b""))
        typed = code if self.owner is True else "no" if self.owner is False else self.owner
        self.asked.append(typed)
        return typed

    async def __aenter__(self):
        self.relay = rl.Relay(rl.Boxes(self.boxes), rl.tls_context(str(self.d / "relay.crt"), str(self.d / "relay.key")))
        self.sock = socket.create_server(("127.0.0.1", 0))
        self.sock.setblocking(False)
        self.port = self.sock.getsockname()[1]
        self.tasks = [asyncio.create_task(self.relay.accept(self.sock))]
        pport = free_port()
        self.p = pairing.Pairing(self.conf, b"", self.ticket, self.owner_types, lambda der, code: self.added.append((der, code)),
                                 say=lambda s: None)
        self.serving = asyncio.create_task(self.p.serve(f"tcp:127.0.0.1:{pport}"))
        self.link = BoxLink(BoxConfig(host="localhost", port=self.port, box=self.box, key=self.key, gateway="tcp:127.0.0.1:1",
                                      cafile=str(self.d / "relay.crt"), pair=f"tcp:127.0.0.1:{pport}"))
        self.tasks.append(asyncio.create_task(self.link.control()))
        for _ in range(200):
            if self.box in self.relay.online:
                break
            await asyncio.sleep(0.01)
        return self

    async def __aexit__(self, *a):
        for t in [*self.tasks, self.serving, *self.relay._tasks, *self.link._tasks]:
            t.cancel()
        await asyncio.gather(*self.tasks, self.serving, *self.relay._tasks, *self.link._tasks, return_exceptions=True)
        self.sock.close()

    def qr(self):
        return pairing.qr_text(f"localhost:{self.port}", self.box, trust.server_der(self.conf), self.ticket)

    async def phone(self, ticket=None, cert="stranger"):
        """The companion after scanning: relay, "pair", the pinned TLS, its ticket and certificate."""
        fields = self.qr().split("|")
        rd, wr = await asyncio.open_connection("localhost", self.port, ssl=ssl.create_default_context(cafile=str(self.d / "relay.crt")),
                                               server_hostname="localhost")
        wr.write(json.dumps({"v": 1, "phone": fields[2], "pair": True}).encode() + b"\n")
        await wr.drain()
        assert json.loads(await asyncio.wait_for(rd.readline(), 10)) == {"ok": True}
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE  # pinned by the QR, below
        await wr.start_tls(ctx, server_hostname="ampi-box")
        peer = wr.get_extra_info("ssl_object").getpeercert(True)
        assert pairing.b64url(hashlib.sha256(peer).digest()) == fields[3]
        wr.write(json.dumps({"v": 3, "t": ticket or fields[4], "cert": base64.b64encode(self.ders[cert]).decode()}).encode() + b"\n")
        await wr.drain()
        return peer, rd, wr


async def line(rd):
    raw = await asyncio.wait_for(rd.readline(), 10)
    return json.loads(raw) if raw else None


def test_a_phone_pairs_by_qr_code_through_the_relay(world):
    async def go():
        async with Pair(world) as p:
            peer, rd, wr = await p.phone()
            assert await line(rd) == {"ok": True, "signin": ""}
            code = trust.pair_code(peer, p.ders["stranger"], b"")
            wr.write(b'{"confirm": true}\n')
            await wr.drain()
            assert await line(rd) == {"paired": True}
            assert p.asked == [pairing.short(code)]
            assert p.added == [(p.ders["stranger"], code)]
            assert await p.serving == "paired"

    asyncio.run(go())


def test_the_owner_refusing_on_the_box_pairs_nothing(world):
    async def go():
        async with Pair(world, owner=False) as p:
            _, rd, wr = await p.phone()
            assert (await line(rd))["ok"]
            wr.write(b'{"confirm": true}\n')
            await wr.drain()
            assert (await line(rd))["paired"] is False
            assert p.added == [] and await p.serving == "refused"

    asyncio.run(go())


def test_cancelling_on_the_phone_ends_it_without_waiting_for_the_box(world):
    async def go():
        async with Pair(world, owner="wait") as p:
            _, rd, wr = await p.phone()
            assert (await line(rd))["ok"]
            wr.write(b'{"confirm": false}\n')
            await wr.drain()
            assert await asyncio.wait_for(p.serving, 5) == "cancelled on the phone"
            assert p.added == []

    asyncio.run(go())


def test_a_code_typed_from_another_phone_pairs_nothing(world):
    async def go():
        async with Pair(world, owner="ABCDE FGHIJ") as p:
            _, rd, wr = await p.phone()
            assert (await line(rd))["ok"]
            wr.write(b'{"confirm": true}\n')
            await wr.drain()
            assert (await line(rd))["paired"] is False
            assert p.added == [] and "isn't this phone's" in await p.serving

    asyncio.run(go())


def test_the_ticket_works_once_and_wrong_ones_end_it(world):
    async def go():
        async with Pair(world, owner="wait") as p:
            _, rd, _ = await p.phone()
            assert (await line(rd))["ok"]
            _, rd2, _ = await p.phone(cert="a")  # a second phone with the same ticket is told it was used
            assert "already used" in (await line(rd2))["error"]
        async with Pair(world) as p:
            for _ in range(pairing.WRONG_TICKETS):
                _, rd, _ = await p.phone(ticket="A" * 22)
                assert await line(rd) is None
            assert await asyncio.wait_for(p.serving, 5) == "too many wrong tickets: start again"
            assert p.asked == []

    asyncio.run(go())


def test_an_already_paired_phone_is_refused(world):
    async def go():
        async with Pair(world) as p:
            _, rd, _ = await p.phone(cert="a")
            assert await line(rd) == {"paired": False, "error": "this phone is already paired"}
            assert p.asked == []

    asyncio.run(go())


def test_pairing_by_qr_needs_the_relay(world):
    conf = world[2]
    with pytest.raises(ValueError, match="relay"):
        admin.pair(conf, "phone")


def test_the_qr_code_has_the_right_shape():
    text = "AMPI3|relay.example.net:443|abcdefghijklmnopqrst|" + "A" * 43 + "|" + "B" * 22
    m = qr.matrix(text.encode())
    v = (len(m) - 17) // 4
    assert len(m) == 17 + 4 * v and all(len(r) == len(m) for r in m) and 7 <= v <= 9
    for x, y in ((0, 0), (len(m) - 7, 0), (0, len(m) - 7)):  # finder patterns
        assert all(m[y][x + i] and m[y + 6][x + i] and m[y + i][x] and m[y + i][x + 6] for i in range(7))
        assert all(m[y + 2 + i][x + 2 + j] for i in range(3) for j in range(3))
    assert all(m[6][i] == (i % 2 == 0) for i in range(8, len(m) - 8))  # timing
    assert m[len(m) - 8][8]  # the dark module
    lines = qr.terminal(m)
    assert len(lines) == (len(m) + 9) // 2
    assert qr.pgm(m).startswith(b"P5 ")


def test_reed_solomon_matches_a_known_block():
    # ISO/IEC 18004 Annex I: "01234567" at 1-M; its 16 data codewords and their 10 error correction codewords.
    data = [0x10, 0x20, 0x0C, 0x56, 0x61, 0x80, 0xEC, 0x11, 0xEC, 0x11, 0xEC, 0x11, 0xEC, 0x11, 0xEC, 0x11]
    assert qr.ec_codewords(data, 10) == [0xA5, 0x24, 0xD4, 0xC1, 0xED, 0x36, 0xC7, 0x87, 0x2C, 0x55]


@pytest.mark.skipif(not (JAVAC and JAVA), reason="needs a JDK")
@pytest.mark.parametrize("answer", ["yes", "no"])
def test_the_companion_pairs_by_qr_code(world, tmp_path, answer):
    """The app's own code (QrPairing, Relay, Tls, Texts) against `ampi-phone pair`'s server, through the relay."""
    d = world[0]
    classes = tmp_path / "classes"
    src = ROOT / "src/app/ampi/companion"
    subprocess.run([JAVAC, "-encoding", "UTF-8", "--release", "17", "-d", str(classes),
                    *(str(src / f) for f in ("Relay.java", "Tls.java", "Texts.java", "QrPairing.java")),
                    str(ROOT / "test/app/ampi/companion/QrPairingTest.java")], check=True)

    async def go():
        async with Pair(world) as p:
            proc = await asyncio.create_subprocess_exec(
                JAVA, "-cp", str(classes), "app.ampi.companion.QrPairingTest", p.qr(), str(d / "relay.crt"),
                str(d / "stranger.crt"), *([] if answer == "yes" else ["no"]), stdout=asyncio.subprocess.PIPE)
            out = (await asyncio.wait_for(proc.communicate(), 60))[0].decode().splitlines()
            code = trust.pair_code(trust.server_der(p.conf), p.ders["stranger"], b"")
            if answer == "yes":
                assert out[:2] == [f"code {pairing.short(code)}", "paired"]
                assert p.added == [(p.ders["stranger"], code)]
            else:
                assert out[:2] == [f"code {pairing.short(code)}", "error cancelled"]
                assert await asyncio.wait_for(p.serving, 5) == "cancelled on the phone" and p.added == []

    asyncio.run(go())