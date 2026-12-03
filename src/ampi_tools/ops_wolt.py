"""Wolt operations, all through the official Wolt app on Ampi's phone (registered into ops.OPS when ops.py loads).

wolt.com's website refuses automated use, so nothing here talks to it: Ampi moves through the app the way a person
would, signed in to the owner's account, and reads what it shows (ops_wolt_app.py has the screens, checkout and
ordering).

- Reading (`wolt.venues`, `.venue`, `.menu`, `.item`, `.cart`, `.carts`, `.orders`): the owner's chat and their
  approved watchers. Searches are near the address the app has picked (shown at the top of its home).
- Filling the cart (`wolt.add`, `wolt.remove`): the owner's chat; it doesn't ask. A cart costs nothing until it's
  ordered, and the owner sees it in the app.
- Ordering (`wolt.order`, ops_wolt_app.py) is the one Wolt action that always asks the owner, with the order in full.
"""

from __future__ import annotations

import asyncio
import re
import time
from typing import Any

from . import ops_device as dev
from . import ops_wolt_app as app
from .ops import FIELDS, OPS, Op, Result, Services, need
from .todoist import ToolError
from .wolt import money, one_line, text, venue as venue_ref, wrap

ROW_RE = re.compile(r"^(?P<name>.+?), (?P<price>(?:€|\$|£)\s?\d[\d.,]*|\d[\d.,]*\s?(?:€|\$|£))(?:, (?P<rest>.+))?$")
MENU_SCROLLS = 30      # a venue's menu, read top to bottom (shops: search them)
MENU_MAX = 250
RESULT_SCROLLS = 6
SHEET_SCROLLS = 8
MAX_OPTIONS = 12
MAX_COUNT = 20
STOP_IN_SHEET = ("Often Bought Together", "You might also like")
ADD_BUTTONS = ("Add", "Add to order", "Update", "Add to cart")
OPTION_RE = re.compile(r"^(?:(?P<group>[^=]{1,100})=)?(?P<choice>.{1,100}?)(?:\s+[x×](?P<times>\d{1,2}))?$")


def _count(v: Any) -> int:
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise ToolError("count is a whole number") from None
    if not 1 <= n <= MAX_COUNT:
        raise ToolError(f"count is 1-{MAX_COUNT}")
    return n


def _options(v: Any) -> list[dict]:
    """["Choose cutlery=no cutlery", "Breaded Chicken x3", "Sauce=Sriracha Mayo Sauce"] → choices to make."""
    if not isinstance(v, list) or len(v) > MAX_OPTIONS:
        raise ToolError(f"options are a list of at most {MAX_OPTIONS} “GROUP=CHOICE” (or “CHOICE”, “CHOICE x3”)")
    out = []
    for o in v:
        m = OPTION_RE.match(text(o, 200)) if isinstance(o, str) else None
        if not m:
            raise ToolError(f"an option is “GROUP=CHOICE”, “CHOICE” or “CHOICE x3”, not {str(o)[:60]!r}")
        out.append({"group": (m.group("group") or "").strip(), "choice": m.group("choice").strip(),
                    "times": int(m.group("times") or 1)})
    return out


FIELDS.update({
    "venue": venue_ref, "item": lambda v: text(v, 120), "search": lambda v: text(v, 100), "count": _count,
    "options": _options,
})


# --- reading what the app shows ----------------------------------------------------------------------------------

def menu_row(n: dict) -> dict | None:
    """A menu's item, as Wolt names its row: "Bao Buns - 4pcs, €12.50, #1 Best seller"."""
    m = ROW_RE.match(app._label(n))
    if not m:
        return None
    return {"name": one_line(m.group("name"), 120), "price": app.cents(m.group("price")),
            "note": one_line(m.group("rest") or "", 80)}


def menu_rows(layout: dict) -> list[tuple[str, dict, dict]]:
    """The menu's sections and items in the order the screen shows them: ("section", {"name"}, node) and
    ("item", row, node). Carousels ("Picked for you") are left out: their items are in the menu too."""
    out = []
    for n in app.wolt_nodes(layout):
        if not app._visible(n):
            continue
        b = n["b"]
        if app._rid(n) in ("section-title", "store_search_section_title") and app._label(n):
            out.append(("section", {"name": one_line(app._label(n), 60)}, n))
        elif "c" in (n.get("f") or "") and b[0] <= 5 and b[2] >= 1000 and b[3] - b[1] >= 150:
            row = menu_row(n)
            if row:
                out.append(("item", row, n))
    return out


def _row_line(row: dict) -> str:
    return f"{row['name']} — {money(row['price'])}" + (f" · {row['note']}" if row["note"] else "")


def inside(n: dict, box: dict) -> bool:
    x, y = dev._center(n)
    b = box["b"]
    return b[0] <= x < b[2] and b[1] <= y < b[3]


