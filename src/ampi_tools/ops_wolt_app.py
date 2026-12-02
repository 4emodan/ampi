"""Wolt through the official app on Ampi's phone (the app channel of the Wolt adapter; docs/DEVICE.md).

Search, menus and filling a basket go through wolt.com's API (ops_wolt.py). The final steps go through the Wolt app
on Ampi's phone, signed in to the owner's account:

- `wolt.app_checkout`: opens the venue in the app, its saved cart, then checkout, and reads what Wolt shows there
  (items, delivery address, card, fees, total). It only opens screens: it never changes the cart, the address or the
  payment, and never presses Place order.
- `wolt.app_order`: presses **Place order**. Always asks the owner, with the checkout as it was read; right before the
  press it goes to checkout again and reads it, and presses only if items, address, card and total are exactly what
  the owner approved. One press; whatever Wolt shows next is reported, never answered.

Both are for the owner's own chat only, and follow the owner's [device] mode for the Wolt app: off or read refuses
them. Screens are recognised by the app's element ids and texts (Wolt 26.47, English); anything else stops the
step and says what is on screen.
"""

from __future__ import annotations

import asyncio
import re
import time
from typing import Any

from . import ops_device as dev
from .ops import OPS, PRE_RESOLVE, Op, Result, Services, need
from .todoist import ToolError
from .wolt import money, one_line, share_url, slug

WOLT = "com.wolt.android"
OPS_HERE = ("wolt.app_checkout", "wolt.app_order")
STEPS_WAIT = 25  # seconds for the app to get from the venue link to checkout
SCROLLS = 8  # at most this many swipes to read a cart or a checkout
PLACE = "Place order"
STOP_AFTER_ADDRESS = ("Leave order at the door", "Send as a gift", "When?", "Add a message for the courier")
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
    """Wolt's own elements, in the order the screen lists them (nothing of other windows)."""
    wins = {w.get("i") for w in layout.get("windows") or [] if w.get("app") == WOLT}
    return [n for n in layout.get("nodes") or [] if n.get("w") in wins]


def _with(nodes: list[dict], text: str) -> list[dict]:
    return [n for n in nodes if _label(n) == text]


def _visible(n: dict) -> bool:
    b = n.get("b") or [0, 0, 0, 0]
    return b[2] - b[0] > 2 and b[3] - b[1] > 2


def kind(layout: dict) -> str:
    """Which of Wolt's screens this is: dialog, venue, cart, checkout, signin, or other."""
    if layout.get("app") != WOLT:
        return "other"
    nodes = wolt_nodes(layout)
    rids = {_rid(n) for n in nodes}
    texts = {_label(n) for n in nodes}
    if "Continue order?" in texts and "Continue order" in texts:
        return "dialog"
    if "rvCheckout" in rids:
        return "checkout"
    if "Your order" in texts and "clItemContainer" in rids:
        return "cart"
    if "store-name" in rids:
        return "venue"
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
        if t == "Recommended for you":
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
    if "address" not in acc:
        after = next((i for i, (t, _) in enumerate(texts) if t == "Pickup"), None)
        if after is not None:
            addr = []
            for t, _ in texts[after + 1:]:
                if t in STOP_AFTER_ADDRESS:
                    break
                if t:
                    addr.append(one_line(t, 120))
            if addr:
                acc["address"] = addr[:4]
    for t, _ in texts:
        m = CARD_RE.search(t)
        if m and "card" not in acc:
            acc["card"] = m.group(1)
        m = CHARGED_RE.match(t)
        if m and "charged" not in acc:
            acc["charged"] = cents(m.group(1))
    for k, v in rows(nodes, width).items():
        acc.setdefault("rows", {}).setdefault(k, v)
    buttons = [t for t, _ in texts if t in (PLACE, "Continue")]
    if buttons:
        acc["button"] = PLACE if PLACE in buttons else buttons[0]


def fingerprint(r: dict) -> dict:
    """What must not change between the owner's approval and the press."""
    return {"venue": r.get("venue"), "lines": [(ln["count"], ln["name"], ln["options"], ln["price"]) for ln in r["lines"]],
            "address": r.get("address"), "card": r.get("card"), "total": r.get("total")}


