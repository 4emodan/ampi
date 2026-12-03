"""The Wolt app on Ampi's phone (ops_wolt_app): from a venue to checkout, reading it, and Place order only as
approved. The screens are Wolt 26.47's, as read on a Pixel 6 (element ids and texts kept, positions simplified)."""

from __future__ import annotations

import pytest
from test_device import BRIDGE, WOLT, FakePhone, ask, items, phone, run  # noqa: F401 (fixture)

from ampi_tools import client as cli
from ampi_tools import ops_wolt_app as app
from ampi_tools import watch_spec as ws
from ampi_tools.todoist import ToolError

STEAM = "https://wolt.com/en/cyp/limassol/restaurant/the-steam"
HARU = "https://wolt.com/en/cyp/limassol/restaurant/haruramen"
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


@pytest.fixture
def wolt(phone, monkeypatch):
    async def no_sleep(s):
        return None

    monkeypatch.setattr(app.asyncio, "sleep", no_sleep)

    def make(rules=None):
        d, _ = phone(rules=rules or RULES)
        p = WoltPhone()
        d.services.device_side.client = p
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


def test_an_in_app_notification_isnt_the_venue():
    s = venue()
    s["nodes"] = [n(50, "", [42, 191, 1038, 506], "InAppNotification", f="c"),
                  n(51, "The staff has seen your order", [189, 191, 1038, 240], "tvTitle"),
                  n(52, "Got it!", [878, 380, 975, 423])] + s["nodes"]
    assert app.title(s) == "The Steam" and "Got it!" not in app.what_is_there(s)


def test_the_cart_lines_leave_the_recommendations_out():
    lines = app.cart_lines(app.wolt_nodes(cart()))
    assert lines == [{"count": 1, "name": "Borscht with Beef", "options": "Choose cutlery: no cutlery", "price": 1500},
                     {"count": 1, "name": "Grilled chicken patties",
                      "options": "Choose cutlery: no cutlery; Choose preference: Mashed potatoes", "price": 1900}]


def test_summary_rows_take_the_amount_at_the_right_edge():
    rows = app.rows(app.wolt_nodes(checkout_end()), 1080)
    assert rows == {"Item subtotal": 3400, "Service fee": 54, "Delivery (1.1 km)": 0, "Total": 3454}  # not 2,72 crossed out


# --- wolt.checkout ---------------------------------------------------------------------------------------------

def test_checkout_is_read_without_ordering(wolt):
    d, p = wolt()
    out = ask(d, "wolt.checkout", venue=STEAM)
    assert out["ok"], out
    t = out["text"]
    assert "1× Borscht with Beef (Choose cutlery: no cutlery): 15.00 €" in t
    assert "Deliver to: Work • Harbour Street 12 / To reception, Floor: 1" in t
    assert "Payment: card ending 1234" in t and "TOTAL: 34.54 €" in t and "nothing was ordered" in t
    assert "Courier tip: none" in t and "Service fee: 0.54 €" in t and "When: as soon as possible" in t
    assert not items(d) and p.ordered == 0
    opened = next(c for c in p.calls if c["cmd"] == "open")
    assert opened["link"] == STEAM and opened["app"] == WOLT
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
    assert "no cart at The Steam" in ask(d, "wolt.checkout", venue=STEAM)["error"]

    d, p = wolt()

    async def other_venue(req, acts=False, _orig=p.call):
        out = await _orig(req, acts)
        if req["cmd"] == "open":
            p.screen = venue(name="Pizza Place")
        return out

    p.call = other_venue
    err = ask(d, "wolt.checkout", venue=STEAM)["error"]  # (a link names no venue: its page's name is checked on)
    assert "The Steam's, not Pizza Place; stopped" in err
    assert "Continue" not in [c.get("expect") for c in p.calls if c["cmd"] == "tap"]


def test_only_the_owners_chat_and_only_if_wolt_isnt_off_or_read(wolt):
    d, _ = wolt()
    assert "owner's own chat" in ask(d, "wolt.checkout", pid=601, venue=STEAM)["error"]
    for mode in ("off", "read"):
        d, p = wolt(rules={"apps": {WOLT: mode}})
        assert f"is {mode} for Ampi" in ask(d, "wolt.order", venue=STEAM)["error"]
        assert not p.acted()
    assert "wolt.order" in ws.NOT_FOR_WATCHERS and "wolt.checkout" in ws.NOT_FOR_WATCHERS


