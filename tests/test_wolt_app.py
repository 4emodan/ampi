"""The Wolt app on Ampi's phone (ops_wolt_app): from a venue's link to checkout, reading it, and Place order only as
approved. The screens are Wolt 26.47's, as read on a Pixel 6 (element ids and texts kept, positions simplified)."""

from __future__ import annotations

import pytest
from test_device import BRIDGE, WOLT, FakePhone, ask, items, phone, run  # noqa: F401 (fixture)

from ampi_tools import client as cli
from ampi_tools import ops_wolt_app as app
from ampi_tools import watch_spec as ws
from ampi_tools.todoist import ToolError

RULES = {"apps": {WOLT: "ask"}}  # (no fingerprint on the owner's phone here)


def n(i, text, b, rid="", desc="", f=""):
    return {"i": i, "w": 1, "p": -1, "d": 1, "cls": "TextView", "text": text, "desc": desc,
            "rid": f"com.wolt.android:id/{rid}" if rid else "", "b": b, "f": f}


def screen(nodes):
    return {"app": WOLT, "cut": False,
            "windows": [{"i": 0, "type": "system", "app": "com.android.systemui", "title": "", "active": False,
                         "b": [0, 0, 1080, 136]},
                        {"i": 1, "type": "app", "app": WOLT, "title": "Wolt", "active": True, "b": [0, 0, 1080, 2400]}],
            "nodes": nodes}


def venue(dialog=False, cart=True, name="The Steam"):
    nodes = [n(0, name, [42, 738, 1038, 801], "store-name"), n(1, "Order again", [42, 1341, 334, 1415])]
    if cart:
        nodes.append(n(2, "View order", [179, 2197, 867, 2246], "tvLabel", f="c"))
    if dialog:
        nodes += [n(3, "Continue order?", [236, 876, 845, 939], "tvTitle"),
                  n(4, "Continue order", [236, 1210, 845, 1336], "btnOk", f="c"),
                  n(5, "Cancel", [236, 1357, 845, 1483], "btnCancel", f="c")]
    return screen(nodes)


def cart(name="The Steam"):
    return screen([
        n(0, name, [189, 157, 1038, 209], "tvTitle"), n(1, "Your order", [189, 209, 1038, 247], "tvSubtitle"),
        n(2, "", [0, 613, 1080, 822], "clItemContainer", f="c"),
        n(3, "1", [95, 681, 158, 724], "tvCount"), n(4, "Borscht with Beef", [263, 656, 828, 699], "tvName"),
        n(5, "Choose cutlery: no cutlery", [263, 704, 828, 747], "tvDescription"),
        n(6, "€15,00", [263, 747, 376, 790], "tvPrimary"),
        n(7, "", [0, 822, 1080, 1133], "clItemContainer", f="c"),
        n(8, "1", [95, 890, 158, 933], "tvCount"), n(9, "Grilled chicken patties", [263, 865, 828, 908], "tvName"),
        n(10, "Choose cutlery: no cutlery\nChoose preference: Mashed potatoes", [263, 913, 828, 1058], "tvDescription"),
        n(11, "€19,00", [263, 1058, 376, 1101], "tvPrimary"),
        n(12, "Recommended for you", [42, 1175, 1080, 1238]),
        n(13, "Basmati", [85, 1639, 486, 1682], "tvName"), n(14, "€5,00", [85, 1585, 177, 1628], "tvPrimary"),
        n(15, "Continue", [456, 2175, 624, 2224], f="c")])


def checkout_top(name="The Steam"):
    return screen([
        n(0, name, [189, 169, 891, 234], "tvTitle"), n(1, "", [0, 275, 1080, 2337], "rvCheckout", f="s"),
        n(2, "Delivery", [259, 711, 388, 754]), n(3, "Pickup", [766, 711, 876, 754]),
        n(4, "Work • Harbour Street 12", [147, 822, 723, 865]), n(5, "To reception, Floor: 1", [147, 870, 484, 913]),
        n(6, "Leave order at the door", [147, 1113, 828, 1156], "tvName"), n(7, "When?", [42, 1639, 212, 1702]),
        n(8, "Payment", [42, 2314, 260, 2377]), n(9, "Continue", [456, 2207, 624, 2256], f="c")])


