"""The owner's personal info in the dashboard (docs/adr/0002): every entry in full, and changing it. A card's number and CVC
go in but never come out: the page gets the last four digits. What is stored and how it is checked: vault.py."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from .todoist import ToolError
from .vault import TYPES, Conflict, Vault, _address_full, check_entry, check_name, entry_rev

log = logging.getLogger("ampi-tools")

ADDRESS = ("line1", "line2", "postal", "city", "region", "country")
# The page's fields, per type. A card's `holder` is the name on it, `exp` is MM/YY.
FORM = {"person": ("name", "email", "phone", "birthday"), "place": ("company", *ADDRESS, "location", "timezone"),
        "card": ("label", "number", "exp", "cvc", "holder"), "note": ("text",)}
LOOKUP_SECONDS = 8  # (the dashboard waits 20)


def vault_of(d: Any) -> Vault:
    side = d.services.checkout_side
    if side is None:
        raise ToolError("personal info isn't set up")
    if d.owner_edits_ask():  # Ampi might be the one who opened the dashboard (docs/adr/0001)
        raise ToolError("while approvals need your fingerprint (confirm_on_phone), personal info is only on the server: "
                        "ampi-tools info-show, info-set")
    return side.vault


def _rev(e: dict) -> str:
    return entry_rev({k: v for k, v in e.items() if k != "id"})


def view(vault: Vault, e: dict) -> dict:
    f = e["fields"]
    if e["type"] == "card":
        fields = {"label": f.get("label", ""), "number": vault.card_mask(e["name"]), "holder": f.get("name", ""),
                  "exp": f"{int(f['exp_month']):02d}/{int(f['exp_year']) % 100:02d}"}
    elif e["type"] == "place":
        fields = {**{k: f.get(k, "") for k in ("company", "location", "timezone")},
                  **{k: (f.get("address") or {}).get(k, "") for k in ADDRESS}}
    else:
        fields = {k: f.get(k, "") for k in FORM[e["type"]]}
    return {"name": e["name"], "type": e["type"], "rev": _rev(e), "default": e["name"] == vault.default_card_name(),
            "search": bool(e.get("search")), "revealable": bool(e.get("revealable")), "fields": fields}


def show(d: Any) -> dict:
    vault = vault_of(d)
    rows = sorted(vault.entries(), key=lambda e: (TYPES.index(e["type"]), e["name"] not in ("me", "home"), e["name"]))
    return {"ok": True, "entries": [view(vault, e) for e in rows]}


def _entry(vault: Vault, name: Any, rev: Any) -> dict:
    """The entry the page is about, unless it changed since."""
    e = vault.entry(name) if isinstance(name, str) else None
    if e is None:
        raise ToolError("there is no such entry any more; reload the page")
    if rev != _rev(e):
        raise Conflict(f"{e['name']} was changed meanwhile; reload the page")
    return e


def _card(f: dict[str, str], old: dict) -> dict:
    """An empty number or CVC keeps the stored one; a new number needs its own CVC."""
    month, _, year = f["exp"].partition("/")
    if f["number"] and not f["cvc"]:
        raise ToolError("a new card number needs its CVC too")
    if not old and not f["number"]:
        raise ToolError("the card number is required")
    return {"number": f["number"] or old["number"], "cvc": f["cvc"] or old["cvc"], "exp_month": month.strip(),
            "exp_year": year.strip(), "name": f["holder"], "label": f["label"]}


async def _locate(d: Any, address: dict) -> str:
    """"lat,lng" of an address from Google Maps (one lookup), or "" if it isn't found."""
    maps = getattr(d.services, "maps_client", None)
    if maps is None or not getattr(maps, "api_key", None):
        return ""
    try:
        data = await asyncio.wait_for(maps.search(_address_full(address), limit=1), LOOKUP_SECONDS)
    except (ToolError, TimeoutError):
        return ""
    for p in data.get("places") or []:
        loc = (p.get("location") or {}) if isinstance(p, dict) else {}
        if loc.get("latitude") is not None and loc.get("longitude") is not None:
            return f"{float(loc['latitude']):.5f},{float(loc['longitude']):.5f}"
    return ""


async def _place(d: Any, f: dict[str, str], old: dict) -> tuple[dict, bool]:
    """(fields, whether an address was looked up in vain). A new or changed address gets its location from Google Maps,
    unless the owner typed one: the old location would make searches start at the old place."""
    address = {k: f[k] for k in ADDRESS if f[k]}
    if address:
        address["country"] = address.get("country", "").upper()
        address = check_entry("place", {"address": address})["address"]
    location, lost = f["location"], False
    if address and address != (old.get("address") or {}) and location == old.get("location", ""):
        location = await _locate(d, address)
        lost = not location
    return {"address": address, "company": f["company"], "location": location, "timezone": f["timezone"]}, lost


async def save(d: Any, req: dict) -> dict:
    """Adds an entry (no `entry`) or replaces one as a whole."""
    vault = vault_of(d)
    kind, raw = req.get("kind"), req.get("fields")
    if kind not in FORM or not isinstance(raw, dict) or set(raw) - set(FORM[kind]) \
            or not all(isinstance(v, str) and len(v) <= 600 for v in raw.values()):
        raise ToolError("that form could not be read; reload the page")
    f = {k: raw.get(k, "").strip() for k in FORM[kind]}
    target = check_name(req.get("name"))
    old = _entry(vault, req["entry"], req.get("rev")) if req.get("entry") else None
    if old and old["type"] != kind:
        raise ToolError("an entry can't change its type; add a new one")
    was = old["fields"] if old else {}
    lost = False
    if kind == "place":
        fields, lost = await _place(d, f, was)
    elif kind == "card":
        fields = _card(f, was)
    else:
        fields = f
    flags = {k: req.get(k) is True for k in ("search", "revealable")}
    default = vault.default_card_name()
    vault.replace_entry(old["name"] if old else target, kind, fields, new_name=target, flags=flags,
                        rev=req.get("rev") if old else None, create=not old)
    if kind == "card" and req.get("default") is True:
        vault.set_default_card(target)
    new = vault.entry(target) or {}
    now = new.get("fields") or {}
    # Names of fields only: the notice stays in the Telegram chat.
    what = [k for k in dict.fromkeys([*was, *now]) if was.get(k) != now.get(k)]
    if old:
        what += [k for k in ("search", "revealable") if bool(old.get(k)) != bool(new.get(k))]
    if kind == "card" and old and (default == old["name"]) != (vault.default_card_name() == target):
        what.append("default card")
    renamed = bool(old) and old["name"] != target
    if old and not what and not renamed:
        return {"ok": True, "changed": 0, "entry": target}
    log.info("dashboard: %s personal info entry %s", "changed" if old else "added", target)
    text = f"personal info: {'changed' if old else 'added'} {target}" + (f" (it was {old['name']})" if renamed else "")
    return {"ok": True, "changed": 1, "entry": target, "lost": lost, "what": f"{text}: {', '.join(what)}" if what else text}


def delete(d: Any, req: dict) -> dict:
    vault = vault_of(d)
    e = _entry(vault, req.get("entry"), req.get("rev"))
    vault.delete(e["name"], rev=req["rev"])
    log.info("dashboard: deleted personal info entry %s", e["name"])
    return {"ok": True, "changed": 1, "what": f"personal info: deleted {e['name']} and its site permissions"}