# --- wolt.order ------------------------------------------------------------------------------------------------

def test_an_order_always_asks_with_the_checkout_and_presses_once(wolt):
    d, p = wolt(rules={"apps": {WOLT: "full"}})  # even when Wolt is on full
    out = ask(d, "wolt.order", venue=STEAM)
    assert out["approval"] and p.ordered == 0
    summary = items(d)[0]["summary"]
    assert "TOTAL: 34.54 €" in summary and "card ending 1234" in summary and "that payment is charged" in summary
    assert "Deliver to: Work • Harbour Street 12" in summary and "Courier tip: none" in summary
    assert "Grilled chicken patties" in summary
    done = approve(d)
    assert done["status"] == "done", done
    assert p.ordered == 1 and "Order received" in str(done)


def test_a_checkout_that_changed_after_approval_orders_nothing(wolt):
    d, p = wolt()
    ask(d, "wolt.order", venue=STEAM)
    p.end = checkout_end(total="36,93\xa0€", charged="€36,93")  # say, Priority delivery picked meanwhile
    out = approve(d)
    assert p.ordered == 0 and "changed since the owner approved" in str(out), out
    d, p = wolt()
    ask(d, "wolt.order", venue=STEAM)
    p.end = checkout_end(card=" **** 9999")
    assert p.ordered == 0 and "changed" in str(approve(d))


def test_two_totals_or_an_unfinished_read_refuse(wolt):
    acc = {}
    app.checkout_part(checkout_end(), acc)
    assert acc["charged"] == 3454 and acc["button"] == "Place order" and acc["card"] == "1234"
    d, p = wolt()
    p.end = checkout_end(charged="€40,00")
    assert "two totals" in ask(d, "wolt.checkout", venue=STEAM)["error"]
    d, p = wolt()
    p.end = checkout_top()  # scrolling never reaches Place order
    assert "to its end" in ask(d, "wolt.checkout", venue=STEAM)["error"]
    assert p.ordered == 0


def test_tip_buttons_as_amounts_or_percentages():
    fixed = screen([n(0, "Add courier tip", [42, 794, 398, 857]),
                    n(1, "", [42, 953, 224, 1079], f="cX"), n(2, "€0", [112, 995, 154, 1038]),
                    n(3, "", [245, 953, 427, 1079], f="cx"), n(4, "€1", [315, 995, 357, 1038]),
                    n(5, "", [906, 953, 1080, 1079], "customTipButton", f="cx")])
    assert [(b["amount"], b["pct"]) for b in app.tip_buttons(fixed)] == [(0, None), (100, None)]
    pct = screen([n(0, "Add courier tip", [42, 752, 398, 815]),
                  n(1, "", [42, 932, 236, 1058], f="cX"), n(2, "0%", [115, 955, 163, 998]),
                  n(3, "0,00\xa0€", [98, 998, 180, 1035]),
                  n(4, "", [257, 932, 451, 1058], f="cx"), n(5, "5%", [330, 955, 378, 998]),
                  n(6, "1,70\xa0€", [313, 998, 395, 1035])])
    assert [(b["amount"], b["pct"]) for b in app.tip_buttons(pct)] == [(0, "0%"), (170, "5%")]
    assert app.choices({"tip": "10 %"})["tip"] == "10%" and app.choices({"tip": "1,5"})["tip"] == 150
    assert app.choices({"tip": "€2"})["tip"] == 200