def checkout_end(name="The Steam", total="34,54\xa0€", card=" **** 1234", charged="€34,54"):
    return screen([
        n(0, name, [189, 169, 891, 234], "tvTitle"), n(1, "", [0, 275, 1080, 2337], "rvCheckout", f="s"),
        n(2, card, [226, 196, 392, 239]), n(3, f"Will be charged for {charged}", [226, 249, 643, 292]),
        n(4, "Summary", [42, 1142, 270, 1205]),
        n(5, "Item subtotal", [42, 1412, 292, 1461]), n(6, "34,00\xa0€", [898, 1412, 1038, 1461]),
        n(7, "Service fee", [42, 1532, 254, 1581]), n(8, "2,72", [829, 1532, 911, 1581]),
        n(9, "0,54\xa0€", [922, 1532, 1038, 1581]),
        n(10, "Delivery (1.1 km)", [42, 1659, 363, 1708]), n(11, "0,00\xa0€", [922, 1659, 1038, 1708]),
        n(12, "Total", [42, 2021, 168, 2084]), n(13, total, [850, 2021, 1038, 2084]),
        n(14, "Place order", [432, 2207, 649, 2256], f="c")])


class WoltPhone(FakePhone):
    """The phone with the Wolt app: taps and swipes move between its screens as they did on the real phone."""

    def __init__(self):
        super().__init__(venue(dialog=True))
        self.end = checkout_end()
        self.after_order = screen([n(0, "Order received", [42, 300, 1038, 380]), n(1, "Arriving in 29-44 min",
                                                                                     [42, 400, 1038, 460])])
        self.ordered = 0

    async def call(self, req, acts=False):
        out = await super().call(req, acts)
        cmd = req["cmd"]
        if cmd == "open":
            self.screen = venue(dialog=True)
        elif cmd == "tap":
            label = req.get("expect")
            if label == "Continue order":
                self.screen = venue()
            elif label == "View order":
                self.screen = cart()
            elif label == "Continue" and app.kind(self.screen) == "cart":
                self.screen = checkout_top()
            elif label == "Place order":
                self.ordered += 1
                self.screen = self.after_order
        elif cmd == "swipe" and app.kind(self.screen) == "checkout":
            self.screen = self.end
        return out


class FakeWolt:
    async def venue_static(self, venue):
        return {"venue": {"id": "v1", "name": "The Steam",
                          "share_url": "https://wolt.com/en/cyp/limassol/restaurant/the-steam?x=1"}}


@pytest.fixture
def wolt(phone, monkeypatch):
    async def no_sleep(s):
        return None

    monkeypatch.setattr(app.asyncio, "sleep", no_sleep)

    def make(rules=None):
        d, _ = phone(rules=rules or RULES)
        p = WoltPhone()
        d.services.device_side.client = p
        d.services.wolt_client = FakeWolt()
        return d, p

    return make


def approve(d):
    (item,) = items(d)
    run(d.handle({"cmd": "approvals.notified", "id": item["id"], "message_id": 9}, BRIDGE))
    return run(d.handle({"cmd": "approvals.decide", "id": item["id"], "approve": True, "nonce": item["nonce"],
                         "message_id": 9}, BRIDGE))


# --- reading the screens -------------------------------------------------------------------------------------------

def test_money_as_wolt_writes_it():
    assert app.cents("34,54\xa0€") == 3454 and app.cents("€15.00") == 1500 and app.cents("+⁠2,39\xa0€") == 239
    assert app.cents("1 234,50 €") == 123450 and app.cents("Total") is None


def test_screens_are_told_apart():
    assert [app.kind(s) for s in (venue(dialog=True), venue(), cart(), checkout_top())] == \
        ["dialog", "venue", "cart", "checkout"]
    assert app.kind({**venue(), "app": "org.mozilla.firefox"}) == "other"


def test_the_cart_lines_leave_the_recommendations_out():
    lines = app.cart_lines(app.wolt_nodes(cart()))
    assert lines == [{"count": 1, "name": "Borscht with Beef", "options": "Choose cutlery: no cutlery", "price": 1500},
                     {"count": 1, "name": "Grilled chicken patties",
                      "options": "Choose cutlery: no cutlery; Choose preference: Mashed potatoes", "price": 1900}]


def test_summary_rows_take_the_amount_at_the_right_edge():
    rows = app.rows(app.wolt_nodes(checkout_end()), 1080)
    assert rows == {"Item subtotal": 3400, "Service fee": 54, "Delivery (1.1 km)": 0, "Total": 3454}  # not 2,72 crossed out


# --- wolt.app_checkout ---------------------------------------------------------------------------------------------