def venue_rows(layout: dict) -> list[dict]:
    """Venues in Wolt's search results: each a full-width row with its name and details (delivery fee, distance,
    time, rating), and under it a few of its items that match."""
    nodes = [n for n in app.wolt_nodes(layout) if app._visible(n)]
    labelled = [n for n in nodes if app._label(n)]
    out: list[dict] = []
    for box in nodes:
        b = box["b"]
        if "c" not in (box.get("f") or "") or b[3] - b[1] < 90:
            continue
        inner = [n for n in labelled if n is not box and inside(n, box)]
        if b[0] <= 5 and b[2] >= 1000 and b[3] - b[1] <= 320 and len(inner) >= 3 and inner[0]["b"][0] > 120:
            details, rated = [], False
            for n in inner[1:]:
                t = app._label(n)
                if t in ("·", "•"):
                    continue
                if t == "rating smiley image":
                    rated = True
                    continue
                if app._rid(n) == "price_widget_primary_price":
                    t = f"delivery {t}"
                elif rated and re.fullmatch(r"\d+(?:[.,]\d)?", t):
                    t, rated = f"★{t}", False
                elif t == "Wolt Plus":
                    t = "Wolt+"
                details.append(one_line(t, 60))
            out.append({"name": one_line(app._label(inner[0]), 100), "details": details, "items": [], "y": b[1]})
        elif out and 20 <= b[0] <= 60 and inner and b[1] > out[-1]["y"]:
            texts = [app._label(n) for n in inner if app._label(n) not in ("·", "•")]
            if len(texts) >= 2 and app.cents(texts[-1]) is not None and app.cents(texts[0]) is None:
                out[-1]["items"].append(f"{one_line(texts[0], 80)} {texts[-1]}")
    return out


def venue_facts(layout: dict) -> list[str]:
    """The top of a venue's page: delivery fee, minimum order, distance, rating, delivery and pickup times, and
    whatever Wolt says about it being open."""
    nodes = [n for n in app.wolt_nodes(layout) if app._visible(n)]
    by = {app._rid(n): n for n in nodes if app._rid(n)}
    lines = []
    for rid, name in (("store-metadata-delivery-fee", "Delivery fee"), ("store-metadata-small-order-fee", ""),
                      ("store-metadata-distance", "Distance")):
        if rid in by and app._label(by[rid]):
            t = one_line(app._label(by[rid]).replace("\xa0", " "), 60)
            lines.append(f"{name}: {t}" if name else t)
    for n in nodes:
        if app._rid(n) == "chip" and "star" in app._label(n):
            lines.append("Rating: " + one_line(app._label(n), 60))
    for rid in ("delivery-section", "pickup-section"):
        n = by.get(rid)
        if n is not None and app._label(n):
            lines.append(one_line(app._label(n), 80) + (" (picked)" if "X" in (n.get("f") or "") else ""))
    status = by.get("status-overlay-container-mobile")
    if status is not None:
        said = [one_line(app._label(n), 80) for n in nodes if app._label(n) and n is not status and inside(n, status)]
        if said:
            lines.append("Now: " + " · ".join(said))
    return lines


def cart_bar(layout: dict) -> tuple[int, int | None]:
    """The cart button at the bottom of a venue's pages: how many items, for how much ((0, None) without a cart)."""
    nodes = app.wolt_nodes(layout)
    if "View order" not in {app._label(n) for n in nodes}:
        return 0, None
    q = next((n for n in nodes if app._rid(n) == "tvQuantity" and str(n.get("text") or "").strip().isdigit()), None)
    price = next((app.cents(app._label(n)) for n in nodes if app._rid(n) == "tvPrimary" and app.cents(app._label(n)) is not None), None)
    return (int(str(q["text"]).strip()) if q else 1), price


# --- an item's sheet ---------------------------------------------------------------------------------------------

def sheet_nodes(layout: dict) -> list[dict]:
    """The item sheet's own elements (Wolt lists them first; the venue's page under it follows its close button)."""
    nodes = app.wolt_nodes(layout)
    start = next((i for i, n in enumerate(nodes) if app._rid(n) == "unified-store-item-detail-root"), None)
    if start is None:
        return []
    end = next((i for i, n in enumerate(nodes) if i > start and app._rid(n) == "unified-store-item-detail-close"), len(nodes))
    return nodes[start:end + 1]