def test_the_commands():
    def ops(*argv):
        return cli.wolt_ops(cli.wolt_parser().parse_args(list(argv)))

    assert ops("checkout", "The Steam") == [{"op": "wolt.checkout", "args": {"venue": "The Steam"}}]
    assert ops("order", "The Steam")[0]["op"] == "wolt.order"
    assert ops("order", "Haru & Ramen", "--delivery", "--address", "work", "--at", "13:00", "--pay", "corporate",
               "--tip", "0") == [{"op": "wolt.order", "args": {
                   "venue": "Haru & Ramen", "method": "delivery", "address": "work", "when": "13:00",
                   "pay": "corporate", "tip": "0"}}]
    assert ops("venues", "sushi") == [{"op": "wolt.venues", "args": {"query": "sushi", "limit": 12}}]
    assert ops("menu", "Yummy Mummy", "--search", "rolls") == [
        {"op": "wolt.menu", "args": {"venue": "Yummy Mummy", "search": "rolls"}}]
    assert ops("add", "Yummy Mummy", "Salad Rolls", "--count", "2", "-o", "Sauce=Peanut", "-o", "Mint x2") == [
        {"op": "wolt.add", "args": {"venue": "Yummy Mummy", "item": "Salad Rolls", "count": 2,
                                    "options": ["Sauce=Peanut", "Mint x2"]}}]
    assert ops("remove", "Yummy Mummy", "Still Water")[0]["args"] == {"venue": "Yummy Mummy", "item": "Still Water"}
    assert ops("carts")[0]["op"] == "wolt.carts" and ops("orders", "-n", "3")[0]["args"] == {"limit": 3}
    for gone in (["app-order", "x"], ["login"], ["venues", "sushi", "--at", "work"]):
        with pytest.raises(SystemExit):
            ops(*gone)


# --- picks at checkout: delivery, a saved address, a time, a payment method, a tip ---------------------------------
# The real flow of 2 Dec 2026: Haru & Ramen's cart opened on pickup, without an address; delivery to Work at 13:00,
# paid with the owner's company budget, 1 € tip, then Schedule order.

TIMES = [f"{h:02d}:{m:02d}" for h in (12, 13, 14) for m in range(0, 60, 5) if "12:25" <= f"{h:02d}:{m:02d}" <= "14:00"]
SAVED = [("Harbour Street 12", "Springfield", "Work"), ("Office Hub", "Harbour Street 12", None),
         ("Rose Lane 3", "Springfield", "Home")]
CORP = "ACME FOODS LIMITED"
TIPS = {0: "€0", 100: "€1", 150: "€1,50", 250: "€2,50"}  # Haru's tip buttons (The Steam's are percentages)


def eur(c):
    return f"{c // 100},{c % 100:02d}\xa0€"


