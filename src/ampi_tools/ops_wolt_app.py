"""Wolt through the official app on Ampi's phone, signed in to the owner's account (docs/DEVICE.md). wolt.com's
website refuses automated use, so the whole Wolt adapter goes through the app: this module moves through its
screens and does checkout and ordering; ops_wolt.py searches, reads menus and fills the cart with it.

- `wolt.checkout`: opens the venue in the app, its saved cart, then checkout, and reads what Wolt shows there
  (items, delivery or pickup, address, time, payment, fees, tip, total). Asked to, it first picks there: delivery or
  pickup, one of the owner's saved addresses, a scheduled time, one of their saved payment methods, and one of Wolt's
  tip buttons. It never changes the cart, never adds an address or a card, and never presses Place/Schedule order.
- `wolt.order`: presses **Place order** (**Schedule order** for a scheduled time). The one Wolt action that always
  asks the owner, with the order as it was read (items, address, time, payment, tip, fees, total); right before the
  press it goes to checkout again, makes the same picks, reads it, and presses only if all of that is exactly what
  the owner approved. One press; whatever Wolt shows next is reported, never answered.

Everything else in Wolt doesn't ask. Changes (cart, checkout, order) are for the owner's own chat only; reads also for
the owner's approved watchers. The owner's [device] mode for the Wolt app counts: off or read refuses them all (moving
through the app is acting in it). Screens are recognised by the app's element ids and texts (Wolt 26.47, English);
anything else stops the step and says what is on screen.
"""

from __future__ import annotations

import asyncio
import re
import time
from typing import Any

from . import ops_device as dev
from .ops import FIELDS, OPS, PRE_RESOLVE, Op, Result, Services, _choice, _text, need
from .todoist import ToolError
from .wolt import is_link, money, one_line

WOLT = "com.wolt.android"
HOME_LINK = "https://wolt.com/en/discovery"  # the app opens its home for it
READ_OPS = frozenset({"wolt.venues", "wolt.venue", "wolt.menu", "wolt.item", "wolt.cart", "wolt.carts", "wolt.orders"})
CHANGE_OPS = frozenset({"wolt.add", "wolt.remove", "wolt.checkout", "wolt.order"})
SEARCH_FIELD = "Search restaurants, stores, items"
STORE_SEARCH = "Search this store"
STEPS_WAIT = 25  # seconds for the app to get from the venue link to checkout
SCROLLS = 8  # at most this many swipes to read a cart or a checkout
PLACE = "Place order"
SCHEDULE_ORDER = "Schedule order"  # the same button, when a time is scheduled
ORDER_BUTTONS = (PLACE, SCHEDULE_ORDER)
NO_ADDRESS = "Please add a delivery address"
BOTTOM = ORDER_BUTTONS + ("Continue", NO_ADDRESS)  # the bar at the bottom of checkout: nothing under it is pressed
MORE_ADDRESSES = "Choose another address"  # (the "Location" sheet, from the address at checkout)
DELIVERY_MARKS = ("Leave order at the door", "Send as a gift", NO_ADDRESS)
STOP_AFTER_ADDRESS = ("Leave order at the door", "Send as a gift", "When?", "Add a message for the courier")
TIP_RE = re.compile(r"^(?:(\d{1,2})\s?%|€?\s?(\d{1,2})(?:[.,](\d{1,2}))?\s?€?)$")
WHEN_RE = re.compile(r"^(?:(today|tomorrow)\s+)?([01]?\d|2[0-3])[:.]([0-5]\d)$", re.I)
HHMM_RE = re.compile(r"^\d\d:\d\d$")
CORPORATE = ("corporate", "company", "work", "business", "employer")  # a company's budget, under its company's name
NOT_COMPANY = ("Credit and debit cards", "Other methods")
MONEY_RE = re.compile(r"(?<![\d.,])(\d{1,5}(?:[.,]\d{3})*)[.,](\d{2})(?![\d])")
CARD_RE = re.compile(r"\*{4}\s?(\d{4})")
CHARGED_RE = re.compile(r"^Will be charged for (.+)$")


# --- reading Wolt's screens -------------------------------------------------------------------------------------

def cents(text: str) -> int | None:
    """"34,54 €", "€15.00", "1 234,50 €" → 3454, 1500, 123450; None without an amount."""
    m = MONEY_RE.search(str(text or "").replace("\xa0", " ").replace("⁠", "").replace(" ", ""))
    return int(re.sub(r"[.,]", "", m.group(1))) * 100 + int(m.group(2)) if m else None


def _rid(n: dict) -> str:
    return str(n.get("rid") or "").rsplit("/", 1)[-1]


def _label(n: dict) -> str:
    return str(n.get("text") or "").strip() or str(n.get("desc") or "").strip()


def wolt_nodes(layout: dict) -> list[dict]:
    """Wolt's own elements, in the order the screen lists them (nothing of other windows, nor Wolt's in-app
    notifications sliding over the top, "The staff has seen your order", nor the bubble it floats for an order on its
    way, "13:00": they are never read as the screen's, nor pressed)."""
    wins = {w.get("i") for w in layout.get("windows") or [] if w.get("app") == WOLT}
    nodes, bubble = [], set()
    for n in layout.get("nodes") or []:
        if n.get("w") not in wins:
            continue
        if _rid(n) == "bubblesLayout" or n.get("p") in bubble:  # the bubble Wolt floats for an order on its way
            bubble.add(n.get("i"))
            continue
        nodes.append(n)
    notes = [n["b"] for n in nodes if _rid(n) == "InAppNotification" and n.get("b")]
    inside = (lambda n, b: b[0] <= n["b"][0] and n["b"][2] <= b[2] and b[1] <= n["b"][1] and n["b"][3] <= b[3])
    return [n for n in nodes if not any(inside(n, b) for b in notes)]


def _with(nodes: list[dict], text: str) -> list[dict]:
    return [n for n in nodes if _label(n) == text]


def _visible(n: dict) -> bool:
    b = n.get("b") or [0, 0, 0, 0]
    return b[2] - b[0] > 2 and b[3] - b[1] > 2


