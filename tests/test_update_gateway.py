"""App updates through the gateway: root puts the APK there (`ampi-phone update`), an older app that can update itself is
told, and fetches it on a connection of its own."""

import asyncio
import hashlib
import json
import struct
import threading
import time

import pytest

from ampi_phone import admin, gateway
from test_stream_gateway import Server, certs, conf, read, uid  # noqa: F401 (fixtures)
from test_stream_gateway import Phone as StreamPhone

APK = b"PK\x03\x04" + bytes(range(256)) * 700  # ~180 KB


class Phone(StreamPhone):
    def __init__(self, certs, server, code=6, update=True):
        self.hello_extra = {"code": code, "update": update}
        super().__init__(certs, server)

    def connect(self, first):
        if first.get("t") == "hello":
            first = {**first, **self.hello_extra}
        return super().connect(first)

    def offers(self):
        for _ in range(200):
            found = [m for m in self.saw if m["t"] == "update"]
            if found:
                return found
            time.sleep(0.01)
        return []

    def fetch(self, code):
        c = self.connect({"t": "update.get", "code": code})
        head = read(c)
        data = b""
        while True:
            part = c.recv(65536)
            if not part:
                break
            data += part
        return head, data


def offer_all(s):
    async def go():
        return s.gw.offer_all()
    return asyncio.run_coroutine_threadsafe(go(), s.loop).result(5)


def put(conf, monkeypatch, apk=APK, code=7, name="0.7"):
    monkeypatch.setattr(admin.os, "chown", lambda *a: None, raising=False)
    return admin.put_update(conf, write(conf.parent / "a.apk", apk), code, name)


def write(p, b):
    p.write_bytes(b)
    return p


def test_an_older_app_is_offered_the_new_one_and_gets_it(conf, certs, monkeypatch):
    meta = put(conf, monkeypatch)
    assert meta == {"code": 7, "name": "0.7", "size": len(APK), "sha256": hashlib.sha256(APK).hexdigest()}
    assert gateway.update_offer(conf) == meta
    with Server(conf) as s:
        p = Phone(certs, s, code=6)
        (offer,) = p.offers()
        assert offer == {"t": "update", **meta}
        head, data = p.fetch(7)
        assert head == {"t": "apk", **meta} and data == APK


@pytest.mark.parametrize("code,update", [(7, True), (8, True), (6, False), (0, False)])
def test_no_offer_to_the_same_a_newer_or_an_old_app(conf, certs, monkeypatch, code, update):
    put(conf, monkeypatch)
    with Server(conf) as s:
        p = Phone(certs, s, code=code, update=update)
        time.sleep(0.3)
        assert not [m for m in p.saw if m["t"] == "update"]


def test_a_new_upload_is_offered_to_connected_phones(conf, certs, monkeypatch):
    with Server(conf) as s:
        p = Phone(certs, s, code=6)
        assert offer_all(s) == {"ok": False, "error": "no update there (ampi-phone update)"}
        put(conf, monkeypatch)
        r = offer_all(s)
        assert r["ok"] and r["offered"] == ["phone"]
        assert p.offers()[0]["code"] == 7


def test_only_the_offered_version_and_not_too_often(conf, certs, monkeypatch):
    put(conf, monkeypatch)
    monkeypatch.setattr(gateway, "FETCHES_PER_HOUR", 2)
    with Server(conf) as s:
        p = Phone(certs, s, code=6)
        with pytest.raises(ConnectionError):
            p.fetch(6)
        assert p.fetch(7)[1] == APK
        assert p.fetch(7)[1] == APK
        with pytest.raises(ConnectionError):
            p.fetch(7)


def test_a_broken_or_changed_update_is_not_offered(conf, monkeypatch):
    put(conf, monkeypatch)
    (conf / "update" / "app.apk").write_bytes(APK + b"x")  # not what app.json says
    assert gateway.update_offer(conf) is None
    put(conf, monkeypatch)
    meta = json.loads((conf / "update" / "app.json").read_text())
    for bad in ({**meta, "code": "7"}, {**meta, "sha256": "x"}, {**meta, "name": ""}, [], {**meta, "code": True}):
        (conf / "update" / "app.json").write_text(json.dumps(bad))
        assert gateway.update_offer(conf) is None


def test_ampi_phone_update_takes_apks_only(conf, monkeypatch):
    with pytest.raises(ValueError, match="isn't an APK"):
        put(conf, monkeypatch, apk=b"#!/bin/sh\n")
    with pytest.raises(ValueError, match="versionCode"):
        put(conf, monkeypatch, code=0)