def bottom(layout: dict) -> dict:
    """The sheet's bottom bar: the quantity, the button's word (Next, Add, Add to order) and its price."""
    nodes = sheet_nodes(layout)
    btn = next((n for n in nodes if app._rid(n) == "add_to_cart_button"), None)
    out: dict[str, Any] = {"button": None, "word": "", "price": None, "count": None, "count_node": None, "top": 2150}
    if btn is None:
        return out
    out["button"], out["top"] = btn, btn["b"][1]
    for n in nodes:
        if not str(n.get("text") or "").strip() or not app._visible(n):  # its own texts (cards under it have only names)
            continue
        if inside(n, btn):
            if app.cents(app._label(n)) is not None:
                out["price"] = app.cents(app._label(n))
            elif not out["word"]:
                out["word"], out["word_node"] = app._label(n), n
        elif abs(dev._center(n)[1] - dev._center(btn)[1]) < 50 and n["b"][2] <= btn["b"][0] + 400 \
                and str(n.get("text") or "").strip().isdigit():
            out["count"], out["count_node"] = int(str(n["text"]).strip()), n
    return out


def groups(layout: dict) -> list[dict]:
    """The sheet's choice groups on screen: title, rule ("Required • 1/6 selected", "Optional • Select up to 10"),
    header node, and choices: name, price, kind (pick: a row that is checked or not; count: a stepper), picked or
    count, and the node to press."""
    bar_top = bottom(layout)["top"]
    every = [n for n in sheet_nodes(layout) if dev._center(n)[1] < bar_top]  # (not the bar's own)
    nodes = [n for n in every if app._visible(n)]
    heads = [n for n in every if app._rid(n) == "option_group_header"]  # (one scrolled half away is squeezed flat)
    stops = [n["b"][1] for n in nodes if app._label(n) in STOP_IN_SHEET]
    out = []
    for i, h in enumerate(heads):
        top = h["b"][3]
        nxt = heads[i + 1]["b"][1] if i + 1 < len(heads) else 10 ** 6
        end = min([nxt] + [y for y in stops if y > top])
        texts = [app._label(n) for n in every if app._label(n) and inside(n, h)]
        g = {"title": one_line(texts[0], 100) if texts else "", "rule": one_line(" ".join(texts[1:]), 80),
             "head": h, "choices": []}
        region = [n for n in nodes if top <= dev._center(n)[1] < end]
        for row in (n for n in region if app._rid(n) == "item_option_row"):
            labels = [n for n in region if n is not row and app._label(n) and inside(n, row)]
            words = [n for n in labels if str(n.get("text") or "").strip() and app.cents(app._label(n)) is None]
            name = app._label(words[0]) if words else (app._label(labels[0]) if labels else "")
            price = next((app.cents(app._label(n)) for n in labels if app.cents(app._label(n)) is not None), None)
            target = max(labels, key=lambda n: (n["b"][2] - n["b"][0]) * (n["b"][3] - n["b"][1])) if labels else None
            g["choices"].append({"name": one_line(name, 100), "price": price, "kind": "pick",
                                 "picked": "X" in (row.get("f") or ""), "node": target})
        steppers: dict[str, dict] = {}
        for btn in (n for n in region if app._label(n) in ("Add to quantity", "Remove from quantity")):
            cy = dev._center(btn)[1]
            band = [n for n in region if abs(dev._center(n)[1] - cy) < 45 and str(n.get("text") or "").strip()]
            names = [n for n in band if n["b"][2] < btn["b"][0] and not str(n["text"]).strip().isdigit()
                     and app.cents(app._label(n)) is None]
            if not names:
                continue
            nm = min(names, key=lambda n: n["b"][0])
            c = steppers.setdefault(app._label(nm), {"name": one_line(app._label(nm), 100), "price": None, "kind": "count",
                                                 "count": 0, "node": None})
            # Its count shows between − and + (− only once there is one; + is gone when the group is full).
            c["count"] = next((int(str(n["text"]).strip()) for n in band if str(n["text"]).strip().isdigit()
                               and n["b"][0] >= 600), c["count"])
            if app._label(btn) == "Add to quantity":
                c["node"] = btn
            below = [n for n in region if 0 < n["b"][1] - nm["b"][3] < 30 and app.cents(app._label(n)) is not None]
            if below:
                c["price"] = app.cents(app._label(below[0]))
        g["choices"] += list(steppers.values())
        out.append(g)
    return out


def sheet_head(layout: dict) -> dict:
    """The item's name, price and description at the top of its sheet."""
    nodes = [n for n in sheet_nodes(layout) if app._label(n) and app._visible(n)]
    after = next((i for i, n in enumerate(nodes) if app._label(n) == "Product information"), -1)
    rest = [n for n in nodes[after + 1:] if app._label(n) not in ("Read more",)]
    name = app._label(rest[0]) if rest else ""
    price = next((app.cents(app._label(n)) for n in rest[1:3] if app.cents(app._label(n)) is not None), None)
    desc = next((app._label(n) for n in rest[1:5] if app.cents(app._label(n)) is None and app._rid(n) != "option_group_header"
                 and len(app._label(n)) > 3 and n["b"][1] < (rest[0]["b"][3] + 300 if rest else 0)), "")
    return {"name": one_line(name, 120), "price": price, "description": one_line(desc, 300)}


