"""RSS / Atom / JSON Feed operations (`feeds`; feeds.py; registered into ops.OPS when ops.py loads).

Nothing here asks the owner: reading a public feed changes nothing anywhere.
- Reading (`feeds.list`, `.new`, `.items`): the owner's chat and approved watchers. `feeds.new` is per reader: each
  watcher (and the owner's chat) gets what it wasn't shown before, so a daily digest doesn't repeat itself.
- The list of feeds (`feeds.add`, `feeds.remove`): the owner's chat only. Only feeds on it are ever fetched, so a
  watcher can't make the server fetch an address of its own choosing.
"""

from __future__ import annotations

import urllib.parse
from typing import Any

from .feeds import MAX_FEEDS, ago, name_of, slug, wrap
from .ops import FIELDS, OPS, Op, Result, Services, _bool, need
from .todoist import ToolError

READS = frozenset({"feeds.list", "feeds.new", "feeds.items"})
LIST_CHANGES = frozenset({"feeds.add", "feeds.remove"})
NEW_DEFAULT, NEW_MAX = 30, 200


def _names(v: Any) -> list[str]:
    if isinstance(v, str):
        v = [v]
    if not isinstance(v, list) or not 1 <= len(v) <= 50:
        raise ToolError("feeds is a list of 1-50 feed names")
    return list(dict.fromkeys(name_of(x) for x in v))


FIELDS.update({"feed": name_of, "feeds": _names, "peek": _bool})


def reader_of(origin: str) -> str:
    """Whose "new" it is: the owner's chat, or one watcher (whatever version of its spec)."""
    return origin.split("@", 1)[0]


def check(ops: list[dict], origin: str) -> None:
    """Before anything is fetched (server.run)."""
    for o in ops:
        if not o["op"].startswith("feeds."):
            continue
        if o["op"] in LIST_CHANGES and origin != "private":
            raise ToolError("the list of feeds is changed only from the owner's own chat")
        if origin != "private" and not origin.startswith("watcher:"):
            raise ToolError("feeds are read only in the owner's own chat and by their approved watchers")


def side(s: Services):
    if s.feeds_client is None:
        raise ToolError("feeds aren't set up on the server")
    return s.feeds_client


def _host(url: str) -> str:
    return (urllib.parse.urlsplit(url).hostname or "?").removeprefix("www.")


def _item_lines(items: list[dict], now: float) -> list[str]:
    out = []
    for i in items:
        head = f"- {i['title']} ({ago(i['date'], now)}" + (f", {i['author']}" if i.get("author") else "") + ")"
        out.append(head)
        if i["link"]:
            out.append(f"  {i['link']}")
        if i["summary"] and i["summary"] != i["title"]:
            out.append(f"  {i['summary']}")
    return out


async def feeds_list(s: Services, a: dict) -> Result:
    f = side(s)
    if not f.feeds:
        return "No feeds yet. The owner adds one with `feeds add URL` (a feed's address, or a site that has one)."
    now = f.clock()
    lines = []
    for name, sub in sorted(f.feeds.items()):
        c = f.cache.get(name) or {}
        state = (f"last read {ago(c['fetched'], now)}" if c.get("fetched") else "not read yet") + \
            (f"; failing: {c['error']}" if c.get("error") else "")
        lines.append(f"{name}: {sub.get('title') or '(no title)'} ({_host(sub['url'])}; {state})")
    return wrap("\n".join(lines)) + f"\n({len(f.feeds)} feed(s). `feeds new` shows what's new in them.)"


async def feeds_add(s: Services, a: dict) -> Result:
    (url,) = need(a, "url")
    f = side(s)
    if len(f.feeds) >= MAX_FEEDS:
        raise ToolError(f"there are {MAX_FEEDS} feeds already; remove some first")
    async with f.lock:
        final, parsed, entry = await f.find(url)
        same = next((n for n, sub in f.feeds.items() if sub["url"] == final), None)
        if same:
            return f"That feed is already on the list, as {same}."
        name = name_of(a["name"]) if a.get("name") else slug(parsed["title"], final)
        if a.get("name") and name in f.feeds:
            raise ToolError(f"there's a feed called {name} already; pick another name")
        base, k = name, 2
        while name in f.feeds:
            name = f"{base[:36]}-{k}"
            k += 1
        f.feeds[name] = {"url": final, "title": parsed["title"], "site": parsed["site"], "added": f.clock()}
        f.cache[name] = entry
        f.save()
    now = f.clock()
    latest = _item_lines(parsed["items"][:5], now) or ["(no items yet)"]
    return (f"Added the feed {name}: {parsed['title'] or '(no title)'} ({_host(final)}), {len(parsed['items'])} "
            "item(s) now. The latest:\n" + wrap("\n".join(latest)))