def summary_text(r: dict) -> str:
    out = [f"Wolt order at {r['venue']} (Ampi's phone, the owner's account):"]
    out += [f"  {ln['count']}× {ln['name']}" + (f" ({ln['options']})" if ln["options"] else "") +
            (f": {money(ln['price'])}" if ln["price"] is not None else "") for ln in r["lines"]]
    out.append("  Deliver to: " + (" / ".join(r["address"]) if r.get("address") else "(pickup or not shown)"))
    for k, v in (r.get("rows") or {}).items():
        if k != "Total":
            out.append(f"  {k}: {money(v)}")
    out.append(f"  TOTAL: {money(r['total'])}" + (f", charged to the card ending {r['card']}" if r.get("card") else ""))
    return "\n".join(out)


# --- moving through the app -------------------------------------------------------------------------------------

def allowed(s: Services) -> None:
    mode = dev.mode_of(s, WOLT)
    if mode in ("off", "read"):
        raise ToolError(f"the Wolt app on Ampi's phone is {mode} for Ampi (the owner's [device] settings)")


class Moving(ToolError):
    """The screen was still changing (a dialog closing, a page sliding in): nothing was pressed; read it again."""


async def screen(s: Services) -> dict:
    return await dev._guard(s, acts=True, reading=True)


async def press(s: Services, layout: dict, text: str, lowest: bool = False) -> None:
    """Presses Wolt's element labelled `text`, after checking on the phone that it is still what is at that point."""
    hits = [n for n in _with(wolt_nodes(layout), text) if _visible(n)]
    if not hits:
        raise ToolError(f"“{text}” isn't on Wolt's screen now; " + what_is_there(layout))
    if len(hits) > 1 and not lowest:
        raise ToolError(f"{len(hits)} elements say “{text}” on Wolt's screen; nothing was pressed")
    n = max(hits, key=lambda n: n["b"][1])
    x, y = dev._center(n)
    at = await dev._at(s, x, y)
    if at.get("app") != WOLT or at.get("label") != text:
        raise Moving("Wolt's screen changed while it was read; nothing was pressed")
    await dev._act(s, {"app": WOLT}, {"cmd": "tap", "x": x, "y": y, "expect": text, "long": False})


async def scroll(s: Services, layout: dict) -> None:
    """One swipe up in the middle of Wolt's screen (never at the edges: those are the system's gestures)."""
    h = dev._height(layout)
    x, y = 540, int(h * 0.68)
    at = await dev._at(s, x, y)
    if at.get("app") != WOLT:
        raise ToolError("something other than Wolt is on the phone's screen now; stopped")
    await dev._act(s, {"app": WOLT}, {"cmd": "swipe", "x": x, "y": y, "x2": x, "y2": int(h * 0.3), "ms": 450})
    await asyncio.sleep(0.8)


async def venue_link(s: Services, venue: str) -> tuple[str, str]:
    w = s.wolt_client
    if w is None:
        raise ToolError("Wolt isn't set up")
    st = await w.venue_static(venue)
    v = st.get("venue") or {}
    url = share_url(v.get("share_url"))
    if not url:
        raise ToolError("Wolt didn't return that venue's link")
    return re.sub(r"[?#].*", "", url), one_line(v.get("name"), 100)


def same_name(a: str, b: str) -> bool:
    norm = (lambda x: re.sub(r"\W+", " ", x.casefold()).strip())
    return bool(a and b) and (norm(a) == norm(b) or norm(a).startswith(norm(b)) or norm(b).startswith(norm(a)))


async def to_checkout(s: Services, venue: str) -> dict:
    """From the venue's link to its checkout, through the cart saved in the owner's account. Returns what was read:
    venue, lines (from the cart), address, card, rows, total, button."""
    url, name = await venue_link(s, venue)
    woke = await dev.side(s).client.call({"cmd": "wake"})  # (the screen turns off after a while: nothing to read then)
    if not woke.get("screen_on", True):
        raise ToolError("Ampi's phone didn't turn its screen on; nothing was done")
    await dev._act(s, {"app": WOLT}, {"cmd": "open", "link": url})
    lines: list[dict] | None = None
    deadline = time.monotonic() + STEPS_WAIT
    pressed: set[str] = set()
    while True:
        await asyncio.sleep(1.0)
        layout = await screen(s)
        k = kind(layout)
        try:
            if k == "dialog" and "dialog" not in pressed:  # "You've got a cart saved for this venue": continue it
                await press(s, layout, "Continue order")
                pressed.add("dialog")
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
            return {**await read_checkout(s, layout), "lines": lines, "venue": name}
        elif k == "signin":
            raise ToolError("the Wolt app on Ampi's phone isn't signed in; the owner signs it in (email link)")
        elif time.monotonic() >= deadline:
            if k == "venue" and "view" not in pressed:
                raise ToolError(f"there's no cart at {name} in the owner's Wolt (fill one first: `wolt basket`)")
            raise ToolError("Wolt didn't get to checkout; it shows " + what_is_there(layout))


