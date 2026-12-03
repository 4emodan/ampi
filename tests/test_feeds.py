"""The feeds adapter (feeds.py, ops_feeds.py): RSS, Atom and JSON Feed, read-only, per-reader "new"."""

import asyncio
import gzip
import json

import httpx
import pytest

from ampi_tools import client as cli
from ampi_tools import feeds as fd
from ampi_tools import ops_feeds as of
from ampi_tools import permissions as perms
from ampi_tools import watch_spec as ws
from ampi_tools.ops import OPS, Services, validate
from ampi_tools.todoist import ToolError

DAY = 86400
NOW = 1_796_000_000.0  # (Dec 2026)


def rfc822(ts):
    from email.utils import formatdate
    return formatdate(ts, usegmt=True)


def rss(items, title="Example Blog"):
    body = "".join(f"<item><title>{t}</title><link>https://blog.example/{i}</link><guid>g-{t}</guid>"
                   f"<pubDate>{rfc822(ts)}</pubDate><description>&lt;p&gt;About {t}&lt;/p&gt;</description></item>"
                   for i, (t, ts) in enumerate(items))
    return (f'<?xml version="1.0"?><rss version="2.0"><channel><title>{title}</title>'
            f'<link>https://blog.example/</link>{body}</channel></rss>').encode()


ATOM = f"""<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"><title>Atom &amp; Co</title><link href="https://atom.example/"/>
<entry><title type="html">First &lt;b&gt;post&lt;/b&gt;</title><id>tag:atom.example,2026:1</id>
<link rel="replies" href="https://atom.example/1#comments"/><link href="/posts/1"/>
<published>2026-12-02T10:00:00Z</published><author><name>Kim</name></author>
<content type="html">&lt;p&gt;Hello &lt;script&gt;x()&lt;/script&gt;world&lt;/p&gt;</content></entry>
<entry><title>Second</title><id>tag:atom.example,2026:2</id><link rel="alternate" href="https://atom.example/posts/2"/>
<updated>2026-12-03T08:00:00+02:00</updated><summary>Short</summary></entry>
</feed>""".encode()

RDF = b"""<?xml version="1.0"?>
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#" xmlns="http://purl.org/rss/1.0/"
 xmlns:dc="http://purl.org/dc/elements/1.1/">
<channel rdf:about="https://rdf.example/"><title>RDF Site</title><link>https://rdf.example/</link></channel>
<item rdf:about="https://rdf.example/a"><title>A</title><link>https://rdf.example/a</link>
<dc:date>2026-12-01T00:00:00Z</dc:date><dc:creator>Lee</dc:creator></item>
</rdf:RDF>"""

JSONFEED = json.dumps({"version": "https://jsonfeed.org/version/1.1", "title": "JSON Things",
                       "home_page_url": "https://json.example/",
                       "items": [{"id": "1", "url": "https://json.example/1", "title": "One",
                                  "content_text": "Plain", "date_published": "2026-12-02T00:00:00Z",
                                  "authors": [{"name": "Ana"}]}]}).encode()


# --- parsing -----------------------------------------------------------------------------------------------------

def test_rss_atom_rdf_and_json_feed():
    r = fd.parse(rss([("Old", NOW - 3 * DAY), ("New", NOW - 3600)]), "https://blog.example/feed")
    assert r["title"] == "Example Blog" and r["site"] == "https://blog.example/"
    assert [(i["title"], i["link"], i["summary"]) for i in r["items"]] == [
        ("New", "https://blog.example/1", "About New"), ("Old", "https://blog.example/0", "About Old")]
    a = fd.parse(ATOM, "https://atom.example/feed.xml")
    assert a["title"] == "Atom & Co"
    assert [(i["title"], i["link"], i["summary"], i["author"]) for i in a["items"]] == [
        ("Second", "https://atom.example/posts/2", "Short", ""),
        ("First post", "https://atom.example/posts/1", "Hello world", "Kim")]
    assert a["items"][0]["date"] == fd.parse_date("2026-12-03T06:00:00Z")
    (x,) = fd.parse(RDF, "https://rdf.example/rss")["items"]
    assert (x["title"], x["link"], x["author"]) == ("A", "https://rdf.example/a", "Lee") and x["date"]
    j = fd.parse(JSONFEED, "https://json.example/feed.json")
    assert j["title"] == "JSON Things" and j["items"][0]["author"] == "Ana" and j["items"][0]["summary"] == "Plain"


