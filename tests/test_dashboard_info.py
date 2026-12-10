"""Personal info in the dashboard (docs/adr/0002): shown and changed there, told in Telegram by field names only; a card's number
and CVC never come out."""

from __future__ import annotations

import json
from types import SimpleNamespace as NS

import pytest
from test_abilities import env  # noqa: F401 (fixture)
from test_dashboard_owner import last, web  # noqa: F401 (fixture)
from test_device import run

from ampi_tools.vault import Vault

CARD = {"label": "Virtual", "number": "4242 4242 4242 4242", "exp": "12/39", "cvc": "737", "holder": "Test Person"}
STREET = {"line1": "Example Street 1", "city": "Testville", "country": "fi"}


class Maps:
    api_key = "k"

    def __init__(self):
        self.asked, self.places = [], [{"location": {"latitude": 60.5, "longitude": 24.25}}]

    async def search(self, query, limit):
        self.asked.append(query)
        return {"places": self.places}


@pytest.fixture
def info(web, tmp_path):  # noqa: F811
    d, _, store, ask = web
    vault, maps = Vault(tmp_path), Maps()
    d.services.checkout_side = NS(vault=vault)
    d.services.maps_client = maps

    def save(kind, name, fields, entry="", **kw):
        if entry and "rev" not in kw:
            kw.setdefault("rev", rows()[entry]["rev"])
        return run(ask("hub.infosave", kind=kind, name=name, entry=entry, fields=fields, **kw))

    def rows():
        return {e["name"]: e for e in run(ask("hub.info"))["entries"]}

    return NS(d=d, store=store, ask=ask, vault=vault, maps=maps, save=save, rows=rows)


def test_a_person_is_added_changed_and_told_without_values(info):
    out = info.save("person", "me", {"name": "Test Person", "email": "t@example.com"}, revealable=True)
    assert out["ok"] and out["changed"] == 1 and out["entry"] == "me"
    assert "added me: name, email" in last(info.store) and "example.com" not in last(info.store)
    assert info.rows()["me"]["fields"] == {"name": "Test Person", "email": "t@example.com", "phone": "", "birthday": ""}
    # as a whole: an emptied field is gone
    assert info.save("person", "me", {"name": "Test Person", "phone": "+358 40 000000"}, entry="me", revealable=False)["changed"]
    assert info.vault.entry("me")["fields"] == {"name": "Test Person", "phone": "+358 40 000000"}
    assert "changed me: email, phone, revealable" in last(info.store) and not info.vault.revealable("me.phone")
    before = len(info.store.unsent_notices())
    assert info.save("person", "me", {"name": "Test Person", "phone": "+358 40 000000"}, entry="me")["changed"] == 0
    assert len(info.store.unsent_notices()) == before


def test_a_cards_number_and_cvc_never_come_out(info):
    out = info.save("card", "card-main", CARD)
    assert out["ok"], out
    seen = json.dumps(run(info.ask("hub.info"))) + json.dumps(out) + "".join(n["text"] for n in info.store.unsent_notices())
    assert "4242424242424242" not in seen and "4242 4242" not in seen and "737" not in seen and "4242" in seen
    # empty ones keep what is stored
    assert info.save("card", "card-main", {**CARD, "number": "", "cvc": "", "label": "Groceries"}, entry="card-main")["changed"]
    f = info.vault.entry("card-main")["fields"]
    assert (f["number"], f["cvc"], f["label"], f["exp_year"]) == ("4242424242424242", "737", "Groceries", 2039)
    for bad in ({**CARD, "cvc": ""}, {**CARD, "number": "4242 4242 4242 4241"}, {**CARD, "exp": "nope"}, {**CARD, "exp": "01/20"}):
        out = info.save("card", "card-main", bad, entry="card-main")
        assert not out["ok"] and "4242" not in out["error"]
    assert not info.save("card", "card-new", {**CARD, "number": ""})["ok"]
    assert info.vault.entry("card-main")["fields"] == f
    assert info.save("card", "card-two", {**CARD, "number": "5555555555554444"})["ok"] and info.rows()["card-main"]["default"]
    info.save("card", "card-two", {**CARD, "number": "", "cvc": ""}, entry="card-two", default=True)
    assert info.rows()["card-two"]["default"] and "default card" in last(info.store)