def _choice_line(c: dict) -> str:
    state = (f" [×{c['count']}]" if c["kind"] == "count" and c.get("count") else
             " [picked]" if c["kind"] == "pick" and c.get("picked") else "")
    extra = f" +{money(c['price'])}" if c.get("price") else ""
    return f"    - {c['name']}{extra}{state}" + (" (several)" if c["kind"] == "count" else "")


async def sheet_scroll(s: Services, up: bool = False) -> None:
    """One swipe in the middle of an item's sheet."""
    await app.scroll(s, await app.screen(s), up=up)


async def sheet_top(s: Services) -> dict:
    for _ in range(SHEET_SCROLLS):
        layout = await app.screen(s)
        if app.kind(layout) != "item":
            raise ToolError("the item's sheet closed; " + app.what_is_there(layout))
        if "Product information" in {app._label(n) for n in sheet_nodes(layout) if app._visible(n)}:
            return layout
        await sheet_scroll(s, up=True)
    return await app.screen(s)


async def read_sheet(s: Services) -> dict:
    """The whole sheet, read top to bottom: head, groups with their choices, the bottom bar."""
    layout = await sheet_top(s)
    head = sheet_head(layout)
    seen: dict[str, dict] = {}
    for _ in range(SHEET_SCROLLS):
        for g in groups(layout):
            have = seen.setdefault(g["title"], {**g, "choices": []})
            have["rule"] = g["rule"] or have["rule"]
            names = {c["name"] for c in have["choices"]}
            have["choices"] += [c for c in g["choices"] if c["name"] not in names]
        if {app._label(n) for n in sheet_nodes(layout) if app._visible(n)} & set(STOP_IN_SHEET) or not groups(layout) and seen:
            break
        before = [(app._label(n), n["b"][1]) for n in sheet_nodes(layout) if app._label(n)][:6]
        await sheet_scroll(s)
        layout = await app.screen(s)
        if app.kind(layout) != "item":
            raise ToolError("the item's sheet closed; " + app.what_is_there(layout))
        if [(app._label(n), n["b"][1]) for n in sheet_nodes(layout) if app._label(n)][:6] == before:
            break  # it doesn't scroll any further
    return {**head, "groups": list(seen.values()), "bar": bottom(layout)}


def sheet_text(r: dict) -> str:
    out = [f"{r['name']} — {money(r['price'])}"] + ([f"  {r['description']}"] if r["description"] else [])
    for g in r["groups"]:
        out.append(f"  Choice “{g['title']}” ({g['rule'] or 'optional'}):")
        out += [_choice_line(c) for c in g["choices"]]
    if not r["groups"]:
        out.append("  (no choices to make)")
    return "\n".join(out)


async def close_sheet(s: Services) -> None:
    try:
        await app.tap(s, lambda l: next((n for n in sheet_nodes(l) if app._label(n) == "Back" and app._visible(n)), None)
                  if app.kind(l) == "item" else None, "The sheet's Back")
    except ToolError:
        return


async def store_search(s: Services, q: str) -> dict:
    """The venue's own search (its page must be open), with `q` typed in and its results showing."""
    await app.tap(s, app._labelled("Search in store"), "Search in store")
    await app.wait_for(s, ("storesearch",), "the venue's search")
    await app.type_into(s, app.field(app.STORE_SEARCH), q, "The venue's search field")
    deadline = time.monotonic() + app.STEPS_WAIT
    while True:
        await asyncio.sleep(1.2)
        layout = await app.screen(s)
        if app.kind(layout) == "storesearch" and (any(k == "item" for k, _, _ in menu_rows(layout)) or
                                              {"No results", "No results found"} & app._texts(layout)):
            return layout
        if time.monotonic() >= deadline:
            return layout


async def open_item(s: Services, venue: str, item: str) -> tuple[dict, str, str]:
    """An item's sheet in the app (found with the venue's own search). Returns it, the venue's name and the
    item's."""
    _, vname = await app.open_venue(s, venue)
    layout = await store_search(s, item)
    rows = [(row, n) for k, row, n in menu_rows(layout) if k == "item"]
    names = [row["name"] for row, _ in rows]
    i = app.pick_named(item, names, f"item at {vname}")
    row, n = rows[i]
    await app.tap(s, app._same(n), row["name"])
    layout = await app.wait_for(s, ("item",), f"{row['name']}'s sheet", dialog=False)
    return layout, vname, row["name"]


# --- the operations: reading ---------------------------------------------------------------------------------------

