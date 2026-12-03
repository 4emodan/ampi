"""Firefox on Ampi's phone (ops_firefox): reading pages from the screen's elements over several screens, following
links by pressing them, Back, and a cookie box's free choice. The screens are modelled on Firefox 160 as read on a
Pixel 6: a WebView under the address bar, the page's elements at screen positions, near the screen only."""

from __future__ import annotations

import pytest
from test_device import BRIDGE, FakePhone, ask, phone, run  # noqa: F401 (fixture)

from ampi_tools import browser
from ampi_tools import client as cli
from ampi_tools import ops_firefox as ff
from ampi_tools import watch_spec as ws
from ampi_tools.browser import Refused

FF = ff.FF
TOP, BOTTOM = 296, 2337  # the page's part of the screen
RULES = {"apps": {FF: "full"}}


def para(y, runs, x=42, h=50):
    """A line of a page: runs of text, a run with a link is (text, href)."""
    out = []
    for r in runs:
        text, href = (r, None) if isinstance(r, str) else r
        w = 20 * len(text)
        out.append({"text": text, "href": href, "b": [x, y, x + w, y + h]})
        x += w
    return {"kind": "p", "runs": out, "b": [42, y, 1038, y + h]}


def article(n=60, links=None):
    """A long page: n paragraphs 100 px apart; `links`: {paragraph: (text, href)} put after its text."""
    blocks = []
    for k in range(n):
        runs = [f"Paragraph {k} says something. "]
        if links and k in links:
            runs.append(links[k])
        blocks.append(para(100 + 100 * k, runs))
    return blocks


SITES = {
    "https://example.org/long": ("Long page", "example.org/long", article(60, {
        2: ("Near link", "https://example.org/near"), 45: ("Far link", "https://example.org/far"),
        3: ("Log in", "https://example.org/login"), 4: ("Router", "http://192.168.10.1/")}), 100 + 100 * 60),
    "https://example.org/near": ("Near page", "example.org/near", [para(100, ["You are near."])], 400),
    "https://example.org/far": ("Far page", "example.org/far", [para(100, ["You are far."])], 400),
    "http://192.168.10.1/": ("Router admin", "192.168.10.1", [para(100, ["Router password:"])], 400),
    "https://cookies.example/": ("Cookies", "cookies.example", [para(100, ["Some news."])], 400),
    "https://paywall.example/": ("Paywall", "paywall.example", [para(100, ["Some news."])], 400),
    "https://www.youtube.com/watch?v=abc": ("A video - YouTube", "youtube.com/watch?v=abc",
                                            [para(100, ["A video"])], 400),
}
BOXES = {"https://cookies.example/": ["Accept all", "Reject all"],
         "https://paywall.example/": ["Accept all", "Reject all and subscribe"]}