def kind(layout: dict) -> str:
    """Which of Wolt's screens this is: dialog, checkout, cart, item (an item's sheet over its venue), storesearch
    (a venue's own search), venue, search, results (the search's results), orders, home, signin, or other."""
    if layout.get("app") != WOLT:
        return "other"
    nodes = wolt_nodes(layout)
    rids = {_rid(n) for n in nodes}
    texts = {_label(n) for n in nodes}
    if "Continue order?" in texts and "Continue order" in texts:
        return "dialog"
    if "rvCheckout" in rids:
        return "checkout"
    if "Your order" in texts and ({"tvCount", "tvCartEmptyTitle"} & rids):
        return "cart"
    if "unified-store-item-detail-root" in rids:
        return "item"
    if STORE_SEARCH in texts or "store_search_section_title" in rids or \
            any(_rid(n) == "header-row" and _label(n).endswith(", Show items") for n in nodes):
        return "storesearch"
    if "store-name" in rids or "unified-store-ready" in rids:  # (the name scrolls away with the header)
        return "venue"
    if "sr_rv_main" in rids:
        return "results"
    if "Your orders" in texts and {"Shopping carts", "Order again"} <= texts:
        return "orders"
    if any(_label(n) in (SEARCH_FIELD, "Close search") for n in nodes) or \
            {"autocomplete-store-suggestion", "suggestion-row"} & rids:
        return "search"
    if "Search Wolt" in texts and "Orders and carts" in texts:
        return "home"
    if {"Continue with Google", "Continue with email", "Check your email!"} & texts:
        return "signin"
    return "other"


def title(layout: dict) -> str:
    n = next((n for n in wolt_nodes(layout) if _rid(n) in ("tvTitle", "store-name") and _label(n)), None)
    return one_line(_label(n), 100) if n else ""


def what_is_there(layout: dict) -> str:
    """A few texts of the screen, to say where the app stopped (venue-written text: cleaned, short)."""
    texts = []
    for n in wolt_nodes(layout):
        t = one_line(n.get("text"), 60)
        if t and _visible(n) and t not in texts:
            texts.append(t)
    return f"{layout.get('app') or '?'}: " + (" · ".join(texts[:8]) or "(nothing readable)")


def cart_lines(nodes: list[dict]) -> list[dict]:
    """The cart's order lines: count, name, chosen options, price. Recommendations below them are left out."""
    lines: list[dict] = []
    cur: dict | None = None
    for n in nodes:
        rid, t = _rid(n), str(n.get("text") or "").strip()
        if t in ("Recommended for you", "Unlock savings"):  # Wolt's suggestions below (in the same kind of box)
            break
        if rid == "tvCount" and t.isdigit():
            cur = {"count": int(t), "name": "", "options": "", "price": None}
            lines.append(cur)
        elif cur is not None and rid == "tvName" and not cur["name"]:
            cur["name"] = one_line(t, 120)
        elif cur is not None and rid == "tvDescription" and not cur["options"]:
            cur["options"] = one_line(t.replace("\n", "; "), 300)
        elif cur is not None and rid == "tvPrimary" and cur["price"] is None:
            cur["price"] = cents(t)
    return [ln for ln in lines if ln["name"]]


def rows(nodes: list[dict], width: int) -> dict[str, int]:
    """Summary rows: a label on the left, its amount at the right edge on the same line ("Item subtotal", "Total"…)."""
    out: dict[str, int] = {}
    right = [n for n in nodes if (n.get("b") or [0])[2] >= width * 0.9 and cents(n.get("text")) is not None]
    for n in nodes:
        b, t = n.get("b") or [0, 0, 0, 0], one_line(n.get("text"), 60)
        if not t or b[0] > width * 0.3 or cents(t) is not None or not _visible(n):
            continue
        mid = (b[1] + b[3]) / 2
        same = [r for r in right if r["b"][1] <= mid <= r["b"][3]]
        if same:
            out.setdefault(t, cents(max(same, key=lambda r: r["b"][2])["text"]))
    return out


def checkout_part(layout: dict, acc: dict) -> None:
    """Adds what this part of the checkout screen shows to `acc` (the screen is read in a few scrolls)."""
    nodes = wolt_nodes(layout)
    width = max([(w.get("b") or [0, 0, 1080, 0])[2] for w in layout.get("windows") or []] + [1080])
    acc.setdefault("venue", title(layout))
    texts = [(str(n.get("text") or "").strip(), n) for n in nodes if _visible(n)]
    if "Pickup" in [t for t, _ in texts] and "method" not in acc:  # the top of checkout: Delivery | Pickup
        acc["method"] = "delivery" if {t for t, _ in texts} & set(DELIVERY_MARKS) else "pickup"
        if address_lines(layout):
            acc["address"] = address_lines(layout)
    for i, (t, _) in enumerate(texts):
        m = CARD_RE.search(t)
        if m and "card" not in acc:
            acc["card"] = m.group(1)
        m = CHARGED_RE.match(t)
        if m and "charged" not in acc:
            acc["charged"] = cents(m.group(1))
            if i:
                acc["payment"] = one_line(texts[i - 1][0], 120)  # the payment method's line, right above
        if t == "Schedule" and i + 1 < len(texts) and "when" not in acc:
            nxt = texts[i + 1][0]
            acc["when"] = "as soon as possible" if nxt.startswith("Choose a") else one_line(nxt, 40)
    for k, v in rows(nodes, width).items():
        acc.setdefault("rows", {}).setdefault(k, v)
    buttons = [t for t, _ in texts if t in BOTTOM]
    if buttons:
        acc["button"] = next((b for b in ORDER_BUTTONS if b in buttons), buttons[-1])


def address_lines(layout: dict) -> list[str]:
    """The delivery address checkout shows under Delivery | Pickup ("Work • Street 1", details…); [] when none."""
    texts = [str(n.get("text") or "").strip() for n in wolt_nodes(layout) if _visible(n)]
    if "Pickup" not in texts:
        return []
    addr = []
    for t in texts[texts.index("Pickup") + 1:]:
        if t in STOP_AFTER_ADDRESS or t == NO_ADDRESS:
            break
        if t:
            addr.append(one_line(t, 120))
    return addr[:4]


def fingerprint(r: dict) -> dict:
    """What must not change between the owner's approval and the press."""
    return {"venue": r.get("venue"), "lines": [(ln["count"], ln["name"], ln["options"], ln["price"]) for ln in r["lines"]],
            "method": r.get("method"), "address": r.get("address"), "when": r.get("when"), "payment": r.get("payment"),
            "card": r.get("card"), "total": r.get("total"), "button": r.get("button")}


def is_tip(label: str) -> bool:
    return "tip" in label.casefold()


def summary_text(r: dict) -> str:
    """The order as Wolt's checkout shows it: items, where, when, payment, every fee row, the tip, the total."""
    out = [f"Wolt order at {r['venue']} (Ampi's phone, the owner's account):", "  Items:"]
    out += [f"    {ln['count']}× {ln['name']}" + (f" ({ln['options']})" if ln["options"] else "") +
            (f": {money(ln['price'])}" if ln["price"] is not None else "") for ln in r["lines"]]
    if r.get("method") == "pickup":
        out.append("  Pickup at the venue")
    else:
        out.append("  Deliver to: " + (" / ".join(r["address"]) if r.get("address") else "(not shown)"))
    out.append(f"  When: {r.get('when') or 'as soon as possible'}")
    rows_ = r.get("rows") or {}
    for k, v in rows_.items():
        if k != "Total" and not is_tip(k):
            out.append(f"  {k}: {money(v)}")
    tips = [(k, v) for k, v in rows_.items() if is_tip(k)]
    out.append("  Courier tip: " + (", ".join(money(v) for _, v in tips) if tips else "none"))
    paid = (f"card ending {r['card']}" if r.get("card") else r.get("payment") or "(not shown)")
    out.append(f"  Payment: {paid}")
    out.append(f"  TOTAL: {money(r['total'])}")
    return "\n".join(out)