def test_a_places_location_follows_its_address(info):
    assert info.save("place", "gym", STREET, search=True)["lost"] is False
    assert info.rows()["gym"]["fields"]["location"] == "60.50000,24.25000" and info.vault.search_places() == {"gym": "60.50000,24.25000"}
    same = info.rows()["gym"]["fields"]
    info.save("place", "gym", {**same, "company": "Gym Oy"}, entry="gym", search=True)
    assert len(info.maps.asked) == 1  # same address: not looked up again
    info.maps.places = []
    out = info.save("place", "gym", {**same, "line1": "Other Street 2"}, entry="gym", search=True)
    assert out["lost"] and not info.vault.search_places()  # (not the old address's location)
    info.save("place", "gym", {**same, "line1": "Third Street 3", "location": "61,25"}, entry="gym", search=True)
    assert info.rows()["gym"]["fields"]["location"] == "61.00000,25.00000" and len(info.maps.asked) == 2
    assert not info.save("place", "bad", {"line1": "Example Street 1"})["ok"] and len(info.maps.asked) == 2


def test_renaming_and_deleting_take_the_site_permissions(info):
    info.save("note", "wifi", {"text": "Ask at the desk"}, revealable=True)
    info.save("person", "me", {"name": "Test Person"})
    info.vault.grant("https://shop.example", ["me.name"])
    assert info.save("person", "mum", {"name": "Test Person"}, entry="me")["entry"] == "mum"
    assert "changed mum (it was me)" in last(info.store) and not info.vault.grants()
    assert not info.save("note", "mum", {"text": "x"}, entry="wifi")["ok"]  # the name is taken
    out = run(info.ask("hub.infodelete", entry="wifi", rev=info.rows()["wifi"]["rev"]))
    assert out["ok"] and "wifi" not in info.rows() and "deleted wifi" in last(info.store)


def test_what_is_refused(info):
    info.save("note", "wifi", {"text": "one"})
    old = info.rows()["wifi"]["rev"]
    info.save("note", "wifi", {"text": "two"}, entry="wifi")
    for out in (info.save("note", "wifi", {"text": "three"}, entry="wifi", rev=old),
                run(info.ask("hub.infodelete", entry="wifi", rev=old)), run(info.ask("hub.infodelete", entry="wifi")),
                info.save("note", "wifi", {"text": "again"}), info.save("note", "Bad Name", {"text": "x"}),
                info.save("note", "n", {"text": "x", "more": "y"}), info.save("note", "n", {"text": 5}), info.save("nope", "n", {}),
                info.save("person", "wifi", {"name": "x"}, entry="wifi"), run(info.ask("hub.infosave"))):
        assert not out["ok"], out
    assert info.rows()["wifi"]["fields"]["text"] == "two"
    assert not run(info.d.handle({"cmd": "hub.info", "session": "x"}, 1, 4242))["ok"]
    assert not run(info.d.handle({"cmd": "hub.infosave", "session": "x"}, 1, 4242))["ok"]


def test_closed_while_approvals_need_the_fingerprint(info):
    info.save("person", "me", {"name": "Test Person", "email": "t@example.com"})
    rev = info.rows()["me"]["rev"]
    info.d.owner_edits_ask = lambda: True
    for out in (run(info.ask("hub.info")), run(info.ask("hub.infodelete", entry="me", rev=rev)),
                info.save("person", "me", {"name": "X"}, entry="me", rev=rev)):
        assert not out["ok"] and "fingerprint" in out["error"] and "example.com" not in str(out)
    assert info.vault.entry("me")["fields"]["name"] == "Test Person"