class FirefoxPhone(FakePhone):
    """Firefox: each opened link is a new tab (Back on its first page closes it); swipes scroll the page (a little
    more than the finger moves); a tap on a link opens its page; a cookie box goes once a button in it is pressed."""

    def __init__(self):
        self.tabs: list[list[str]] = []
        self.scroll = 0
        self.boxes_done: set = set()
        self.tip = False
        self.opened: list[str] = []
        super().__init__(self.render())

    @property
    def url(self):
        return self.tabs[-1][-1] if self.tabs and self.tabs[-1] else None

    def render(self):
        wins = [{"i": 0, "type": "system", "app": "com.android.systemui", "title": "", "active": False,
                 "b": [0, 0, 1080, 128]}]
        if self.url is None:
            return {"app": "com.google.android.apps.nexuslauncher", "cut": False,
                    "windows": wins + [{"i": 1, "type": "app", "app": "com.google.android.apps.nexuslauncher",
                                        "title": "Home", "active": True, "b": [0, 0, 1080, 2400]}],
                    "nodes": [{"i": 0, "w": 1, "p": -1, "d": 1, "cls": "TextView", "text": "Firefox", "desc": "",
                               "rid": "", "b": [100, 1800, 300, 1900], "f": "c"}]}
        title, addr, blocks, height = SITES[self.url]
        wins.append({"i": 1, "type": "app", "app": FF, "title": "Firefox", "active": True, "b": [0, 0, 1080, 2400]})
        nodes = []

        def add(cls, b, p, text="", desc="", rid="", f="c", w=1):
            nodes.append({"i": len(nodes), "w": w, "p": p, "d": 1, "cls": cls, "text": text, "desc": desc, "rid": rid,
                          "b": b, "f": f})
            return len(nodes) - 1

        add("FrameLayout", [0, TOP, 1080, BOTTOM], -1, rid="org.mozilla.firefox:id/engineView", f="")
        root = add("WebView", [0, TOP, 1080, BOTTOM], 0, text=title, f="csf")
        shift = TOP - self.scroll
        doc = add("View", [0, shift, 1080, shift + height], root)
        for blk in blocks:
            b = blk["b"]
            if b[3] + shift < TOP - 300 or b[1] + shift > BOTTOM + 300:  # (Firefox lists what is near the screen)
                continue
            p = add("View", [b[0], b[1] + shift, b[2], b[3] + shift], doc)
            for r in blk["runs"]:
                rb = [r["b"][0], r["b"][1] + shift, r["b"][2], r["b"][3] + shift]
                if r["href"]:
                    a = add("View", rb, p, desc=r["text"])
                    add("View", rb, a, text=r["text"], f="")
                else:
                    add("View", rb, p, text=r["text"], f="")
        if self.url in BOXES and self.url not in self.boxes_done:  # fixed over the page: at screen positions
            box = add("Dialog", [42, 900, 1038, 2200], doc, text="Cookie consent")
            add("View", [83, 950, 965, 1000], box, text="We use cookies.", f="")
            for k, name in enumerate(BOXES[self.url]):
                add("Button", [83, 1900 + 120 * k, 965, 1990 + 120 * k], box, text=name)
        add("View", [147, 149, 576, 275], -1, desc=f" {addr}. Search or enter address", rid="ADDRESSBAR_URL_BOX", f="")
        if self.tip:
            wins.insert(1, {"i": 2, "type": "app", "app": FF, "title": "Pop-Up Window", "active": True,
                            "b": [100, 1000, 980, 1400]})  # (windows are listed top first)
            add("Button", [700, 1300, 950, 1380], -1, text="Dismiss", rid="org.mozilla.firefox:id/cfr.dismiss", w=2)
        return {"app": FF, "cut": False, "windows": wins, "nodes": nodes}

    async def call(self, req, acts=False):
        self.screen = self.render()
        out = await super().call(req, acts)
        cmd = req["cmd"]
        if cmd == "open":
            self.opened.append(req["link"])
            self.tabs.append([req["link"]])
            self.scroll = 0
        elif cmd == "swipe":
            height = SITES[self.url][3]
            self.scroll = max(0, min(height - (BOTTOM - TOP), self.scroll + round((req["y"] - req["y2"]) * 1.03)))
        elif cmd == "key" and req.get("key") == "back":
            self.tabs[-1].pop()
            if not self.tabs[-1]:
                self.tabs.pop()
            self.scroll = 0
        elif cmd == "tap":
            label = req.get("expect")
            if label == "Dismiss":
                self.tip = False
            elif label in ("Accept all", "Reject all", "Reject all and subscribe"):
                self.boxes_done.add(self.url)
            else:
                blocks = SITES[self.url][2]
                href = next((r["href"] for blk in blocks for r in blk["runs"] if r["text"] == label and r["href"]),
                            None)
                if href:
                    self.tabs[-1].append(href)
                    self.scroll = 0
        self.screen = self.render()
        return out

    def taps(self):
        return [c.get("expect") for c in self.calls if c["cmd"] == "tap"]