class Checkout(WoltPhone):
    """Wolt's checkout with its picks: Delivery | Pickup, the saved addresses, the schedule and payment sheets, the
    tip buttons; three scroll positions (top, middle, summary)."""

    def __init__(self):
        super().__init__()
        self.mode, self.pos, self.sheet = "venue", 0, None
        self.st = {"method": "pickup", "address": None, "when": None, "pay": "card", "tip": 0}
        self.day, self.sel = "Today", 0

    def total(self):
        return 1880 + 75 + self.st["tip"] - (94 if self.st["method"] == "pickup" else 0)

    def base(self):
        st, nodes = self.st, [n(0, "", [42, 149, 147, 254], "startIconWidget", desc="Back", f="c"),
                              n(1, "Haru & Ramen", [189, 169, 891, 234], "tvTitle"),
                              n(2, "", [0, 275, 1080, 2337], "rvCheckout", f="s")]
        if self.pos == 0:
            nodes += [n(3, "Delivery", [259, 711, 388, 754]), n(4, "Pickup", [766, 711, 876, 754])]
            if st["method"] == "delivery":
                if st["address"] is not None:
                    street, _, label = SAVED[st["address"]]
                    nodes += [n(5, "", [0, 780, 1080, 1050], f="c"),
                              n(6, f"{label or street} • {street if label else SAVED[st['address']][1]}",
                                [147, 822, 723, 865]), n(7, "To reception, Floor: 1", [147, 870, 484, 913])]
                nodes += [n(8, "Leave order at the door", [147, 1113, 828, 1156], "tvName"),
                          n(9, "Send as a gift", [147, 1265, 933, 1308])]
            nodes.append(n(10, "When?", [42, 1639, 212, 1702]))
        elif self.pos == 1:
            w = f"{st['when'][0]}, {st['when'][1]}" if st["when"] else "Choose a delivery time"
            pay = f"{CORP} - AcmeFoods Employees " if st["pay"] == "corp" else " **** 1234"
            nodes += [n(11, "", [42, 899, 1038, 1054], f="c"), n(12, "Schedule", [189, 931, 364, 980]),
                      n(13, w, [189, 985, 503, 1022]), n(14, "Payment", [42, 1117, 260, 1180]),
                      n(15, "", [42, 1222, 1038, 1411], f="c"), n(16, pay, [226, 1269, 891, 1312]),
                      n(17, f"Will be charged for €{eur(self.total()).split(chr(160))[0]}", [226, 1322, 643, 1365])]
            nodes.append(n(19, "Add courier tip", [42, 1825, 398, 1888]))
            for k, (c, label) in enumerate(TIPS.items()):
                x0 = 42 + 210 * k
                nodes += [n(20 + 2 * k, "", [x0, 1984, x0 + 190, 2110], f="cX" if st["tip"] == c else "cx"),
                          n(21 + 2 * k, label, [x0 + 60, 2026, x0 + 130, 2069])]
            nodes += [n(30, "", [42, 2115, 1038, 2140], f="cx"), n(31, "Save for future orders", [42, 2118, 870, 2138])]
        else:
            nodes += [n(40, "Item subtotal", [42, 1412, 292, 1461]), n(41, eur(1880), [898, 1412, 1038, 1461]),
                      n(42, "Service fee", [42, 1532, 254, 1581]), n(43, eur(75), [922, 1532, 1038, 1581])]
            if self.st["tip"]:
                nodes += [n(44, "Courier tip", [42, 1700, 239, 1749]), n(45, eur(st["tip"]), [922, 1700, 1038, 1749])]
            nodes += [n(46, "Total", [42, 2021, 168, 2084]), n(47, eur(self.total()), [849, 2021, 1038, 2084])]
        if st["method"] == "delivery" and st["address"] is None:
            bar = app.NO_ADDRESS
        elif self.pos < 2:
            bar = "Continue"
        else:
            bar = app.SCHEDULE_ORDER if st["when"] else app.PLACE
        return nodes + [n(50, "", [42, 2158, 1038, 2305], f="c"), n(51, bar, [258, 2189, 823, 2238])]

    def sheet_nodes(self):
        if self.sheet == "location":
            return [n(60, "Location", [0, 1356, 440, 1488]), n(61, "", [923, 1220, 1049, 1346], desc="Close", f="c"),
                    n(62, "", [0, 1520, 1080, 1720], f="cx"), n(63, "Harbour Street 12  ", [189, 1563, 772, 1612]),
                    n(64, "", [0, 2148, 1080, 2337], f="c"), n(65, app.MORE_ADDRESSES, [189, 2191, 650, 2240]),
                    n(66, "View all your addresses", [189, 2251, 569, 2294])], 1200
        if self.sheet == "schedule":
            out = [n(60, "Schedule order", [396, 1446, 684, 1495]), n(61, "Confirm", [465, 2176, 616, 2225])]
            for k, day in enumerate(("Today", "Tomorrow")):
                y = 1773 + 100 * k
                out += [n(62 + 2 * k, "", [42, y, 540, y + 100], f="cX" if self.day == day else "cx"),
                        n(63 + 2 * k, day, [84, y + 39, 276, y + 88])]
            for k in range(max(0, self.sel - 1), min(len(TIMES), self.sel + 3)):
                y = 1773 + 100 * (k - self.sel)
                out += [n(70 + 2 * k, "", [540, y, 1038, y + 100], f="cX" if k == self.sel else "cx"),
                        n(71 + 2 * k, TIMES[k], [582, y + 39, 688, y + 88])]
            return out + [{**n(59, "", [0, 0, 1080, 2400], "bubblesLayout"), "i": 917},
                          {**n(59, "13:00", [983, 427, 1063, 464]), "i": 919, "p": 917}], 1400
        return [n(60, "Payment methods", [0, 540, 799, 672]), n(61, "", [923, 404, 1049, 530], desc="Close", f="c"),
                n(62, "Credit and debit cards", [42, 777, 580, 840]), n(63, "", [0, 861, 1080, 1029], f="c"),
                n(64, "Card", [179, 905, 255, 948]), n(65, "4111 11** **** 1234", [179, 948, 451, 985]),
                n(66, "", [0, 1032, 1080, 1200], f="c"), n(67, "Add new card", [184, 1092, 441, 1141]),
                n(68, CORP, [42, 1287, 911, 1350]), n(69, "", [0, 1371, 1080, 1719], f="c"),
                n(70, "AcmeFoods Employees ", [179, 1393, 574, 1436]),
                n(71, "You can use this payment method for orders up to €423.92", [179, 1436, 996, 1518]),
                n(72, "Other methods", [42, 1806, 409, 1869]), n(73, "", [0, 1890, 1080, 2058], f="c"),
                n(74, "Cash", [179, 1953, 361, 1996])], 380

    def build(self):
        if self.sheet == "addresses":
            nodes = [n(0, "", [32, 139, 158, 265], desc="Go back to the previous screen", f="c"),
                     n(1, "Saved addresses", [189, 170, 600, 233])]
            for k, (a, b, _) in enumerate(SAVED):
                y = 275 + 192 * k
                nodes += [n(2 + 3 * k, "", [0, y, 1080, y + 189], f="c"), n(3 + 3 * k, a, [147, y + 43, 688, y + 92]),
                          n(4 + 3 * k, b, [147, y + 103, 600, y + 146])]
            badge = [{**n(17, "", [0, 0, 1080, 2400], "bubblesLayout"), "i": 917},  # an order on its way
                     {**n(18, "", [928, 275, 1080, 464], f="c"), "i": 918, "p": 917},
                     {**n(19, "13:00", [983, 427, 1063, 464]), "i": 919, "p": 918}]
            return screen(badge + nodes + [n(20, "", [42, 2148, 1038, 2295], f="c"),
                                           n(21, "Add new address", [377, 2197, 703, 2246])])
        if self.sheet:
            top, cut = self.sheet_nodes()
            return screen(top + [x for x in self.base() if x["b"][3] < cut or app._rid(x) in ("rvCheckout", "startIconWidget")])
        return screen(self.base())

    async def call(self, req, acts=False):
        if self.mode == "checkout":
            self.screen = self.build()
        out = await FakePhone.call(self, req, acts)
        cmd, label, st = req["cmd"], str(req.get("expect") or "").strip(), self.st
        if cmd == "open":
            self.mode, self.pos, self.sheet, self.screen = "venue", 0, None, venue(dialog=True, name="Haru & Ramen")
        elif cmd == "tap" and self.mode == "venue":
            if label == "Continue order":
                self.screen = venue(name="Haru & Ramen")
            elif label == "View order":
                self.screen = cart(name="Haru & Ramen")
            elif label == "Continue":
                self.mode = "checkout"
        elif cmd == "tap" and self.sheet == "addresses":
            k = (req["y"] - 275) // 192
            if 0 <= k < len(SAVED):
                st["address"], self.sheet = k, None
        elif cmd == "tap" and self.sheet == "location":
            if label == app.MORE_ADDRESSES:
                self.sheet = "addresses"
        elif cmd == "tap" and self.sheet == "schedule":
            if label in ("Today", "Tomorrow"):
                self.day, self.sel = label, 0
            elif label in TIMES:
                self.sel = TIMES.index(label)
            elif label == "Confirm":
                st["when"], self.sheet = [self.day, TIMES[self.sel]], None
        elif cmd == "tap" and self.sheet == "payment":
            if label == "AcmeFoods Employees":
                st["pay"], self.sheet = "corp", None
            elif label in ("Card", "4111 11** **** 1234"):
                st["pay"], self.sheet = "card", None
            elif label == "Close":
                self.sheet = None
        elif cmd == "tap" and self.mode == "checkout":
            if label in ("Delivery", "Pickup"):
                st["method"] = label.lower()
            elif label == app.NO_ADDRESS:
                self.sheet = "addresses"
            elif "•" in label:
                self.sheet = "location"  # recent addresses first, then "Choose another address"
            elif label == "Schedule":
                self.sheet = "schedule"
            elif "1234" in label or "Employees" in label:
                self.sheet = "payment"
            elif label in TIPS.values():
                st["tip"] = next(c for c, t in TIPS.items() if t == label)
            elif label in app.ORDER_BUTTONS:
                self.ordered += 1
                self.mode, self.screen = "done", self.after_order
                self.pressed_button = label
        elif cmd == "swipe" and self.mode == "checkout" and not self.sheet:
            self.pos = min(2, self.pos + 1) if req["y2"] < req["y"] else max(0, self.pos - 1)
        elif cmd == "key" and self.sheet:
            self.sheet = None
        if self.mode == "checkout":
            self.screen = self.build()
        return out