def test_checkout_is_read_without_ordering(wolt):
    d, p = wolt()
    out = ask(d, "wolt.app_checkout", venue="the-steam")
    assert out["ok"], out
    t = out["text"]
    assert "1× Borscht with Beef (Choose cutlery: no cutlery): 15.00 €" in t
    assert "Deliver to: Work • Harbour Street 12 / To reception, Floor: 1" in t
    assert "TOTAL: 34.54 €, charged to the card ending 1234" in t and "nothing was ordered" in t
    assert not items(d) and p.ordered == 0
    opened = next(c for c in p.calls if c["cmd"] == "open")
    assert opened["link"] == "https://wolt.com/en/cyp/limassol/restaurant/the-steam" and opened["app"] == WOLT
    pressed = [c["expect"] for c in p.calls if c["cmd"] == "tap"]
    assert pressed == ["Continue order", "View order", "Continue"]  # never Place order


def test_no_cart_or_another_venue_stops(wolt, monkeypatch):
    d, p = wolt()

    async def open_without_cart(req, acts=False, _orig=p.call):
        out = await _orig(req, acts)
        if req["cmd"] == "open":
            p.screen = venue(cart=False)
        return out

    p.call = open_without_cart
    clock = iter(range(0, 10_000, 5))
    monkeypatch.setattr(app.time, "monotonic", lambda: next(clock))
    assert "no cart at The Steam" in ask(d, "wolt.app_checkout", venue="the-steam")["error"]

    d, p = wolt()

    async def other_venue(req, acts=False, _orig=p.call):
        out = await _orig(req, acts)
        if req["cmd"] == "open":
            p.screen = venue(name="Pizza Place")
        return out

    p.call = other_venue
    assert "not The Steam" in ask(d, "wolt.app_checkout", venue="the-steam")["error"]
    assert not [c for c in p.calls if c["cmd"] == "tap"]


def test_only_the_owners_chat_and_only_if_wolt_isnt_off_or_read(wolt):
    d, _ = wolt()
    assert "owner's own chat" in ask(d, "wolt.app_checkout", pid=601, venue="the-steam")["error"]
    for mode in ("off", "read"):
        d, p = wolt(rules={"apps": {WOLT: mode}})
        assert f"is {mode} for Ampi" in ask(d, "wolt.app_order", venue="the-steam")["error"]
        assert not p.acted()
    assert "wolt.app_order" in ws.NOT_FOR_WATCHERS and "wolt.app_checkout" in ws.NOT_FOR_WATCHERS


# --- wolt.app_order ------------------------------------------------------------------------------------------------

def test_an_order_always_asks_with_the_checkout_and_presses_once(wolt):
    d, p = wolt(rules={"apps": {WOLT: "full"}})  # even when Wolt is on full
    out = ask(d, "wolt.app_order", venue="the-steam")
    assert out["approval"] and p.ordered == 0
    summary = items(d)[0]["summary"]
    assert "TOTAL: 34.54 €, charged to the card ending 1234" in summary and "the card is charged" in summary
    assert "Grilled chicken patties" in summary
    done = approve(d)
    assert done["status"] == "done", done
    assert p.ordered == 1 and "Order received" in str(done)


def test_a_checkout_that_changed_after_approval_orders_nothing(wolt):
    d, p = wolt()
    ask(d, "wolt.app_order", venue="the-steam")
    p.end = checkout_end(total="36,93\xa0€", charged="€36,93")  # say, Priority delivery picked meanwhile
    out = approve(d)
    assert p.ordered == 0 and "changed since the owner approved" in str(out), out
    d, p = wolt()
    ask(d, "wolt.app_order", venue="the-steam")
    p.end = checkout_end(card=" **** 9999")
    assert p.ordered == 0 and "changed" in str(approve(d))


def test_two_totals_or_an_unfinished_read_refuse(wolt):
    acc = {}
    app.checkout_part(checkout_end(), acc)
    assert acc["charged"] == 3454 and acc["button"] == "Place order" and acc["card"] == "1234"
    d, p = wolt()
    p.end = checkout_end(charged="€40,00")
    assert "two totals" in ask(d, "wolt.app_checkout", venue="the-steam")["error"]
    d, p = wolt()
    p.end = checkout_top()  # scrolling never reaches Place order
    assert "to its end" in ask(d, "wolt.app_checkout", venue="the-steam")["error"]
    assert p.ordered == 0


def test_the_commands():
    assert cli.wolt_ops(cli.wolt_parser().parse_args(["app-checkout", "the-steam"])) == \
        [{"op": "wolt.app_checkout", "args": {"venue": "the-steam"}}]
    assert cli.wolt_ops(cli.wolt_parser().parse_args(["app-order", "the-steam"]))[0]["op"] == "wolt.app_order"