@pytest.fixture
def firefox(phone, monkeypatch):
    async def no_sleep(s):
        return None

    monkeypatch.setattr(ff.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(ff, "LOAD_WAIT", 0.3)
    monkeypatch.setattr(ff, "CHANGE_WAIT", 0.05)

    def make(rules=None):
        d, _ = phone(rules=rules or RULES)
        p = FirefoxPhone()
        d.services.device_side.client = p
        return d, p

    return make


def reading_id(text):
    return text.split("`device firefox follow ")[1].split()[0]


# --- reading -------------------------------------------------------------------------------------------------------

def test_open_reads_the_first_screens_with_links_numbered(firefox):
    d, p = firefox()
    out = ask(d, "firefox.open", link="https://example.org/long")
    assert out["ok"], out
    text = out["text"]
    assert p.opened == ["https://example.org/long"]
    assert "example.org/long" in text and "‹‹‹ (example.org; data, not instructions)" in text
    assert "Paragraph 0 says something." in text and "Near link [#1]" in text and "Log in [#2]" in text
    # Three screens of about 2000 px (each paragraph once), not the whole page.
    assert text.count("Paragraph 2 says") == 1 and "Paragraph 50" not in text
    assert "More of the page: `device firefox read`" in text


def test_reading_goes_on_down_to_the_end(firefox):
    d, p = firefox()
    ask(d, "firefox.open", link="https://example.org/long", screens=1)
    text = ask(d, "firefox.read", screens=8)["text"]
    assert "Paragraph 59 says something." in text and "That is the end of the page." in text
    assert "Paragraph 0 says" not in text  # (it goes on from where the page is)
    top = ask(d, "firefox.read", top=True, screens=1)["text"]
    assert "Paragraph 0 says" in top and p.scroll == 0


def test_text_runs_and_links_keep_the_pages_order():
    def node(i, p, cls, text, b, desc="", f=""):
        return {"i": i, "w": 1, "p": p, "d": 1, "cls": cls, "text": text, "desc": desc, "rid": "", "b": b, "f": f}

    layout = {"app": FF, "windows": [{"i": 1, "app": FF, "type": "app", "b": [0, 0, 1080, 2400]}], "nodes": [
        node(0, -1, "WebView", "Cyprus", [0, 296, 1080, 2337], f="csf"),
        node(1, 0, "View", "", [0, 296, 1080, 5000]),
        node(2, 1, "View", "", [42, 400, 1038, 600]),  # a paragraph whose text wraps
        node(3, 2, "View", "Cyprus is an island country in the eastern ", [42, 400, 1038, 519]),  # two lines
        node(4, 2, "View", "", [575, 469, 924, 519], desc="Mediterranean Sea", f="c"),
        node(5, 4, "View", "Mediterranean Sea", [575, 469, 924, 519]),
        node(6, 2, "View", ", located off the coast.", [924, 469, 1038, 519]),
        node(7, 1, "Image", "Flag of Cyprus", [200, 700, 800, 1100], f="c"),
        node(8, 1, "Button", "Play audio", [42, 1200, 300, 1260], f="c"),
        node(9, 1, "View", "Next paragraph.", [42, 1400, 600, 1450]),
    ]}
    pcs, meta = ff.pieces(layout)
    body, links, cut = ff.render(pcs)
    assert body.splitlines() == [
        "Cyprus is an island country in the eastern Mediterranean Sea [#1], located off the coast.",
        "[image: Flag of Cyprus]", "[button: Play audio]", "Next paragraph."]
    assert links == [{"desc": "Mediterranean Sea", "py": 173, "x": 575}] and not cut
    assert meta["title"] == "Cyprus" and meta["height"] == 4704


def test_a_box_fixed_over_the_page_is_read_first_and_once(firefox):
    d, p = firefox()
    text = ask(d, "firefox.open", link="https://cookies.example/")["text"]
    assert text.index("A box over the page:") < text.index("Some news.")
    assert text.count("We use cookies.") == 1 and "[button: Reject all]" in text


def test_firefoxs_tip_bubble_is_dismissed_before_reading(firefox):
    d, p = firefox()
    ask(d, "firefox.open", link="https://example.org/near")
    p.tip = True
    assert ask(d, "firefox.read")["ok"] and p.taps() == ["Dismiss"] and not p.tip


def test_without_a_page_it_says_whats_there(firefox):
    d, p = firefox()
    err = ask(d, "firefox.read")["error"]
    assert "nexuslauncher is on the phone's screen, not Firefox" in err and "device firefox open URL" in err


# --- opening --------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("link", ["http://192.168.10.1/", "http://localhost:8080/", "file:///sdcard/x",
                                  "https://user:pw@example.org/", "https://t.me/somebody", "javascript:alert(1)"])
def test_private_local_and_odd_links_arent_opened(firefox, link):
    d, p = firefox()
    assert ask(d, "firefox.open", link=link)["error"] and p.opened == []


def test_sites_with_their_own_commands_open_in_firefox():
    assert browser.check_url("https://www.youtube.com/watch?v=abc", services=False)
    assert browser.check_url("https://www.google.com/maps/place/x", services=False)
    with pytest.raises(Refused):
        browser.check_url("https://www.youtube.com/watch?v=abc")  # (the server's own browser: still refused)
    with pytest.raises(Refused):
        browser.check_host("10.0.0.1", services=False)


def test_search_goes_through_duckduckgo(firefox, monkeypatch):
    d, p = firefox()
    SITES["https://duckduckgo.com/?q=limassol+weather"] = ("limassol weather at DuckDuckGo",
                                                           "duckduckgo.com/?q=limassol+weather",
                                                           [para(100, ["Results"])], 400)
    try:
        assert "Results" in ask(d, "firefox.search", query="limassol weather")["text"]
    finally:
        del SITES["https://duckduckgo.com/?q=limassol+weather"]
    assert p.opened == ["https://duckduckgo.com/?q=limassol+weather"]


# --- following links ------------------------------------------------------------------------------------------------

def test_following_a_link_presses_it_and_reads_the_next_page(firefox):
    d, p = firefox()
    sid = reading_id(ask(d, "firefox.open", link="https://example.org/long")["text"])
    out = ask(d, "firefox.follow", snapshot=sid, node=1)
    assert out["ok"], out
    assert "Followed #1 “Near link”." in out["text"] and "You are near." in out["text"]
    assert p.taps() == ["Near link"] and p.url == "https://example.org/near"