@pytest.fixture
def haru(phone, monkeypatch):
    async def no_sleep(s):
        return None

    monkeypatch.setattr(app.asyncio, "sleep", no_sleep)

    def make():
        d, _ = phone(rules=RULES)
        p = Checkout()
        d.services.device_side.client = p
        return d, p

    return make


LUNCH = {"venue": HARU, "method": "delivery", "address": "work", "when": "13:00", "pay": "corporate", "tip": "1"}


def test_the_picks_are_made_and_read_back(haru):
    d, p = haru()
    out = ask(d, "wolt.checkout", **LUNCH)
    assert out["ok"], out
    t = out["text"]
    assert "Deliver to: Work • Harbour Street 12 / To reception, Floor: 1" in t
    assert "When: Today, 13:00" in t and "Courier tip: 1.00 €" in t
    assert f"Payment: {CORP} - AcmeFoods Employees" in t and "TOTAL: 20.55 €" in t
    assert "wolt order 'https://wolt.com/en/cyp/limassol/restaurant/haruramen' --delivery --address 'work' --at '13:00' --pay 'corporate' --tip 1" in t
    assert p.ordered == 0 and p.st == {"method": "delivery", "address": 0, "when": ["Today", "13:00"], "pay": "corp",
                                       "tip": 100}
    taps = [c.get("expect") for c in p.calls if c["cmd"] == "tap"]
    assert "Save for future orders" not in taps and not {"Office Hub", "Add new address", "Cash"} & set(taps)