# --- moving through the app -------------------------------------------------------------------------------------

def allowed(s: Services) -> None:
    mode = dev.mode_of(s, WOLT)
    if mode in ("off", "read"):
        raise ToolError(f"the Wolt app on Ampi's phone is {mode} for Ampi (the owner's [device] settings)")


class Moving(ToolError):
    """The screen was still changing (a dialog closing, a page sliding in): nothing was pressed; read it again."""


async def screen(s: Services) -> dict:
    # The phone's screen turns off 30 s after the last touch, and Ampi Device's presses don't count as touches: a
    # checkout with picks takes longer. So every read wakes it first (nothing happens when it is on); a press made
    # just as it went off is refused by the phone (it isn't Wolt there) and read again.
    await dev.side(s).client.call({"cmd": "wake"})
    layout = await dev._guard(s, acts=True, reading=True)
    for _ in range(3):
        got = note_button(layout)
        if got is None:
            break
        # Wolt's own banner over the top ("The staff has seen your order"): its "Got it!" only closes it.
        x, y = dev._center(got)
        try:
            await dev._act(s, {"app": WOLT}, {"cmd": "tap", "x": x, "y": y, "expect": "Got it!", "long": False})
        except ToolError:
            pass
        await asyncio.sleep(0.8)
        layout = await dev._guard(s, acts=True, reading=True)
    return layout


def note_button(layout: dict) -> dict | None:
    """The "Got it!" of a banner Wolt slides over the top of its screens, if one is there."""
    wins = {w.get("i") for w in layout.get("windows") or [] if w.get("app") == WOLT}
    nodes = [n for n in layout.get("nodes") or [] if n.get("w") in wins]
    notes = [n["b"] for n in nodes if _rid(n) == "InAppNotification" and n.get("b")]
    for n in nodes:
        b = n.get("b") or [0, 0, 0, 0]
        if _label(n) == "Got it!" and _visible(n) and any(
                nb[0] <= b[0] and b[2] <= nb[2] and nb[1] <= b[1] and b[3] <= nb[3] for nb in notes):
            return n
    return None


async def press(s: Services, layout: dict, text: str, lowest: bool = False) -> None:
    """Presses Wolt's element labelled `text`, after checking on the phone that it is still what is at that point."""
    hits = [n for n in _with(wolt_nodes(layout), text) if _visible(n)]
    if not hits:
        raise ToolError(f"“{text}” isn't on Wolt's screen now; " + what_is_there(layout))
    if len(hits) > 1 and not lowest:
        raise ToolError(f"{len(hits)} elements say “{text}” on Wolt's screen; nothing was pressed")
    await press_node(s, max(hits, key=lambda n: n["b"][1]), layout)


def _named_at(layout: dict, w: Any, x: int, y: int) -> dict | None:
    """What the phone names at a point: the smallest labelled element there (as Ampi Device's `at`). Wolt keeps
    checkout's elements under its sheets, so under a sheet's row that can be checkout's text, not the row."""
    best: dict | None = None
    for n in layout.get("nodes") or []:
        b = n.get("b") or [0, 0, 0, 0]
        if n.get("w") == w and _label(n) and b[0] <= x < b[2] and b[1] <= y < b[3]:
            if best is None or (b[2] - b[0]) * (b[3] - b[1]) < (best["b"][2] - best["b"][0]) * (best["b"][3] - best["b"][1]):
                best = n
    return best