async def wolt_venues(s: Services, a: dict) -> Result:
    (query,) = need(a, "query")
    q = text(query, 100)
    limit = min(a.get("limit", 12), 40)
    app.allowed(s)
    layout = await app.search(s, q)
    rows = [n for n in app.wolt_nodes(layout) if app._rid(n) == "suggestion-row" and app._visible(n)]
    row = next((n for n in rows if app.norm(q) in app.norm(app._label(n))), rows[0] if rows else None)
    if row is None:
        raise ToolError("Wolt's search offered nothing for that")
    await app.tap(s, app._same(row), app._label(row))
    layout = await app.wait_for(s, ("results",), "search results")
    found: dict[str, dict] = {}
    still = 0
    for _ in range(RESULT_SCROLLS + 1):
        new = 0
        for v in venue_rows(layout):
            if v["name"] not in found:
                found[v["name"]] = v
                new += 1
            else:  # a row cut off at the bottom of the screen shows all of it after a scroll
                have = found[v["name"]]
                if len(v["details"]) > len(have["details"]):
                    have["details"] = v["details"]
                have["items"] += [i for i in v["items"] if i not in have["items"]]
        still = still + 1 if not new else 0
        if len(found) >= limit or still >= 2:
            break
        await app.scroll(s, layout)
        layout = await app.screen(s)
        if app.kind(layout) != "results":
            break
    if not found:
        return f"Wolt found no venues for “{q}” near the address picked in the app."
    lines = []
    for v in list(found.values())[:limit]:
        lines.append(f"{v['name']}: " + " · ".join(v["details"]))
        lines += [f"    {i}" for i in v["items"][:3]]
    return (wrap("\n".join(lines)) + f"\n(Wolt's search on Ampi's phone, near the address picked in the app; "
            "`wolt venue NAME` and `wolt menu NAME` take a name from here.)")


async def wolt_venue(s: Services, a: dict) -> Result:
    (venue,) = need(a, "venue")
    app.allowed(s)
    layout, name = await app.open_venue(s, venue)
    facts = venue_facts(layout)
    count, price = cart_bar(layout)
    cart = f"\nThe owner has a cart here: {count} item(s), {money(price)}." if count else ""
    return wrap(f"{name}\n" + "\n".join(f"  {f}" for f in facts)) + cart


async def wolt_menu(s: Services, a: dict) -> Result:
    (venue,) = need(a, "venue")
    app.allowed(s)
    layout, name = await app.open_venue(s, venue)
    if a.get("search"):
        layout = await store_search(s, a["search"])
        scrolls, what = 3, f"{name}'s menu, searching “{a['search']}”"
    else:
        scrolls, what = MENU_SCROLLS, f"{name}'s menu"
    out: list[str] = []
    seen: set[tuple] = set()
    section = ""
    still = 0
    for _ in range(scrolls + 1):
        new = 0
        for k, row, _n in menu_rows(layout):
            if k == "section":
                if row["name"] != section:
                    section = row["name"]
                    if f"## {section}" not in out:
                        out.append(f"## {section}")
                continue
            key = (row["name"], row["price"])
            if key not in seen:
                seen.add(key)
                out.append(_row_line(row))
                new += 1
        still = still + 1 if not new and seen else 0  # (the top of a venue's page is carousels: no rows yet)
        if still >= 2 or len(seen) >= MENU_MAX:
            break
        await app.scroll(s, layout)
        layout = await app.screen(s)
        if app.kind(layout) not in ("venue", "storesearch"):
            break
    if not seen:
        return f"Nothing found on {what}."
    more = "\n(More may follow: search the menu with --search.)" if len(seen) >= MENU_MAX else ""
    return (wrap("\n".join(out)) + more + "\n(Choices for an item: `wolt item VENUE ITEM`; add it: `wolt add VENUE ITEM`.)")


async def wolt_item(s: Services, a: dict) -> Result:
    venue, item = need(a, "venue", "item")
    app.allowed(s)
    await open_item(s, venue, item)
    try:
        r = await read_sheet(s)
    finally:
        await close_sheet(s)
    return wrap(sheet_text(r)) + ("\nRequired choices must be picked for `wolt add` "
                                  "(--option 'GROUP=CHOICE'; several of one: 'CHOICE x3').")


async def wolt_cart(s: Services, a: dict) -> Result:
    (venue,) = need(a, "venue")
    app.allowed(s)
    layout, name = await app.to_cart(s, venue)
    lines = await app.read_cart(s, layout)
    if not lines:
        return f"The owner's cart at {name} is empty."
    out = [f"The owner's cart at {name}:"] + [
        f"  {ln['count']}× {ln['name']}" + (f" ({ln['options']})" if ln["options"] else "")
        + (f": {money(ln['price'])}" if ln["price"] is not None else "") for ln in lines]
    layout = await app.screen(s)
    notes = [one_line(app._label(n), 100) for n in app.wolt_nodes(layout) if app._visible(n) and
             (re.search(r"min\. order|incl\. fees", app._label(n)))]
    out += [f"  {t}" for t in notes]
    return wrap("\n".join(out)) + "\n(Nothing is ordered. `wolt checkout VENUE` reads the checkout with fees and total.)"