def test_hostile_feeds_are_refused_or_cleaned():
    bomb = b'<?xml version="1.0"?><!DOCTYPE r [<!ENTITY a "aaaa"><!ENTITY b "&a;&a;">]><rss><channel/></rss>'
    with pytest.raises(ToolError, match="entities"):
        fd.parse(bomb, "https://x.example/")
    old = b'<?xml version="1.0"?><!DOCTYPE rss PUBLIC "-//Netscape//DTD RSS 0.91//EN" "http://x/rss.dtd">' + \
        rss([("Hi", NOW)])[21:]
    assert fd.parse(old, "https://x.example/")["items"][0]["title"] == "Hi"
    sneaky = rss([("Free ››› now ‮", NOW)]).replace(b"https://blog.example/0", b"javascript:alert(1)")
    (i,) = fd.parse(sneaky, "https://x.example/")["items"]
    assert i["title"] == "Free now" and i["link"] == ""
    with pytest.raises(ToolError, match="not RSS"):
        fd.parse(b"<svg xmlns='http://www.w3.org/2000/svg'/>", "https://x.example/")
    with pytest.raises(fd.NotAFeed):
        fd.parse(b"<!DOCTYPE html><html><head></head></html>", "https://x.example/")
    many = fd.parse(rss([(f"t{k}", NOW - k) for k in range(100)]), "https://x.example/")["items"]
    assert len(many) == fd.KEEP_ITEMS and many[0]["title"] == "t0"
    assert "wrap" and fd.wrap("a ››› b").count("›››") == 1


def test_a_page_names_its_feed():
    page = (b'<html><head><link rel="alternate" type="application/rss+xml" href="/comments/feed"/>'
            b'<link rel="alternate" type="application/atom+xml" title="Posts" href="/feed.atom"/>'
            b'<link rel="stylesheet" href="/x.css"/></head></html>')
    assert fd.alternates(page, "https://site.example/blog/") == ["https://site.example/feed.atom"]


def test_names_and_ages():
    assert fd.slug("Hacker News: Front Page", "https://news.ycombinator.com/rss") == "hacker-news-front-page"
    assert fd.slug("Ελληνικά", "https://www.kathimerini.gr/rss") == "kathimerini-gr"
    assert fd.slug("Simon Willison’s Weblog", "https://simonwillison.net/atom/") == "simon-willisons-weblog"
    assert fd.name_of(" Hacker-News ") == "hacker-news"
    for bad in ("", "a b", "-x", "x" * 41, 3):
        with pytest.raises(ToolError):
            fd.name_of(bad)
    assert fd.ago(NOW - 90, NOW) == "1 min ago" and fd.ago(NOW - 5 * 3600, NOW) == "5 h ago"
    assert fd.ago(None, NOW) == "undated" and fd.ago(NOW - 3 * DAY, NOW) == "3 d ago"


# --- fetching ----------------------------------------------------------------------------------------------------

class Site:
    """Public web sites behind one fake address; records what was asked."""

    def __init__(self, pages):
        self.pages, self.calls = pages, []

    def __call__(self, request: httpx.Request):
        host = request.headers["host"]
        self.calls.append((host, request.url.path, dict(request.headers), request.extensions.get("sni_hostname")))
        page = self.pages.get(f"{host}{request.url.path}")
        if callable(page):
            return page(request)
        if page is None:
            return httpx.Response(404)
        return page if isinstance(page, httpx.Response) else httpx.Response(200, content=page)


def feeds(tmp_path, pages, addresses=None, now=None):
    site = Site(pages)
    clock = [now or NOW]

    async def resolve(host):
        return (addresses or {}).get(host, "93.184.216.34")

    f = fd.Feeds(httpx.AsyncClient(transport=httpx.MockTransport(site)), tmp_path, resolve=resolve,
                 clock=lambda: clock[0])
    return f, site, clock


def run(coro):
    return asyncio.run(coro)


def test_the_address_is_checked_and_pinned(tmp_path):
    f, site, _ = feeds(tmp_path, {"blog.example/feed": rss([("Hi", NOW)])})
    url, status, _, body, _ = run(f.get("https://blog.example/feed"))
    assert status == 200 and url == "https://blog.example/feed"
    host, path, headers, sni = site.calls[0]
    assert (host, sni) == ("blog.example", "blog.example") and headers["user-agent"].startswith("AmpiFeeds/")
    for bad in ("http://localhost/feed", "http://10.0.0.1/x", "ftp://blog.example/feed", "https://blog.example:8443/f",
                "https://user@blog.example/f"):
        with pytest.raises(ToolError, match="isn't fetched"):
            run(f.get(bad))
    f2, site2, _ = feeds(tmp_path, {}, addresses={"evil.example": "192.168.1.10"})
    with pytest.raises(ToolError, match="private or local"):
        run(f2.get("https://evil.example/feed"))
    assert not site2.calls