def aim(layout: dict | None, n: dict) -> tuple[int, int]:
    """A point of `n` where the phone names `n` itself (its middle when nothing smaller covers it)."""
    if layout is None:
        return dev._center(n)
    b = n["b"]
    pts = [dev._center(n)] + [(b[0] + (b[2] - b[0]) * (2 * i + 1) // 20, b[1] + (b[3] - b[1]) * (2 * j + 1) // 10)
                              for j in range(5) for i in range(10)]
    for x, y in pts:
        if _named_at(layout, n.get("w"), x, y) is n:
            return x, y
    raise Moving(f"“{_label(n)}” is covered on Wolt's screen; nothing was pressed")


async def press_node(s: Services, n: dict, layout: dict | None = None) -> None:
    """Presses that element of Wolt's, after checking on the phone that it is still what is at that point."""
    text = _label(n)
    x, y = aim(layout, n)
    at = await dev._at(s, x, y)
    if at.get("app") != WOLT or str(at.get("label") or "").strip() != text:
        raise Moving("Wolt's screen changed while it was read; nothing was pressed")
    await dev._act(s, {"app": WOLT}, {"cmd": "tap", "x": x, "y": y, "expect": text, "long": False})


async def scroll(s: Services, layout: dict, up: bool = False) -> None:
    """One swipe in the middle of Wolt's screen (never at the edges: those are the system's gestures); `up` goes back
    towards the top."""
    h = dev._height(layout)
    x, y, y2 = 540, int(h * 0.68), int(h * 0.3)
    if up:
        y, y2 = y2, y
    at = await dev._at(s, x, y)
    if at.get("app") != WOLT:
        raise ToolError("something other than Wolt is on the phone's screen now; stopped")
    await dev._act(s, {"app": WOLT}, {"cmd": "swipe", "x": x, "y": y, "x2": x, "y2": y2, "ms": 450})
    await asyncio.sleep(0.8)


async def settle(s: Services, ok, what: str) -> dict:
    """Reads the screen until `ok(layout)` (a sheet sliding in or out, a choice being saved)."""
    deadline = time.monotonic() + STEPS_WAIT
    while True:
        await asyncio.sleep(1.0)
        layout = await screen(s)
        if ok(layout):
            return layout
        if time.monotonic() >= deadline:
            raise ToolError(f"Wolt didn't show {what}; " + what_is_there(layout))


def norm(x: str) -> str:
    return re.sub(r"\W+", " ", x.casefold()).strip()


def same_name(a: str, b: str) -> bool:
    return bool(a and b) and (norm(a) == norm(b) or norm(a).startswith(norm(b)) or norm(b).startswith(norm(a)))


def pick_named(q: str, names: list[str], what: str) -> int:
    """The one of `names` that is `q`: the same words, else the only one starting with them, else the only one that
    has them; otherwise it says which there are."""
    nq = norm(q)
    for test in (lambda n: norm(n) == nq, lambda n: norm(n).startswith(nq),
                 lambda n: re.search(r"(?<!\w)" + re.escape(nq) + r"(?!\w)", norm(n)) is not None):
        hits = [i for i, n in enumerate(names) if test(n)]
        if len(hits) == 1:
            return hits[0]
        if len(hits) > 1:
            raise ToolError(f"several {what}s are “{q}”: " + "; ".join(one_line(names[i], 80) for i in hits[:8])
                            + ". Say which, in full")
    raise ToolError(f"no {what} “{q}” there" + (" (Wolt shows: " + "; ".join(one_line(n, 60) for n in names[:12]) + ")"
                                                 if names else ""))


async def wake(s: Services) -> None:
    woke = await dev.side(s).client.call({"cmd": "wake"})  # (the screen turns off after a while: nothing to read then)
    if not woke.get("screen_on", True):
        raise ToolError("Ampi's phone didn't turn its screen on; nothing was done")


async def wait_for(s: Services, kinds: tuple[str, ...], what: str, dialog: bool = True) -> dict:
    """Reads the screen until it is one of `kinds`; "Continue order?" (a cart saved at a venue) is answered with
    Continue order, which keeps that cart."""
    deadline = time.monotonic() + STEPS_WAIT
    dialogs = 0
    while True:
        await asyncio.sleep(1.0)
        layout = await screen(s)
        k = kind(layout)
        if k in kinds:
            return layout
        if k == "dialog" and dialog and dialogs < 3:
            try:
                await press(s, layout, "Continue order")
                dialogs += 1
            except Moving:
                pass
            continue
        if k == "signin":
            raise ToolError("the Wolt app on Ampi's phone isn't signed in; the owner signs it in (email link)")
        if time.monotonic() >= deadline:
            raise ToolError(f"Wolt didn't show {what}; " + what_is_there(layout))


async def home(s: Services) -> dict:
    """The Wolt app's home (its own link opens it, from wherever the app was)."""
    await wake(s)
    await dev._act(s, {"app": WOLT}, {"cmd": "open", "link": HOME_LINK})
    return await wait_for(s, ("home",), "its home")


async def leave(s: Services) -> bool:
    """Back to the app's home with Back, the way a person leaves a venue: Wolt saves a cart changed at a venue to the
    owner's account only then (jumping away with a link drops the change). True once home is reached."""
    for _ in range(6):
        await asyncio.sleep(1.0)
        layout = await screen(s)
        k = kind(layout)
        if k == "home":
            return True
        if layout.get("app") != WOLT or k in ("signin", "dialog"):
            return False
        await dev._act(s, {"app": WOLT}, {"cmd": "key", "key": "back"})
    return False


async def type_into(s: Services, find, value: str, what: str) -> None:
    """Puts `value` into the text field find(layout) gives (replacing what it had)."""
    deadline = time.monotonic() + STEPS_WAIT
    while True:
        layout = await screen(s)
        n = find(layout)
        if n is not None:
            try:
                x, y = aim(layout, n)
                await dev._act(s, {"app": WOLT}, {"cmd": "act", "x": x, "y": y, "expect": _label(n),
                                                  "gesture": "set_text", "text": value})
                return
            except Moving:
                pass
        if time.monotonic() >= deadline:
            raise ToolError(f"{what} isn't on Wolt's screen; " + what_is_there(layout))
        await asyncio.sleep(0.7)


def field(*labels: str):
    """A text field: its own text, or the hint Wolt shows in it (as the phone names it)."""
    def find(layout: dict) -> dict | None:
        nodes = wolt_nodes(layout)
        for n in nodes:
            if "e" in (n.get("f") or "") and _visible(n):
                inner = [x for x in nodes if x.get("p") == n.get("i") and _label(x)]
                if _label(n) in labels or any(_label(x) in labels for x in inner):
                    return inner[0] if not _label(n) and inner else n
        return None
    return find


def store_suggestions(layout: dict) -> list[dict]:
    return [n for n in wolt_nodes(layout) if _rid(n) == "autocomplete-store-suggestion" and _label(n) and _visible(n)]


def suggestion_name(n: dict) -> str:
    """"Sushi Home, 9.6 star ratings, Opens in 33 mins, Wolt+" → "Sushi Home" (a name with a comma keeps it: the
    details start at the first part Wolt adds)."""
    parts = _label(n).split(", ")
    keep = [parts[0]]
    for p in parts[1:]:
        if re.search(r"star ratings|^\d+([.,]\d+)?\s?k?m$|^Opens|^Closed|^Sponsored|^Wolt\+|%|^Open until|min$", p):
            break
        keep.append(p)
    return ", ".join(keep)


async def search(s: Services, q: str) -> dict:
    """Wolt's search with `q` typed in (its suggestions showing)."""
    layout = await home(s)
    await tap(s, _labelled("Search Wolt"), "Search Wolt")
    await wait_for(s, ("search",), "its search")
    await type_into(s, field(SEARCH_FIELD), q, "The search field")
    deadline = time.monotonic() + STEPS_WAIT
    while True:
        await asyncio.sleep(1.2)
        layout = await screen(s)
        if kind(layout) == "search" and any(_rid(n) == "suggestion-row" for n in wolt_nodes(layout)):
            return layout
        if time.monotonic() >= deadline:
            raise ToolError("Wolt's search showed nothing for that; " + what_is_there(layout))


async def open_venue(s: Services, venue: str) -> tuple[dict, str]:
    """The venue's page in the app: a wolt.com link is opened there; a name is looked up in Wolt's search and the venue
    it suggests by that name is opened. Returns the page and the venue's name as Wolt shows it."""
    if is_link(venue):
        await wake(s)
        await dev._act(s, {"app": WOLT}, {"cmd": "open", "link": venue})
        layout = await wait_for(s, ("venue",), "the venue")
        return layout, title(layout)
    layout = await search(s, venue)
    found = store_suggestions(layout)
    names = [suggestion_name(n) for n in found]
    i = pick_named(venue, names, "venue")
    name = names[i]
    await tap(s, _same(found[i]), name)
    layout = await wait_for(s, ("venue",), f"{name}'s page")
    if not same_name(title(layout), name):
        raise ToolError(f"Wolt opened {title(layout) or 'another venue'}, not {name}; stopped")
    return layout, title(layout)


async def to_cart(s: Services, venue: str) -> tuple[dict, str]:
    """The owner's saved cart at that venue, open in the app."""
    layout, name = await open_venue(s, venue)
    deadline = time.monotonic() + STEPS_WAIT
    while "View order" not in _texts(layout):
        if time.monotonic() >= deadline:
            raise ToolError(f"there's no cart at {name} in the owner's Wolt (add something first: `wolt add`)")
        await asyncio.sleep(1.0)
        layout = await screen(s)
    await tap(s, _labelled("View order"), "View order")
    layout = await wait_for(s, ("cart",), "the cart")
    if not same_name(title(layout), name):
        raise ToolError(f"the cart open in Wolt is {title(layout) or '?'}'s, not {name}; stopped")
    return layout, name


async def to_checkout(s: Services, venue: str, picks: dict | None = None) -> dict:
    """From the venue to its checkout, through the cart saved in the owner's account; makes the `picks` there
    (see choices()). Returns what was read: venue, lines (from the cart), method, address, when, payment, card, rows,
    total, button."""
    layout, name = await open_venue(s, venue)
    lines: list[dict] | None = None
    deadline = time.monotonic() + STEPS_WAIT
    pressed: set[str] = set()
    dialogs = 0
    while True:
        await asyncio.sleep(1.0)
        layout = await screen(s)
        k = kind(layout)
        try:
            if k == "dialog" and dialogs < 3:  # "You've got a cart saved for this venue": continue it
                await press(s, layout, "Continue order")  # (again if a press landed while it was still opening)
                dialogs += 1
                continue
            if k == "venue" and "View order" in {_label(n) for n in wolt_nodes(layout)} and "view" not in pressed:
                if not same_name(title(layout), name):
                    raise ToolError(f"Wolt opened {title(layout) or 'another venue'}, not {name}; stopped")
                await press(s, layout, "View order")
                pressed.add("view")
                continue
            if k == "cart" and "cart" not in pressed:
                if not same_name(title(layout), name):
                    raise ToolError(f"the cart open in Wolt is {title(layout) or '?'}'s, not {name}; stopped")
                lines = await read_cart(s, layout)
                if not lines:
                    raise ToolError(f"the cart at {name} is empty in Wolt; nothing to check out")
                layout = await screen(s)
                if kind(layout) != "cart":
                    raise ToolError("Wolt left the cart while it was read; " + what_is_there(layout))
                await press(s, layout, "Continue", lowest=True)
                pressed.add("cart")
                continue
        except Moving:
            if time.monotonic() >= deadline:
                raise
            continue  # a dialog still closing, a page still sliding in: read it again
        if k == "checkout":
            if lines is None:
                raise ToolError("Wolt went to checkout before its cart could be read; stopped")
            if not same_name(title(layout), name):
                raise ToolError(f"the checkout open in Wolt is {title(layout) or '?'}'s, not {name}; stopped")
            layout = await pick(s, layout, picks or {})
            return {**await read_checkout(s, await top(s, layout)), "lines": lines, "venue": name}
        elif k == "signin":
            raise ToolError("the Wolt app on Ampi's phone isn't signed in; the owner signs it in (email link)")
        elif time.monotonic() >= deadline:
            if k == "venue" and "view" not in pressed:
                raise ToolError(f"there's no cart at {name} in the owner's Wolt (add something first: `wolt add`)")
            raise ToolError("Wolt didn't get to checkout; it shows " + what_is_there(layout))


async def read_cart(s: Services, layout: dict) -> list[dict]:
    seen = cart_lines(wolt_nodes(layout))
    for _ in range(SCROLLS):
        nodes = wolt_nodes(layout)
        if {"Recommended for you", "Unlock savings"} & {_label(n) for n in nodes if _visible(n)} or \
                any(_rid(n) == "tvCartEmptyTitle" for n in nodes):
            return seen
        await scroll(s, layout)
        layout = await screen(s)
        if kind(layout) != "cart":
            raise ToolError("Wolt left the cart while it was read; " + what_is_there(layout))
        # A scroll shows some lines again: Wolt keeps one line per item and choice, so a line seen before is that line.
        keys = {tuple(x.values()) for x in seen}
        seen += [x for x in cart_lines(wolt_nodes(layout)) if tuple(x.values()) not in keys]
    raise ToolError("the cart is too long to read on the phone; check it in the app")


async def read_checkout(s: Services, layout: dict) -> dict:
    acc: dict[str, Any] = {}
    for _ in range(SCROLLS + 1):
        checkout_part(layout, acc)
        if acc.get("button") == PLACE and "Total" in (acc.get("rows") or {}):
            break
        await scroll(s, layout)
        layout = await screen(s)
        if kind(layout) != "checkout":
            raise ToolError("Wolt left checkout while it was read; " + what_is_there(layout))
    rows_ = acc.get("rows") or {}
    if acc.get("method") == "delivery" and not acc.get("address"):
        raise ToolError("Wolt's checkout has no delivery address chosen; pick a saved one (--address) or pickup")
    if "Total" not in rows_ or acc.get("button") not in ORDER_BUTTONS:
        raise ToolError("couldn't read Wolt's checkout to its end (total and Place order); check it on the phone")
    total = rows_["Total"]
    if acc.get("charged") is not None and acc["charged"] != total:
        raise ToolError(f"Wolt shows two totals ({money(total)} and {money(acc['charged'])}); check it on the phone")
    return {"method": acc.get("method"), "address": acc.get("address"), "when": acc.get("when"),
            "payment": acc.get("payment"), "card": acc.get("card"), "rows": rows_, "total": total,
            "button": acc["button"], "venue": acc.get("venue")}


# --- picks at checkout -------------------------------------------------------------------------------------------

def choices(a: dict) -> dict:
    """The picks asked for: method (delivery/pickup), address (words of a saved address or its label: "work"),
    when ([day, "HH:MM"]), pay (words of a saved payment method), tip (cents or "N%": one of Wolt's buttons)."""
    out: dict[str, Any] = {}
    m = a.get("method")
    if m:
        if m not in ("delivery", "pickup"):
            raise ToolError("method is delivery or pickup")
        out["method"] = m
    if a.get("address"):
        if out.get("method") == "pickup":
            raise ToolError("an address is for delivery, not pickup")
        out["address"] = one_line(a["address"], 80)
    if a.get("when"):
        w = WHEN_RE.match(str(a["when"]).strip())
        if not w:
            raise ToolError("--at takes HH:MM, today or `tomorrow HH:MM`")
        out["when"] = [(w.group(1) or "today").capitalize(), f"{int(w.group(2)):02d}:{w.group(3)}"]
    if a.get("pay"):
        out["pay"] = one_line(a["pay"], 80)
    if a.get("tip") not in (None, ""):
        m_ = TIP_RE.match(str(a["tip"]).strip())
        if not m_:
            raise ToolError("the tip is one of Wolt's tip buttons, as an amount (0, 1, 1.50) or a percentage (10%)")
        out["tip"] = f"{int(m_.group(1))}%" if m_.group(1) else \
            int(m_.group(2)) * 100 + int((m_.group(3) or "0").ljust(2, "0"))
    return out


def _words(q: str, text: str) -> bool:
    return bool(re.search(r"(?<!\w)" + re.escape(q.strip()) + r"(?!\w)", text, re.I))


def _texts(layout: dict) -> set[str]:
    return {_label(n) for n in wolt_nodes(layout) if _visible(n)}


def _bar_top(layout: dict) -> int:
    ys = [n["b"][1] for n in wolt_nodes(layout) if _label(n) in BOTTOM and _visible(n)]
    return min(ys) - 60 if ys else int(dev._height(layout) * 0.88)


def _pressable(layout: dict, n: dict | None) -> bool:
    """On screen, below Wolt's header and above the bottom bar (a press there would hit the bar)."""
    return bool(n) and _visible(n) and n["b"][1] > 280 and n["b"][3] < _bar_top(layout)


def sheet(layout: dict) -> list[dict]:
    """The elements of a sheet over checkout (Wolt lists them before checkout's own, which start at its Back)."""
    nodes = wolt_nodes(layout)
    cut = next((i for i, n in enumerate(nodes) if _rid(n) == "startIconWidget"), len(nodes))
    return nodes[:cut]


def _picked(nodes: list[dict], n: dict) -> bool:
    """A choice is picked when the clickable box around its text is checked (Wolt's tip, day and time buttons)."""
    x, y = dev._center(n)
    return any("X" in (b.get("f") or "") and b["b"][0] <= x < b["b"][2] and b["b"][1] <= y < b["b"][3]
               for b in nodes if b is not n)


def _row(nodes: list[dict], n: dict) -> dict | None:
    """The full-width clickable row holding `n` (a saved address, a payment method): its texts start at the left
    (not, say, the time badge Wolt floats at the right for an order on its way)."""
    if n["b"][0] > 400:
        return None
    x, y = dev._center(n)
    rows = [b for b in nodes if "c" in (b.get("f") or "") and b["b"][2] - b["b"][0] >= 900
            and b["b"][0] <= x < b["b"][2] and b["b"][1] <= y < b["b"][3]]
    return min(rows, key=lambda b: b["b"][3] - b["b"][1]) if rows else None


async def top(s: Services, layout: dict) -> dict:
    """Back to the top of checkout (Delivery | Pickup in view)."""
    for _ in range(SCROLLS):
        if "Pickup" in _texts(layout):
            return layout
        await scroll(s, layout, up=True)
        layout = await screen(s)
        if kind(layout) != "checkout":
            raise ToolError("Wolt left checkout; " + what_is_there(layout))
    raise ToolError("couldn't get back to the top of Wolt's checkout")


async def reach(s: Services, layout: dict, find, what: str) -> tuple[dict, dict]:
    """Scrolls checkout down from its top until find(layout) gives an element that can be pressed."""
    layout = await top(s, layout)
    for _ in range(SCROLLS + 1):
        n = find(layout)
        if _pressable(layout, n):
            return layout, n
        if "Total" in _texts(layout) and n is None:
            break
        await scroll(s, layout)
        layout = await screen(s)
        if kind(layout) != "checkout":
            raise ToolError("Wolt left checkout; " + what_is_there(layout))
    raise ToolError(f"{what} isn't on Wolt's checkout; " + what_is_there(layout))


def _labelled(text: str):
    return lambda layout: next((n for n in wolt_nodes(layout) if _label(n) == text and _visible(n)), None)


def _in_sheet(text: str):
    return lambda layout: next((n for n in sheet(layout) if _label(n) == text and _visible(n)), None)


def _same(n: dict):
    """That element again, in a later read of a screen that doesn't scroll (its text, at the same height)."""
    return lambda layout: next((x for x in wolt_nodes(layout) if _label(x) == _label(n) and _visible(x)
                                and abs(x["b"][1] - n["b"][1]) < 8), None)


def _can_press(find):
    return lambda layout: (lambda n: n if _pressable(layout, n) else None)(find(layout))


async def tap(s: Services, find, what: str) -> None:
    """Presses what find(layout) gives, reading the screen again while it is still moving (a sheet sliding in, a
    list settling); nothing is pressed while it moves."""
    deadline = time.monotonic() + STEPS_WAIT
    while True:
        layout = await screen(s)
        n = find(layout)
        if n is not None:
            try:
                await press_node(s, n, layout)
                return
            except Moving:
                if time.monotonic() >= deadline:
                    raise
        elif time.monotonic() >= deadline:
            raise ToolError(f"{what} isn't on Wolt's screen; " + what_is_there(layout))
        await asyncio.sleep(0.7)


async def pick(s: Services, layout: dict, picks: dict) -> dict:
    """Makes the picks at checkout, top to bottom; each is checked on screen after it's made, and skipped when
    checkout already shows it."""
    if picks.get("method"):
        layout = await pick_method(s, layout, picks["method"])
    if picks.get("address"):
        layout = await pick_address(s, layout, picks["address"])
    if picks.get("when"):
        layout = await pick_when(s, layout, *picks["when"])
    if picks.get("pay"):
        layout = await pick_payment(s, layout, picks["pay"])
    if picks.get("tip") is not None:
        layout = await pick_tip(s, layout, picks["tip"])
    return layout


def _method(layout: dict) -> str:
    return "delivery" if _texts(layout) & set(DELIVERY_MARKS) else "pickup"


async def pick_method(s: Services, layout: dict, method: str) -> dict:
    layout = await top(s, layout)
    if _method(layout) == method:
        return layout
    tab = "Delivery" if method == "delivery" else "Pickup"
    await tap(s, _labelled(tab), tab)
    return await settle(s, lambda l: kind(l) == "checkout" and "Pickup" in _texts(l) and _method(l) == method,
                        f"{method} picked")


async def pick_address(s: Services, layout: dict, q: str) -> dict:
    """One of the owner's saved addresses: the one whose lines have those words, as Wolt's address list or checkout
    shows them (a label like Work shows only at checkout, so each saved address may be tried in turn)."""
    layout = await top(s, layout)
    tried: set[tuple] = set()
    for _ in range(SCROLLS):
        lines = address_lines(layout)
        if lines and _words(q, " / ".join(lines)):
            return layout
        def opener(l):
            first = address_lines(l)
            return _labelled(first[0] if first else NO_ADDRESS)(l)

        await tap(s, opener, "The checkout's address")
        listing = await settle(s, lambda l: {"Saved addresses", MORE_ADDRESSES} & _texts(l), "the saved addresses")
        if "Saved addresses" not in _texts(listing):  # a short "Location" sheet of recent ones first
            await tap(s, _labelled(MORE_ADDRESSES), MORE_ADDRESSES)
            listing = await settle(s, lambda l: "Saved addresses" in _texts(l), "the saved addresses")
        nodes = wolt_nodes(listing)
        saved: list[tuple[tuple, dict]] = []
        for n in nodes:
            row = _row(nodes, n)
            if row is None or not str(n.get("text") or "").strip() or _label(n) == "Add new address":
                continue
            words = tuple(_label(t) for t in nodes if str(t.get("text") or "").strip() and _row(nodes, t) is row)
            if not any(k == words for k, _ in saved):
                saved.append((words, n))
        named = [x for x in saved if _words(q, " / ".join(x[0]))]
        left = [x for x in (named or saved) if x[0] not in tried]
        if not left:
            await dev._act(s, {"app": WOLT}, {"cmd": "key", "key": "back"})
            raise ToolError(f"none of the owner's saved addresses in Wolt is “{q}” (they are: "
                            + "; ".join(" / ".join(k) for k, _ in saved) + "); nothing new is added")
        words, n = left[0]
        tried.add(words)
        await tap(s, _same(n), " / ".join(words))
        layout = await settle(s, lambda l: kind(l) == "checkout" and "Pickup" in _texts(l), "checkout again")
    raise ToolError(f"couldn't pick the address “{q}” in Wolt")


async def pick_when(s: Services, layout: dict, day: str, hhmm: str) -> dict:
    """Schedule: that day (Today/Tomorrow) and time, from Wolt's list of times (tapping a time moves the list)."""
    def shown(l):
        t = [str(n.get("text") or "").strip() for n in wolt_nodes(l) if _visible(n)]
        i = t.index("Schedule") if "Schedule" in t else -1
        return t[i + 1] if 0 <= i < len(t) - 1 else ""

    def done(l):
        return day.casefold() in shown(l).casefold() and hhmm in shown(l)

    layout, n = await reach(s, layout, _labelled("Schedule"), "Schedule")
    if done(layout):
        return layout
    await tap(s, _can_press(_labelled("Schedule")), "Schedule")
    sh = await settle(s, lambda l: "Confirm" in {_label(x) for x in sheet(l)}, "the schedule")
    d = next((x for x in sheet(sh) if _label(x) == day and _visible(x)), None)
    if d is None:
        raise ToolError(f"Wolt doesn't offer {day.lower()} for this order")
    if not _picked(sheet(sh), d):
        await tap(s, _in_sheet(day), day)
        sh = await settle(s, lambda l: "Confirm" in {_label(x) for x in sheet(l)}, "the schedule")
    for _ in range(60):
        nodes = sheet(sh)
        times = [x for x in nodes if HHMM_RE.match(_label(x)) and _visible(x) and x["b"][0] >= 500]
        if not times:
            raise ToolError("Wolt's schedule shows no times; " + what_is_there(sh))
        hit = next((x for x in times if _label(x) == hhmm), None)
        if hit is not None and _picked(nodes, hit):
            break
        labels = sorted(_label(x) for x in times)
        if hit is None and labels[0] < hhmm < labels[-1]:
            raise ToolError(f"Wolt has no {hhmm} {day.lower()} (it shows {', '.join(labels)})")
        step = hit or next(x for x in times if _label(x) == (labels[-1] if hhmm > labels[-1] else labels[0]))
        if hit is None and _picked(nodes, step):
            raise ToolError(f"Wolt's times {day.lower()} end at {_label(step)}; {hhmm} isn't offered")
        await tap(s, _in_sheet(_label(step)), _label(step))
        sh = await settle(s, lambda l: "Confirm" in {_label(x) for x in sheet(l)}, "the schedule")
    else:
        raise ToolError(f"couldn't reach {hhmm} in Wolt's schedule")
    await tap(s, _in_sheet("Confirm"), "Confirm")
    layout = await settle(s, lambda l: "Confirm" not in {_label(x) for x in sheet(l)} and kind(l) == "checkout",
                          "checkout again")
    layout, _ = await reach(s, layout, _labelled("Schedule"), "Schedule")
    if not done(layout):
        raise ToolError(f"Wolt's checkout shows “{shown(layout)}”, not {day} {hhmm}; nothing is ordered")
    return layout


def _payment_line(layout: dict) -> dict | None:
    nodes = [n for n in wolt_nodes(layout) if _visible(n) and str(n.get("text") or "").strip()]
    i = next((i for i, n in enumerate(nodes) if CHARGED_RE.match(str(n["text"]).strip())), 0)
    return nodes[i - 1] if i else None


def payment_rows(nodes: list[dict]) -> list[dict]:
    """Wolt's payment methods sheet: each method's texts, its first text's element, and the heading it is under
    (Credit and debit cards, a company's name, Other methods)."""
    out: list[dict] = []
    by_row: dict[int, dict] = {}
    heading = ""
    for x in nodes:
        t = _label(x) if str(x.get("text") or "").strip() else ""
        if not t:
            continue
        r = _row(nodes, x)
        if r is None:
            if t != "Payment methods":
                heading = t
            continue
        if id(r) not in by_row:
            by_row[id(r)] = {"node": x, "texts": [], "heading": heading}
            out.append(by_row[id(r)])
        by_row[id(r)]["texts"].append(t)
    return [r for r in out if "Add new card" not in r["texts"]]


def _pays_with(q: str, r: dict) -> bool:
    if q.strip().casefold() in CORPORATE:
        return bool(r["heading"]) and r["heading"] not in NOT_COMPANY
    return _words(q, " ".join([r["heading"], *r["texts"]]))


async def pick_payment(s: Services, layout: dict, q: str) -> dict:
    """One of the owner's saved payment methods, by words of its name or its company's ("corporate": the one
    under a company's name). Never adds one."""
    layout, n = await reach(s, layout, _payment_line, "The payment method")
    if q.strip().casefold() not in CORPORATE and _words(q, _label(n)):
        return layout
    await tap(s, _can_press(_payment_line), "The payment method")
    sh = await settle(s, lambda l: "Payment methods" in {_label(x) for x in sheet(l)}, "the payment methods")
    methods = payment_rows(sheet(sh))
    hits = [r for r in methods if _pays_with(q, r)]
    if len(hits) != 1:
        if "Close" in {_label(x) for x in sheet(sh)}:
            await tap(s, _in_sheet("Close"), "Close")
        raise ToolError(("several" if hits else "none") + f" of the owner's payment methods in Wolt match “{q}” ("
                        + "; ".join(" ".join(r["texts"][:2]) for r in methods) + "); nothing was picked")
    await tap(s, _in_sheet(_label(hits[0]["node"])), _label(hits[0]["node"]))
    layout = await settle(s, lambda l: "Payment methods" not in {_label(x) for x in sheet(l)}
                          and kind(l) == "checkout", "checkout again")
    layout, n = await reach(s, layout, _payment_line, "The payment method")
    name = _label(hits[0]["node"])
    if name.casefold() not in _label(n).casefold() and not _words(q, _label(n)):
        raise ToolError(f"Wolt's checkout shows “{_label(n)}” as payment, not {name}; nothing is ordered")
    return layout


def _tip_amount(t: str) -> int | None:
    c = cents(t)
    m = re.fullmatch(r"€\s?(\d{1,3})", t.strip())
    return c if c is not None else int(m.group(1)) * 100 if m else None


def tip_buttons(layout: dict) -> list[dict]:
    """Wolt's tip buttons under "Add courier tip": fixed amounts ("€1", "€1,50") at some venues, percentages of the
    order ("5%" over "1,70 €") at others. Each: its texts, the amount, the percentage, a text to press. Its custom
    tip and "Save for future orders" aren't buttons here."""
    nodes = wolt_nodes(layout)
    labels = [_label(n) for n in nodes]
    if "Add courier tip" not in labels:
        return []
    top = nodes[labels.index("Add courier tip")]["b"][3]
    out = []
    for box in nodes:
        b = box["b"]
        if "c" not in (box.get("f") or "") or b[1] < top or b[2] - b[0] > 400 or _rid(box) == "customTipButton":
            continue
        inner = [n for n in nodes if n is not box and str(n.get("text") or "").strip() and _visible(n)
                 and b[0] <= dev._center(n)[0] < b[2] and b[1] <= dev._center(n)[1] < b[3]]
        if not inner:
            continue
        texts = [_label(n) for n in inner]
        pct = next((x for x in texts if re.fullmatch(r"\d{1,2}%", x)), None)
        amount = next((a for a in (_tip_amount(x) for x in texts) if a is not None), None)
        out.append({"texts": texts, "pct": pct, "amount": amount, "node": inner[0]})
    return out


def _tip_is(button: dict, tip: int | str) -> bool:
    return button["pct"] == tip if isinstance(tip, str) else button["amount"] == tip


async def pick_tip(s: Services, layout: dict, tip: int | str) -> dict:
    """One of Wolt's tip buttons, by amount or percentage (never a custom tip, never "Save for future orders")."""
    shown = (tip if isinstance(tip, str) else money(tip))

    def find(l):
        buttons = tip_buttons(l)
        hit = next((b["node"] for b in buttons if _tip_is(b, tip)), None)
        if hit is None and buttons and all(_pressable(l, b["node"]) for b in buttons):
            raise ToolError(f"Wolt has no {shown} tip button here (it has: "
                            + ", ".join(" ".join(b["texts"]) for b in buttons) + "); a custom tip isn't supported")
        return hit

    layout, n = await reach(s, layout, find, f"The {shown} tip")
    if _picked(wolt_nodes(layout), n):
        return layout
    await tap(s, _can_press(find), shown)
    return await settle(s, lambda l: (lambda m: m is not None and _picked(wolt_nodes(l), m))(find(l)),
                        f"the {shown} tip picked")


# --- the operations ---------------------------------------------------------------------------------------------

def check(s: Services, ops: list[dict], origin: str) -> None:
    """Before anything is asked of the phone (server.run)."""
    mine = [o for o in ops if o["op"].startswith("wolt.")]
    if not mine:
        return
    for o in mine:
        if o["op"] in CHANGE_OPS and origin != "private":
            raise ToolError("changing anything in Wolt on Ampi's phone is only for the owner's own chat")
        if origin != "private" and not origin.startswith("watcher:"):
            raise ToolError("Wolt on Ampi's phone is only for the owner's own chat and approved watchers")
    if len(ops) > 1:
        raise ToolError("one Wolt action per request (each one moves the app on Ampi's phone)")
    dev.side(s)
    allowed(s)


def _quote(v: str) -> str:
    return "'" + v.replace("'", "'\\''") + "'"


def _again(venue: str, picks: dict) -> str:
    out = ["wolt order", _quote(venue)]
    if picks.get("method"):
        out.append("--" + picks["method"])
    if picks.get("address"):
        out.append(f"--address '{picks['address']}'")
    if picks.get("when"):
        out.append("--at '" + ("tomorrow " if picks["when"][0] == "Tomorrow" else "") + picks["when"][1] + "'")
    if picks.get("pay"):
        out.append(f"--pay '{picks['pay']}'")
    if picks.get("tip") is not None:
        out.append("--tip " + (picks["tip"] if isinstance(picks["tip"], str) else f"{picks['tip'] / 100:g}"))
    return " ".join(out)


async def app_checkout(s: Services, a: dict) -> Result:
    (venue,) = need(a, "venue")
    picks = choices(a)
    allowed(s)
    r = await to_checkout(s, venue, picks)
    return (summary_text(r) + "\nThis is Wolt's checkout on Ampi's phone, read just now; nothing was ordered. To order it "
            f"exactly like this: `{_again(venue, picks)}` (asks the owner).")


async def resolve_order(s: Services, a: dict) -> dict:
    (venue,) = need(a, "venue")
    picks = choices(a)
    allowed(s)
    r = await to_checkout(s, venue, picks)
    return {"resolved": {**r, "slug": venue, "picks": picks}}


async def app_order(s: Services, a: dict) -> Result:
    want = a.get("resolved")
    if not isinstance(want, dict):
        raise ToolError("internal: the checkout wasn't read first")
    allowed(s)  # again: the owner may have made Wolt stricter since approving
    now = await to_checkout(s, want["slug"], want.get("picks") or {})
    if fingerprint(now) != fingerprint(want):
        raise ToolError("Wolt's checkout changed since the owner approved; nothing was ordered. It now shows:\n"
                        + summary_text(now))
    button = want["button"]
    layout = await screen(s)
    if kind(layout) != "checkout" or button not in {_label(n) for n in wolt_nodes(layout)}:
        raise ToolError(f"{button} isn't on Wolt's screen now; nothing was ordered (" + what_is_there(layout) + ")")
    await press(s, layout, button)
    deadline = time.monotonic() + STEPS_WAIT
    while True:
        await asyncio.sleep(1.5)
        try:
            layout = await screen(s)
        except ToolError:
            layout = {}
        if layout and kind(layout) != "checkout":
            return (f"Pressed {button} for {money(want['total'])} at {want['venue']}. Wolt now shows "
                    + what_is_there(layout) + "\nIf that isn't the order's tracking screen, the owner checks Ampi's "
                    "phone: nothing more is pressed there.")
        if time.monotonic() >= deadline:
            return (f"Pressed {button} for {money(want['total'])} at {want['venue']}, but Wolt still shows checkout "
                    "after 25 s. The owner checks Ampi's phone (it isn't pressed again).")


async def describe_order(s: Services, a: dict) -> str:
    r = a.get("resolved") or {}
    return (summary_text(r) + f"\nAmpi presses {r.get('button') or PLACE} in the Wolt app on her phone: that payment "
            "is charged. Right before, checkout is read again; if anything differs, nothing is ordered.")


FIELDS.update({"method": _choice("delivery", "pickup"), "address": _text(80, True), "when": _text(20, True),
               "pay": _text(80, True), "tip": lambda v: str(v)[:8]})
OPS.update({
    "wolt.checkout": Op("wolt.checkout", False, app_checkout),
    "wolt.order": Op("wolt.order", True, app_order, describe_order, "PLACE WOLT ORDER"),
})
PRE_RESOLVE["wolt.order"] = resolve_order