def order_cards(layout: dict) -> list[dict]:
    """The cards of Wolt's "Your orders" screen: a venue, a line or two (delivery time, date, status), amounts."""
    nodes = sorted((n for n in app.wolt_nodes(layout) if app._visible(n) and str(n.get("text") or "").strip()
                    and n["b"][1] > 400), key=lambda n: (n["b"][1], n["b"][0]))
    cards: list[dict] = []
    label = ""
    for n in nodes:
        t, b = str(n["text"]).strip(), n["b"]
        if 230 <= b[0] <= 300 and b[3] - b[1] >= 45:
            cards.append({"name": one_line(t, 100), "lines": [], "amounts": []})
        elif not cards:
            continue
        elif 230 <= b[0] <= 360 and b[3] - b[1] < 45:
            cards[-1]["lines"].append(one_line(t, 80))
        elif t.endswith(":"):
            label = t[:-1]
        elif label and app.cents(t) is not None:
            cards[-1]["amounts"].append(f"{label}: {money(app.cents(t))}")
            label = ""
    return cards


async def your_orders(s: Services, tab: str, limit: int) -> list[dict]:
    await app.home(s)
    await app.tap(s, app._labelled("Orders and carts"), "Orders and carts")
    await app.wait_for(s, ("orders",), "the orders")
    await app.tap(s, app._labelled(tab), tab)
    await asyncio.sleep(1.5)
    layout = await app.screen(s)
    found: list[dict] = []
    for _ in range(4):
        for c in order_cards(layout):
            if c not in found:
                found.append(c)
        if len(found) >= limit:
            break
        before = [app._label(n) for n in app.wolt_nodes(layout)][-5:]
        await app.scroll(s, layout)
        layout = await app.screen(s)
        if app.kind(layout) != "orders" or [app._label(n) for n in app.wolt_nodes(layout)][-5:] == before:
            break
    return found[:limit]


def _card_line(c: dict) -> str:
    return " · ".join([c["name"]] + c["lines"] + c["amounts"])


async def wolt_carts(s: Services, a: dict) -> Result:
    app.allowed(s)
    cards = await your_orders(s, "Shopping carts", min(a.get("limit", 10), 20))
    if not cards:
        return "The owner has no carts in Wolt."
    return wrap("\n".join(_card_line(c) for c in cards)) + "\n(Nothing is ordered; `wolt cart VENUE` shows one's items.)"


async def wolt_orders(s: Services, a: dict) -> Result:
    app.allowed(s)
    cards = await your_orders(s, "Order again", min(a.get("limit", 8), 20))
    if not cards:
        return "Wolt shows no orders."
    return wrap("\n".join(_card_line(c) for c in cards))


# --- the operations: the cart ------------------------------------------------------------------------------------

def _find_choice(layout: dict, want: dict) -> tuple[dict | None, dict | None, list[dict]]:
    """The group and choice `want` names among the groups on screen (and those groups)."""
    gs = groups(layout)
    if want["group"]:
        titles = [g["title"] for g in gs]
        try:
            gs = [gs[app.pick_named(want["group"], titles, "choice group")]]
        except ToolError:
            return None, None, gs
    cands = [(g, c) for g in gs for c in g["choices"]]
    try:
        i = app.pick_named(want["choice"], [c["name"] for _, c in cands], "choice")
    except ToolError:
        return None, None, gs
    return cands[i][0], cands[i][1], gs


def _pressable_in_sheet(layout: dict, n: dict | None) -> bool:
    return bool(n) and app._visible(n) and n["b"][1] > 300 and n["b"][3] < bottom(layout)["top"] - 10


async def press_in_sheet(s: Services, layout: dict, n: dict) -> None:
    """Presses an element of the sheet (aimed among the sheet's own elements: the venue's page is still under it)."""
    await app.press_node(s, n, {"nodes": [x for x in sheet_nodes(layout)]})