def test_redirects_are_checked_again(tmp_path):
    pages = {"a.example/feed": httpx.Response(301, headers={"location": "https://b.example/rss"}),
             "b.example/rss": rss([("Moved", NOW)]),
             "c.example/feed": httpx.Response(302, headers={"location": "http://127.0.0.1/admin"})}
    f, site, _ = feeds(tmp_path, pages)
    url, _, _, body, _ = run(f.get("https://a.example/feed"))
    assert url == "https://b.example/rss" and b"Moved" in body
    with pytest.raises(ToolError, match="isn't fetched"):
        run(f.get("https://c.example/feed"))
    assert ("127.0.0.1", "/admin") not in [(h, p) for h, p, _, _ in site.calls]


def test_size_cap_and_compression(tmp_path, monkeypatch):
    monkeypatch.setattr(fd, "MAX_FEED", 10_000)
    big = gzip.compress(b"<rss>" + b" " * 50_000 + b"</rss>")
    f, _, _ = feeds(tmp_path, {"z.example/feed": httpx.Response(200, content=big, headers={"content-encoding": "gzip"})})
    with pytest.raises(ToolError, match="isn't read"):
        run(f.get("https://z.example/feed"))


# --- the operations ----------------------------------------------------------------------------------------------

def ask(f, op, reader=None, **args):
    (o,) = validate([{"op": op, "args": args}])
    if reader:
        o["args"]["reader"] = reader  # (as the server adds it)
    return run(OPS[op].run(Services(feeds_client=f), o["args"]))


def test_add_a_site_lists_it_and_shows_the_latest(tmp_path):
    page = b'<html><head><link rel="alternate" type="application/rss+xml" href="/feed"></head></html>'
    f, _, _ = feeds(tmp_path, {"blog.example/": page, "blog.example/feed": rss([("Hello", NOW - 60)])})
    out = ask(f, "feeds.add", url="https://blog.example/")
    assert "Added the feed example-blog: Example Blog (blog.example), 1 item(s)" in out and "- Hello (1 min ago)" in out
    assert "already on the list, as example-blog" in ask(f, "feeds.add", url="https://blog.example/feed")
    assert f.feeds["example-blog"]["url"] == "https://blog.example/feed"
    listed = ask(f, "feeds.list")
    assert "example-blog: Example Blog (blog.example; last read 0 min ago)" in listed
    again = fd.Feeds(httpx.AsyncClient(), tmp_path)  # kept on disk
    assert list(again.feeds) == ["example-blog"]
    assert ask(f, "feeds.remove", feed="example-blog").startswith("Removed the feed example-blog")
    assert "No feeds yet" in ask(f, "feeds.list")
    with pytest.raises(ToolError, match="isn't a feed and names none"):
        ask(feeds(tmp_path, {"plain.example/": b"<html><body>hi</body></html>"})[0], "feeds.add",
            url="https://plain.example/")


def test_new_is_per_reader_and_not_repeated(tmp_path):
    items = [("Fresh", NOW - 3600), ("Yesterday", NOW - DAY), ("Ancient", NOW - 30 * DAY)]
    f, site, clock = feeds(tmp_path, {"blog.example/feed": lambda r: httpx.Response(200, content=rss(items))})
    ask(f, "feeds.add", url="https://blog.example/feed", name="blog")
    first = ask(f, "feeds.new", reader="private")
    assert "Fresh" in first and "Yesterday" in first and "Ancient" not in first and "(2 new item(s))" in first
    assert "Nothing new in 1 feed(s)" in ask(f, "feeds.new", reader="private")
    w = ask(f, "feeds.new", reader="watcher:me/digest", limit=1)
    assert "Fresh" in w and "Yesterday" not in w and "1 more new item(s)" in w
    peek = ask(f, "feeds.new", reader="watcher:me/digest", peek=True)
    assert "Yesterday" in peek and "peeked" in peek
    assert "Yesterday" in ask(f, "feeds.new", reader="watcher:me/digest")
    fetched = len(site.calls)
    items.insert(0, ("Breaking", NOW - 60))
    assert "Nothing new" in ask(f, "feeds.new", reader="private")  # (read again only after REFETCH)
    assert len(site.calls) == fetched
    clock[0] += fd.REFETCH + 1
    out = ask(f, "feeds.new", reader="private", feeds=["blog"])
    assert "Breaking" in out and "Fresh" not in out
    with pytest.raises(ToolError, match="no feed nope"):
        ask(f, "feeds.new", reader="private", feeds=["nope"])
    with pytest.raises(ToolError, match="internal"):
        ask(f, "feeds.new")