async def feeds_remove(s: Services, a: dict) -> Result:
    (name,) = need(a, "feed")
    f = side(s)
    async with f.lock:
        if name not in f.feeds:
            raise ToolError(f"no feed {name} (`feeds list` shows them)")
        title = f.feeds[name].get("title") or name
        f.forget(name)
        f.save()
    return f"Removed the feed {name} ({title})."


def _pick(f, a: dict) -> list[str]:
    names = a.get("feeds") or []
    unknown = [n for n in names if n not in f.feeds]
    if unknown:
        raise ToolError(f"no feed {', '.join(unknown)} (`feeds list` shows them)")
    return names or sorted(f.feeds)


async def feeds_new(s: Services, a: dict) -> Result:
    reader = a.get("reader")
    if not reader:
        raise ToolError("internal: who reads isn't known")
    f = side(s)
    if not f.feeds:
        return "No feeds yet. The owner adds one with `feeds add URL`."
    limit = min(a.get("limit") or NEW_DEFAULT, NEW_MAX)
    async with f.lock:
        names = _pick(f, a)
        got = await f.refresh_all(names)
        now = f.clock()
        fresh = [(n, i) for n in names for i in f.unread(reader, n, got[n].get("items") or [])]
        fresh.sort(key=lambda x: -(x[1]["date"] or now))
        shown, rest = fresh[:limit], fresh[limit:]
        if not a.get("peek"):
            for n in names:
                f.mark(reader, n, [i for m, i in shown if m == n])
        f.save()
    failing = [f"{n} ({got[n]['error']})" for n in names if got[n].get("error")]
    tail = (f"\n{len(rest)} more new item(s): run it again for them." if rest else "") + \
        (f"\nCouldn't read: {'; '.join(failing)}." if failing else "")
    if not shown:
        return f"Nothing new in {len(names)} feed(s)." + tail
    lines: list[str] = []
    for n in names:
        mine = [i for m, i in shown if m == n]
        if mine:
            lines.append(f"## {f.feeds[n].get('title') or n} ({n})")
            lines += _item_lines(mine, now)
    quiet = len(names) - len({m for m, _ in shown})
    note = (" (peeked: they'll show as new again)" if a.get("peek") else "")
    return (wrap("\n".join(lines)) + f"\n({len(shown)} new item(s){note}" + (f"; {quiet} feed(s) had nothing new" if quiet
                                                                                else "") + ")" + tail)


async def feeds_items(s: Services, a: dict) -> Result:
    (name,) = need(a, "feed")
    f = side(s)
    if name not in f.feeds:
        raise ToolError(f"no feed {name} (`feeds list` shows them)")
    async with f.lock:
        entry = await f.refresh(name)
        f.save()
    items = (entry.get("items") or [])[:min(a.get("limit") or 10, 60)]
    if entry.get("error") and not items:
        raise ToolError(f"couldn't read {name}: {entry['error']}")
    title = f.feeds[name].get("title") or name
    body = "\n".join([f"## {title} ({name})"] + (_item_lines(items, f.clock()) or ["(no items)"]))
    return wrap(body) + (f"\n(Reading it again failed: {entry['error']}; these are from before.)" if entry.get("error")
                         else "")


OPS.update({
    "feeds.list": Op("feeds.list", False, feeds_list),
    "feeds.add": Op("feeds.add", False, feeds_add),
    "feeds.remove": Op("feeds.remove", False, feeds_remove),
    "feeds.new": Op("feeds.new", False, feeds_new),
    "feeds.items": Op("feeds.items", False, feeds_items),
})