async def make_choice(s: Services, want: dict) -> str:
    """Makes one choice in the open sheet and checks it on screen: a row is picked (never unpicked), a stepper is
    raised `times` times."""
    layout = await sheet_top(s)
    seen: dict[str, list[str]] = {}
    for _ in range(SHEET_SCROLLS + 1):
        g, c, gs = _find_choice(layout, want)
        for x in gs:
            seen.setdefault(x["title"], [])
            seen[x["title"]] += [ch["name"] for ch in x["choices"] if ch["name"] not in seen[x["title"]]]
        if c is not None and c["kind"] == "count" and c["node"] is None:
            raise ToolError(f"“{g['title']}” is full ({g['rule']}): no more “{c['name']}”; nothing was added")
        if c is not None and _pressable_in_sheet(layout, c["node"]):
            if c["kind"] == "pick":
                if not c["picked"]:
                    await press_in_sheet(s, layout, c["node"])
                    await asyncio.sleep(0.8)
                    layout = await app.screen(s)
                    _, c2, _ = _find_choice(layout, {**want, "group": want["group"] or g["title"]})
                    if c2 is None or not c2["picked"]:
                        raise ToolError(f"Wolt didn't pick “{c['name']}”; nothing was added")
                return f"{g['title']}: {c['name']}"
            start = c["count"]
            for i in range(want["times"]):
                _, now, _ = _find_choice(layout, {**want, "group": want["group"] or g["title"]})
                if now is None:
                    raise ToolError(f"“{c['name']}” moved on Wolt's screen; nothing was added")
                if now["node"] is None or not _pressable_in_sheet(layout, now["node"]):
                    raise ToolError(f"“{g['title']}” took only {now['count'] - start} more “{c['name']}” (it's full, "
                                    f"{g['rule']}); nothing was added")
                await press_in_sheet(s, layout, now["node"])
                await asyncio.sleep(0.7)
                layout = await app.screen(s)
            _, end, _ = _find_choice(layout, {**want, "group": want["group"] or g["title"]})
            if end is None or end["count"] != start + want["times"]:
                raise ToolError(f"Wolt shows {end['count'] if end else '?'} of “{c['name']}”, not "
                                f"{start + want['times']}: the group may be full; nothing was added")
            return f"{g['title']}: {c['name']} ×{end['count']}"
        await sheet_scroll(s)
        layout = await app.screen(s)
        if app.kind(layout) != "item":
            raise ToolError("the item's sheet closed; " + app.what_is_there(layout))
    there = "; ".join(f"{t}: {', '.join(ch)}" for t, ch in seen.items()) or "no choices"
    raise ToolError(f"no choice “{want['choice']}”" + (f" in “{want['group']}”" if want["group"] else "")
                    + f" on this item (it has: {there}); nothing was added")


async def set_quantity(s: Services, count: int) -> None:
    """The sheet's quantity: its number opens − and +; + until it shows `count` (they close again after a moment,
    so each round reads the screen first)."""
    for _ in range(2 * count + 6):
        layout = await app.screen(s)
        bar = bottom(layout)
        nodes = [n for n in sheet_nodes(layout) if app._visible(n)]
        plus = next((n for n in nodes if app._label(n) == "Increment"), None)
        shown = next((int(str(n["text"]).strip()) for n in nodes if str(n.get("text") or "").strip().isdigit()
                      and plus is not None and abs(dev._center(n)[1] - dev._center(plus)[1]) < 40
                      and n["b"][2] <= plus["b"][0]), bar["count"])
        if shown == count:
            return
        if shown is not None and shown > count:
            raise ToolError(f"the quantity shows {shown}, more than {count}; nothing was added")
        try:
            if plus is not None:
                await press_in_sheet(s, layout, plus)
            elif bar["count_node"] is not None:
                await press_in_sheet(s, layout, bar["count_node"])
            else:
                raise ToolError("the item's quantity isn't on Wolt's screen; nothing was added")
        except app.Moving:
            pass
        await asyncio.sleep(0.5)
    raise ToolError(f"couldn't set the quantity to {count}; nothing was added")


def _needed(r: dict) -> list[str]:
    out = []
    for g in r["groups"]:
        m = re.search(r"(\d+)/(\d+)", g["rule"])
        if "Required" in g["rule"] and (not m or int(m.group(1)) < int(m.group(2))):
            out.append(f"“{g['title']}” ({g['rule']}: " + ", ".join(c["name"] for c in g["choices"]) + ")")
    return out