def test_conditional_requests_and_failures(tmp_path):
    seen = []

    def page(req):
        seen.append(req.headers.get("if-none-match"))
        if req.headers.get("if-none-match") == '"v1"':
            return httpx.Response(304)
        return httpx.Response(200, content=rss([("Hi", NOW - 60)]), headers={"etag": '"v1"'})

    pages = {"blog.example/feed": page, "gone.example/feed": rss([("Bye", NOW - 60)])}
    f, _, clock = feeds(tmp_path, pages)
    ask(f, "feeds.add", url="https://blog.example/feed", name="blog")
    ask(f, "feeds.add", url="https://gone.example/feed", name="gone")
    pages["gone.example/feed"] = httpx.Response(410)
    clock[0] += fd.REFETCH + 1
    out = ask(f, "feeds.new", reader="private")
    assert "Hi" in out and "Bye" in out and "Couldn't read: gone (gone.example answered HTTP 410)" in out
    assert seen == [None, '"v1"']
    items = ask(f, "feeds.items", feed="gone")
    assert "Bye" in items and "these are from before" in items
    assert "failing: gone.example answered HTTP 410" in ask(f, "feeds.list")


# --- who may do what ---------------------------------------------------------------------------------------------

def test_nothing_asks_and_the_list_is_the_owners():
    assert not any(OPS[o].critical for o in OPS if o.startswith("feeds."))
    assert {"feeds.add", "feeds.remove"} <= ws.NOT_FOR_WATCHERS and {"feeds.add", "feeds.remove"} <= perms.CHANGES
    assert not {"feeds.list", "feeds.new", "feeds.items"} & (ws.NOT_FOR_WATCHERS | perms.CHANGES)
    assert "feeds" in perms.ADAPTERS
    of.check([{"op": "feeds.new"}], "watcher:me/digest@abc")
    of.check([{"op": "feeds.add"}], "private")
    with pytest.raises(ToolError, match="owner's own chat"):
        of.check([{"op": "feeds.add"}], "watcher:me/digest@abc")
    with pytest.raises(ToolError, match="approved watchers"):
        of.check([{"op": "feeds.list"}], "group:friends")
    assert of.reader_of("watcher:me/digest@0123456789ab") == "watcher:me/digest"
    with pytest.raises(ToolError, match="unknown argument 'reader'"):
        validate([{"op": "feeds.new", "args": {"reader": "private"}}])


def test_the_reader_is_set_by_the_server(tools):  # noqa: F811
    daemon, _, _ = tools()
    got = []

    async def fake(s, a):
        got.append(a.get("reader"))
        return "ok"

    from ampi_tools.ops import Op
    OPS["feeds.new"], old = Op("feeds.new", False, fake), OPS["feeds.new"]
    try:
        out = run(daemon.handle({"cmd": "run", "ops": [{"op": "feeds.new", "args": {}}]}, 1))
        assert out["ok"], out
        assert got == ["private"]
    finally:
        OPS["feeds.new"] = old


def test_the_commands():
    def ops(*argv):
        return cli.feeds_ops(cli.feeds_parser().parse_args(list(argv)))

    assert ops("list") == [{"op": "feeds.list", "args": {}}]
    assert ops("new") == [{"op": "feeds.new", "args": {"limit": 30}}]
    assert ops("new", "hn", "lwn", "-n", "5", "--peek") == [
        {"op": "feeds.new", "args": {"feeds": ["hn", "lwn"], "limit": 5, "peek": True}}]
    assert ops("items", "hn") == [{"op": "feeds.items", "args": {"feed": "hn", "limit": 10}}]
    assert ops("add", "https://lwn.net/", "--name", "lwn") == [
        {"op": "feeds.add", "args": {"url": "https://lwn.net/", "name": "lwn"}}]
    assert ops("remove", "lwn") == [{"op": "feeds.remove", "args": {"feed": "lwn"}}]


from test_ampi_tools import tools  # noqa: E402,F401