async def read_cart(s: Services, layout: dict) -> list[dict]:
    seen = cart_lines(wolt_nodes(layout))
    for _ in range(SCROLLS):
        texts = {_label(n) for n in wolt_nodes(layout)}
        if "Recommended for you" in texts:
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
    if "Total" not in rows_ or acc.get("button") != PLACE:
        raise ToolError("couldn't read Wolt's checkout to its end (total and Place order); check it on the phone")
    total = rows_["Total"]
    if acc.get("charged") is not None and acc["charged"] != total:
        raise ToolError(f"Wolt shows two totals ({money(total)} and {money(acc['charged'])}); check it on the phone")
    return {"address": acc.get("address"), "card": acc.get("card"), "rows": rows_, "total": total, "venue": acc.get("venue")}


# --- the operations ---------------------------------------------------------------------------------------------

def check(s: Services, ops: list[dict], origin: str) -> None:
    """Before anything is asked of the phone (server.run)."""
    mine = [o for o in ops if o["op"] in OPS_HERE]
    if not mine:
        return
    if origin != "private":
        raise ToolError("the Wolt app on Ampi's phone is only for the owner's own chat")
    if len(ops) > 1:
        raise ToolError("one Wolt app action per request")
    dev.side(s)
    allowed(s)


async def app_checkout(s: Services, a: dict) -> Result:
    (venue,) = need(a, "venue")
    allowed(s)
    r = await to_checkout(s, venue)
    return (summary_text(r) + "\nThis is Wolt's checkout on Ampi's phone, read just now; nothing was ordered. To order it "
            "exactly like this: `wolt app-order " + slug(venue) + "` (asks the owner).")


async def resolve_order(s: Services, a: dict) -> dict:
    (venue,) = need(a, "venue")
    allowed(s)
    r = await to_checkout(s, venue)
    return {"resolved": {**r, "slug": slug(venue)}}


async def app_order(s: Services, a: dict) -> Result:
    want = a.get("resolved")
    if not isinstance(want, dict):
        raise ToolError("internal: the checkout wasn't read first")
    allowed(s)  # again: the owner may have made Wolt stricter since approving
    now = await to_checkout(s, want["slug"])
    if fingerprint(now) != fingerprint(want):
        raise ToolError("Wolt's checkout changed since the owner approved; nothing was ordered. It now shows:\n"
                        + summary_text(now))
    layout = await screen(s)
    if kind(layout) != "checkout" or PLACE not in {_label(n) for n in wolt_nodes(layout)}:
        raise ToolError("Place order isn't on Wolt's screen now; nothing was ordered (" + what_is_there(layout) + ")")
    await press(s, layout, PLACE)
    deadline = time.monotonic() + STEPS_WAIT
    while True:
        await asyncio.sleep(1.5)
        try:
            layout = await screen(s)
        except ToolError:
            layout = {}
        if layout and kind(layout) != "checkout":
            return (f"Pressed Place order for {money(want['total'])} at {want['venue']}. Wolt now shows "
                    + what_is_there(layout) + "\nIf that isn't the order's tracking screen, the owner checks Ampi's "
                    "phone: nothing more is pressed there.")
        if time.monotonic() >= deadline:
            return (f"Pressed Place order for {money(want['total'])} at {want['venue']}, but Wolt still shows checkout "
                    "after 25 s. The owner checks Ampi's phone (it isn't pressed again).")


async def describe_order(s: Services, a: dict) -> str:
    r = a.get("resolved") or {}
    return (summary_text(r) + "\nAmpi presses Place order in the Wolt app on her phone: the card is charged. Right "
            "before, checkout is read again; if anything differs, nothing is ordered.")


OPS.update({
    "wolt.app_checkout": Op("wolt.app_checkout", False, app_checkout),
    "wolt.app_order": Op("wolt.app_order", True, app_order, describe_order, "PLACE WOLT ORDER"),
})
PRE_RESOLVE["wolt.app_order"] = resolve_order