def test_a_label_only_checkout_shows_is_found_by_trying_the_saved_addresses(haru):
    d, p = haru()
    p.st["method"] = "delivery"
    assert ask(d, "wolt.checkout", venue=HARU, address="home")["ok"]
    assert p.st["address"] == 2  # Work and Office Hub were tried first, then Rose Lane 3 (Home)
    d, p = haru()
    out = ask(d, "wolt.checkout", venue=HARU, method="delivery", address="Mars base")
    assert "none of the owner's saved addresses" in out["error"] and "nothing new is added" in out["error"]
    assert p.ordered == 0 and "Add new address" not in str(p.calls)


def test_a_time_wolt_doesnt_offer_or_a_payment_that_isnt_saved_stops(haru):
    d, p = haru()
    assert "13:00 isn't offered" not in str(ask(d, "wolt.checkout", venue=HARU, when="13:00"))
    d, p = haru()
    assert "isn't offered" in ask(d, "wolt.checkout", venue=HARU, when="15:30")["error"]
    d, p = haru()
    assert "has no 13:02" in ask(d, "wolt.checkout", venue=HARU, when="13:02")["error"]
    d, p = haru()
    err = ask(d, "wolt.checkout", venue=HARU, pay="Revolut")["error"]
    assert "none of the owner's payment methods" in err and p.st["pay"] == "card" and p.sheet is None
    assert ask(d, "wolt.checkout", venue=HARU, pay="Acme")["ok"] and p.st["pay"] == "corp"
    assert "no 3.00 € tip button" in ask(d, "wolt.checkout", venue=HARU, tip="3")["error"]
    for bad in ({"tip": "lots"}, {"when": "1pm"}, {"method": "pickup", "address": "work"}):
        assert ask(d, "wolt.checkout", venue=HARU, **bad)["error"]


def test_a_scheduled_order_presses_schedule_order_once_with_the_same_picks(haru):
    d, p = haru()
    out = ask(d, "wolt.order", **LUNCH)
    assert out["approval"] and p.ordered == 0
    summary = items(d)[0]["summary"]
    assert "When: Today, 13:00" in summary and "presses Schedule order" in summary and "20.55 €" in summary
    p.st.update({"method": "pickup", "address": None, "when": None, "pay": "card", "tip": 0})  # say, the app forgot
    done = approve(d)
    assert done["status"] == "done", done
    assert p.ordered == 1 and p.pressed_button == "Schedule order"


def test_a_pick_that_turns_out_different_orders_nothing(haru):
    d, p = haru()
    ask(d, "wolt.order", venue=HARU, method="delivery", address="work", pay="corporate")
    p.total = lambda: 2300  # the venue's fees changed meanwhile
    assert p.ordered == 0 and "changed since the owner approved" in str(approve(d))