async def wolt_add(s: Services, a: dict) -> Result:
    venue, item = need(a, "venue", "item")
    count, wants = a.get("count", 1), a.get("options") or []
    app.allowed(s)
    _, vname, iname = await open_item(s, venue, item)
    before, _ = cart_bar(await app.screen(s))
    made: list[str] = []
    added = False
    try:
        for w in wants:
            made.append(await make_choice(s, w))
        if count > 1:
            await set_quantity(s, count)
        for _ in range(6):
            layout = await app.screen(s)
            bar = bottom(layout)
            word = bar["word"]
            if word in ADD_BUTTONS or word.startswith("Add"):
                price = bar["price"]
                await press_in_sheet(s, layout, bar["word_node"])
                added = True
                break
            if word == "Next":  # a required choice below: Wolt scrolls to it
                await press_in_sheet(s, layout, bar["word_node"])
                await asyncio.sleep(1.0)
                continue
            raise ToolError(f"the item's button says “{word or '?'}”, not Add; nothing was added")
        if not added:
            r = await read_sheet(s)
            raise ToolError("choices still needed: " + ("; ".join(_needed(r)) or "(see `wolt item`)")
                            + ". Nothing was added")
    finally:
        if not added:
            await close_sheet(s)
    layout = await app.settle(s, lambda l: app.kind(l) in ("venue", "storesearch"), "the venue again")
    after, total = cart_bar(layout)
    for _ in range(4):
        if after >= before + count:
            break
        await asyncio.sleep(1.0)
        after, total = cart_bar(await app.screen(s))
    if after < before + count:
        raise ToolError(f"Wolt's cart at {vname} shows {after} item(s) after pressing Add (it had {before}); "
                        "check `wolt cart`")
    saved = await app.leave(s)
    chosen = f" ({'; '.join(made)})" if made else ""
    return (f"Added {count}× {iname}{chosen} for {money(price)} to the owner's cart at {vname}: it now has {after} "
            f"item(s), {money(total)}. Nothing is ordered."
            + ("" if saved else " (The app didn't get back to its home, where Wolt saves the cart: check `wolt carts`.)"))


async def wolt_remove(s: Services, a: dict) -> Result:
    venue, item = need(a, "venue", "item")
    count = a.get("count", 1)
    app.allowed(s)
    layout, vname = await app.to_cart(s, venue)

    def line(l: dict) -> tuple[dict | None, list[str]]:
        cut = next((x["b"][1] for x in app.wolt_nodes(l) if app._label(x) in ("Unlock savings", "Recommended for you")),
                   10 ** 6)  # Wolt's suggestions below the lines
        names = [n for n in app.wolt_nodes(l) if app._rid(n) == "tvName" and app._visible(n) and n["b"][1] < cut
                 and any(app._rid(x) == "tvCount" and abs(dev._center(x)[1] - dev._center(n)[1]) < 60
                         for x in app.wolt_nodes(l))]
        labels = [app._label(n) for n in names]
        try:
            return names[app.pick_named(item, labels, "item in the cart")], labels
        except ToolError:
            return None, labels

    n, labels = line(layout)
    if n is None:
        app.pick_named(item, labels, f"item in the cart at {vname}")  # says what is there
    name = app._label(n)
    removed = 0
    for _ in range(4 * count + 6):
        if removed >= count:
            break
        layout = await app.screen(s)
        n, _ = line(layout)
        if n is None:
            break  # the line is gone: its last one was removed
        cy = dev._center(n)[1]
        band = [x for x in app.wolt_nodes(layout) if app._visible(x) and abs(dev._center(x)[1] - cy) < 60]
        minus = next((x for x in band if app._label(x) == "Remove one"), None)
        cnt = next((x for x in band if app._rid(x) == "tvCount"), None)
        had = int(str(cnt["text"]).strip()) if cnt and str(cnt.get("text") or "").strip().isdigit() else None
        try:
            if minus is not None:
                await app.press_node(s, minus, layout)
                await asyncio.sleep(0.8)
                after = await app.screen(s)
                n2, _ = line(after)
                band2 = [x for x in app.wolt_nodes(after) if n2 is not None and abs(dev._center(x)[1] - dev._center(n2)[1]) < 60]
                c2 = next((x for x in band2 if app._rid(x) == "tvCount"), None)
                left = int(str(c2["text"]).strip()) if c2 and str(c2.get("text") or "").strip().isdigit() else 0
                if n2 is None or (had is not None and left < had):
                    removed += 1
            elif cnt is not None:
                await app.press_node(s, cnt, layout)
                await asyncio.sleep(0.5)
            else:
                raise ToolError(f"the count of “{name}” isn't on Wolt's screen; check `wolt cart`")
        except app.Moving:
            await asyncio.sleep(0.5)
    lines = app.cart_lines(app.wolt_nodes(await app.screen(s)))
    left = ("; ".join(f"{ln['count']}× {ln['name']}" for ln in lines) or "empty")
    saved = await app.leave(s)
    if not removed:
        raise ToolError(f"nothing was removed from the cart at {vname} (it has: {left})")
    return (f"Removed {removed}× {name} from the owner's cart at {vname}. The cart now: {left}. Nothing is ordered."
            + ("" if saved else " (The app didn't get back to its home, where Wolt saves the cart: check `wolt carts`.)"))


WOLT_OPS = [
    Op("wolt.venues", False, wolt_venues), Op("wolt.venue", False, wolt_venue), Op("wolt.menu", False, wolt_menu),
    Op("wolt.item", False, wolt_item), Op("wolt.cart", False, wolt_cart), Op("wolt.carts", False, wolt_carts),
    Op("wolt.orders", False, wolt_orders), Op("wolt.add", False, wolt_add), Op("wolt.remove", False, wolt_remove),
]
OPS.update({op.name: op for op in WOLT_OPS})