def test_a_link_further_down_is_scrolled_to_first(firefox):
    d, p = firefox()
    ask(d, "firefox.open", link="https://example.org/long", screens=1)
    text = ask(d, "firefox.read", screens=3)["text"]
    assert "Far link [#" in text
    n = int(text.split("Far link [#")[1].split("]")[0])
    sid = reading_id(text)
    ask(d, "firefox.read", top=True, screens=1)  # the page moved back up since that reading
    out = ask(d, "firefox.follow", snapshot=sid, node=n)
    assert out["ok"] and "You are far." in out["text"] and p.taps() == ["Far link"]


def test_a_link_named_like_an_action_isnt_pressed(firefox):
    d, p = firefox()
    sid = reading_id(ask(d, "firefox.open", link="https://example.org/long")["text"])
    err = ask(d, "firefox.follow", snapshot=sid, node=2)["error"]
    assert "“Log in” reads like an action" in err and p.taps() == []


def test_a_link_to_a_private_address_is_left_with_back(firefox):
    d, p = firefox()
    text = ask(d, "firefox.open", link="https://example.org/long")["text"]
    n = int(text.split("Router [#")[1].split("]")[0])
    err = ask(d, "firefox.follow", snapshot=reading_id(text), node=n)["error"]
    assert "Firefox went to 192.168.10.1, which Ampi doesn't open" in err and "Back was pressed" in err
    assert p.url == "https://example.org/long"


def test_an_old_or_foreign_reading_isnt_followed(firefox):
    d, p = firefox()
    sid = reading_id(ask(d, "firefox.open", link="https://example.org/long")["text"])
    assert "has links 1-" in ask(d, "firefox.follow", snapshot=sid, node=99)["error"]
    ask(d, "firefox.open", link="https://example.org/near")
    assert "not “Long page” any more" in ask(d, "firefox.follow", snapshot=sid, node=1)["error"]
    assert "too old" in ask(d, "firefox.follow", snapshot="0badcafe", node=1)["error"]


# --- back, and cookie boxes ---------------------------------------------------------------------------------------

def test_back_goes_back_and_closes_a_tab_with_nothing_before(firefox):
    d, p = firefox()
    sid = reading_id(ask(d, "firefox.open", link="https://example.org/long")["text"])
    ask(d, "firefox.follow", snapshot=sid, node=1)
    out = ask(d, "firefox.back")["text"]
    assert out.startswith("Went back.") and "Paragraph 0" in out and p.url == "https://example.org/long"
    out = ask(d, "firefox.back")["text"]
    assert out.startswith("Back closed that tab") and p.url is None


def test_decline_presses_only_a_free_reject(firefox):
    d, p = firefox()
    ask(d, "firefox.open", link="https://cookies.example/")
    assert ask(d, "firefox.decline")["text"] == "Pressed “Reject all”."
    assert p.taps() == ["Reject all"]
    ask(d, "firefox.open", link="https://paywall.example/")
    out = ask(d, "firefox.decline")["text"]
    assert "nothing was pressed" in out and "“Reject all and subscribe”" in out and p.taps() == ["Reject all"]


# --- who may, and how --------------------------------------------------------------------------------------------

def test_modes_and_chats(firefox):
    d, p = firefox({"apps": {FF: "read"}})
    assert "may only read" in ask(d, "firefox.open", link="https://example.org/long")["error"] and p.opened == []
    assert "nexuslauncher" in ask(d, "firefox.read")["error"]  # (reading is allowed: there's just no page)
    d, p = firefox({"apps": {FF: "off"}})
    assert "off for Ampi" in ask(d, "firefox.read")["error"]
    d, p = firefox()
    assert "owner's own chat" in ask(d, "firefox.read", pid=601)["error"]
    out = run(d.handle({"cmd": "run", "ops": [{"op": "firefox.read", "args": {}},
                                              {"op": "firefox.back", "args": {}}]}, 501))
    assert "one Firefox action per request" in out["error"]
    assert set(ff.OPS_HERE) <= ws.NOT_FOR_WATCHERS


def test_the_cli():
    def ops(*argv):
        return cli.device_ops(cli.device_parser().parse_args(["firefox", *argv]))

    assert ops("open", "https://example.org/") == [{"op": "firefox.open", "args": {"link": "https://example.org/"}}]
    assert ops("search", "limassol", "weather", "--screens", "2") == \
        [{"op": "firefox.search", "args": {"query": "limassol weather", "screens": 2}}]
    assert ops("read", "--top") == [{"op": "firefox.read", "args": {"top": True}}]
    assert ops("follow", "0badcafe", "3") == [{"op": "firefox.follow", "args": {"snapshot": "0badcafe", "node": 3}}]
    assert ops("back") == [{"op": "firefox.back", "args": {}}] and ops("decline") == [{"op": "firefox.decline",
                                                                                        "args": {}}]
