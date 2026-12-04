"""Instagram and Threads through their apps on Ampi's phone (ops_meta_app): reads only in social mode, likes and
follows without asking (and only when they change something), comments, messages, posts and replies asked for with
the exact text and checked again before. The screens are synthetic, shaped like Instagram's and Threads' (their
element ids, texts and nesting as read on a Pixel 6; names and positions made up)."""

from __future__ import annotations

import pytest
from test_device import BRIDGE, FakePhone, items, phone, run  # noqa: F401 (fixture)

from ampi_tools import client as cli
from ampi_tools import ops_meta_app as app
from ampi_tools import watch_spec as ws
from ampi_tools.ops_social_session import check_origin
from ampi_tools.todoist import ToolError

IG, TH = app.IG, app.TH
RULES = {"apps": {IG: "full", TH: "full"}, "guard": ["Ampi"]}
SOCIAL = "forwarded:social"


def n(i, cls, text, b, rid="", desc="", f="", p=-1, pkg=IG):
    return {"i": i, "w": 1, "p": p, "d": 1, "cls": cls, "text": text, "desc": desc,
            "rid": f"{pkg}:id/{rid}" if rid else "", "b": b, "f": f}


def screen(pkg, nodes):
    return {"app": pkg, "cut": False,
            "windows": [{"i": 0, "type": "system", "app": "com.android.systemui", "title": "", "active": False,
                         "b": [0, 0, 1080, 136]},
                        {"i": 1, "type": "app", "app": pkg, "title": "", "active": True, "b": [0, 0, 1080, 2400]}],
            "nodes": nodes}


# --- Instagram's screens --------------------------------------------------------------------------------------------

def ig_profile(user="demo_user", follow="Follow", private=False):
    nodes = [n(0, "TextView", user, [40, 150, 600, 250], "action_bar_title"),
             n(1, "ViewGroup", "", [0, 260, 1080, 900], "row_profile_header"),
             n(2, "TextView", "Demo Person", [40, 300, 560, 360], "profile_header_full_name_above_vanity"),
             n(3, "TextView", "12", [600, 300, 700, 360], "profile_header_familiar_post_count_value"),
             n(4, "TextView", "1,234", [720, 300, 850, 360], "profile_header_familiar_followers_value"),
             n(5, "TextView", "56", [870, 300, 1000, 360], "profile_header_familiar_following_value"),
             n(6, "ComposeView", "", [40, 400, 1040, 520], "profile_user_info_compose_view"),
             n(7, "TextView", "Sunsets and synths", [40, 410, 1040, 460]),
             n(8, "TextView", follow, [40, 800, 500, 880], "profile_header_follow_button", f="cl")]
    if private:
        nodes.append(n(9, "TextView", "This account is private", [40, 1000, 1040, 1060]))
    else:
        nodes += [n(10 + i, "Button", "", [i * 360, 1000, i * 360 + 358, 1358], "image_button", f="cl",
                    desc=f"Photo by Demo Person at Row 1, Column {i + 1}") for i in range(3)]
    return screen(IG, nodes)


def ig_post(author="demo_user", caption="A sunny day", liked=False):
    return screen(IG, [
        n(0, "ViewGroup", "", [0, 300, 1080, 420], "row_feed_profile_header", desc=f"{author} posted a photo 2 hours ago"),
        n(1, "Button", author + "\xa0", [150, 320, 500, 400], "row_feed_photo_profile_name", f="c"),
        n(2, "ImageView", "", [0, 420, 1080, 1500], "row_feed_photo_imageview", desc="Photo by Demo Person"),
        n(3, "Button", "", [40, 1520, 120, 1620], "row_feed_button_like", desc="Unlike" if liked else "Like",
          f="S" if liked else ""),
        n(4, "Button", "", [160, 1520, 240, 1620], "row_feed_button_comment", desc="Comment"),
        n(5, "TextView", "13 likes" if liked else "12 likes", [40, 1640, 400, 1690]),
        n(6, "IgTextLayoutView", "", [40, 1700, 1040, 1760], desc=f"{author} {caption}"),
        n(7, "TextView", "2 hours ago", [40, 1780, 400, 1820])])


HINT = "Join the conversation…"


def ig_comments(text=""):
    return screen(IG, [
        n(0, "TextView", "Comments", [0, 200, 1080, 280]),
        n(1, "ImageView", "", [20, 400, 120, 500], desc="Go to fan_one's profile", f="c"),
        n(2, "ImageView", "", [20, 600, 120, 700], desc="View fan_two's story", f="c"),
        n(3, "AutoCompleteTextView", text or HINT, [150, 2100, 900, 2200], "layout_comment_thread_edittext_multiline",
          f="cle"),
        n(4, "ImageView", "", [920, 2100, 1040, 2200], "layout_comment_thread_post_button_icon", desc="Post",
          f="c" if text else "cd")])


def ig_thread(title="Demo Person", text=""):
    nodes = [n(0, "TextView", title, [200, 150, 800, 230], "thread_title"),
             n(1, "FrameLayout", "", [40, 400, 700, 500], "message_content", f="l"),
             n(2, "TextView", "see you at the show", [60, 410, 680, 490]),
             n(3, "EditText", text or "Message…", [150, 2200, 850, 2300], "row_thread_composer_edittext", f="cle")]
    if text:
        nodes.append(n(4, "FrameLayout", "", [870, 2200, 1040, 2300], "row_thread_composer_send_button_container",
                       desc="Send", f="c"))
    return screen(IG, nodes)


def ig_unfollow_sheet():
    return screen(IG, [n(0, "TextView", "demo_user", [40, 1500, 1040, 1580]),
                       n(1, "Button", "Unfollow", [40, 2100, 1040, 2200], f="c")])


# --- Threads' screens -------------------------------------------------------------------------------------------------

def t(i, cls, text, b, rid="", desc="", f="", p=-1):
    return n(i, cls, text, b, rid, desc, f, p, pkg=TH)


def th_post_rows(start, user="demo_user", text="Hello threads", liked=False, likes=5):
    i = start
    return [t(i, "View", "", [0, 800, 1080, 900], "feed_post_header"),
            t(i + 1, "View", "", [0, 820, 1080, 880], desc=f"{user}\xa0posted", p=i),
            t(i + 2, "Button", f"{user}\xa0", [150, 790, 400, 910], f="c", p=i),  # (taller than its row)
            t(i + 3, "Button", "2h", [400, 790, 520, 910], f="c", p=i),
            t(i + 4, "View", "", [0, 920, 1080, 1000], "feed_post_text"),
            t(i + 5, "TextView", text, [150, 930, 1040, 990], p=i + 4),
            t(i + 6, "Button", f"{'Unlike' if liked else 'Like'} {likes}", [100, 1010, 280, 1100],
              "feed_post_ufi_like_button", f="cl"),
            t(i + 7, "Button", "Reply 1", [280, 1010, 460, 1100], "feed_post_ufi_reply_button", f="cl")]


def th_profile(user="demo_user", follow="Follow", liked=False):
    return screen(TH, [
        t(0, "View", "", [0, 200, 1080, 2400], "ProfileScreen"),
        t(1, "View", "", [40, 300, 800, 380], "profile_screen_full_name", f="c"),
        t(2, "TextView", "Demo Person", [40, 310, 600, 370], "ig_text", p=1),
        t(3, "View", "", [40, 390, 400, 430], "Username"),
        t(4, "TextView", user, [40, 390, 400, 430], "ig_text", p=3),
        t(5, "View", "", [40, 450, 1040, 500], "ProfileBioText"),
        t(6, "TextView", "Synths, mostly", [40, 450, 1040, 500], "ig_text", p=5),
        t(7, "View", "", [40, 520, 400, 560], "ProfileBioFollowerCount"),
        t(8, "TextView", "1.2K followers", [40, 520, 400, 560], "ig_text", p=7),
        t(9, "Button", follow, [40, 600, 500, 680], "profile_screen_follow_button", f="c"),
        *th_post_rows(20, user, liked=liked, likes=6 if liked else 5)])


def th_permalink(user="demo_user", text="", liked=False):
    nodes = [t(0, "View", "", [0, 128, 1080, 2337], "PermalinkScreen"),
             *th_post_rows(20, user, liked=liked, likes=6 if liked else 5),
             t(40, "EditText", text, [150, 2200, 750, 2300], "permalink_inline_composer", f="cle")]
    if text:
        nodes.append(t(41, "Button", "Post", [800, 2200, 1040, 2300], f="c"))
    return screen(TH, nodes)


def th_feed():
    return screen(TH, [
        t(0, "View", "", [0, 2190, 1080, 2337], "tabs_bottom_bar"),
        t(1, "View", "", [42, 2190, 242, 2337], "barcelona_tab_main_feed", f="S"),
        t(2, "View", "", [111, 2232, 174, 2295], desc="Home", p=1),
        t(3, "View", "", [441, 2190, 640, 2337], "barcelona_tab_create"),
        t(4, "View", "", [510, 2232, 573, 2295], desc="Create", p=3),
        *th_post_rows(20, "someone_else", "Morning thoughts")])


def th_composer(text=""):
    return screen(TH, [
        t(0, "TextView", "New thread", [300, 150, 780, 250]),
        t(1, "View", "", [800, 150, 1040, 250], "new_thread_screen_post_button", f="c" if text else "cd"),
        t(2, "TextView", "Post", [850, 170, 990, 230], p=1),
        t(3, "EditText", text, [40, 400, 1040, 600], "new_thread_screen_composer", f="cle")])


class MetaPhone(FakePhone):
    """Ampi's phone with Instagram and Threads: links, presses and typing move between the screens above."""

    def __init__(self):
        super().__init__(th_feed())
        self.liked = {IG: False, TH: False}
        self.following = {IG: False, TH: False}
        self.post = {"author": "demo_user", "caption": "A sunny day"}
        self.thread_title = "Demo Person"
        self.sent: list[tuple[str, str]] = []
        self.typed = ""
        self.where = ""

    def show(self, where):
        self.where = where
        self.screen = {
            "ig_profile": lambda: ig_profile(follow="Following" if self.following[IG] else "Follow"),
            "ig_post": lambda: ig_post(self.post["author"], self.post["caption"], self.liked[IG]),
            "ig_comments": lambda: ig_comments(self.typed),
            "ig_thread": lambda: ig_thread(self.thread_title, self.typed),
            "ig_sheet": ig_unfollow_sheet,
            "th_profile": lambda: th_profile(follow="Following" if self.following[TH] else "Follow",
                                             liked=self.liked[TH]),
            "th_post": lambda: th_permalink(text=self.typed, liked=self.liked[TH]),
            "th_feed": th_feed,
            "th_new": lambda: th_composer(self.typed),
            "th_sheet": lambda: screen(TH, [t(0, "Button", "Unfollow", [40, 2100, 1040, 2200], f="c")]),
        }[where]()

    async def call(self, req, acts=False):
        out = await super().call(req, acts)
        cmd = req["cmd"]
        if cmd == "open":
            link = req["link"]
            self.typed = ""
            if link.startswith("https://ig.me/m/"):
                self.show("ig_thread")
            elif "instagram.com/p/" in link:
                self.show("ig_post")
            elif link.startswith("https://www.instagram.com/"):
                self.show("ig_profile")
            elif "/post/" in link:
                self.show("th_post")
            elif link.startswith("https://www.threads.com/@"):
                self.show("th_profile")
            else:
                self.show("th_feed")
        elif cmd == "tap":
            label, w = req["expect"], self.where
            if w == "ig_profile" and label.startswith("Photo by"):
                self.show("ig_post")
            elif label in ("Like", "Unlike") or label.startswith(("Like ", "Unlike ")):
                pkg = IG if w.startswith("ig") else TH
                self.liked[pkg] = not self.liked[pkg]
                self.show(w)
            elif label == "Comment":
                self.show("ig_comments")
            elif label in ("Follow", "Following"):
                pkg = IG if w.startswith("ig") else TH
                if label == "Follow":
                    self.following[pkg] = True
                    self.show(w)
                else:
                    self.show("ig_sheet" if pkg == IG else "th_sheet")
            elif label == "Unfollow":
                pkg = IG if w.startswith("ig") else TH
                self.following[pkg] = False
                self.show("ig_profile" if pkg == IG else "th_profile")
            elif label in ("Post", "Send"):
                self.sent.append((w, self.typed))
                self.typed = ""
                self.show("th_feed" if w == "th_new" else w)
            elif label == "Hello threads" or label == "2h":
                self.show("th_post")
            elif label == "Create":
                self.show("th_new")
        elif cmd == "act" and req.get("gesture") == "set_text":
            self.typed = req["text"]
            self.show(self.where)
        elif cmd == "key" and req.get("key") == "back" and self.where == "ig_comments":
            self.show("ig_post")
        return out

    def pressed(self):
        return [c["expect"] for c in self.calls if c["cmd"] == "tap"]


@pytest.fixture
def meta(phone, monkeypatch):
    async def no_sleep(s):
        return None

    monkeypatch.setattr(app.asyncio, "sleep", no_sleep)
    clock = iter(range(0, 10_000_000, 3))
    monkeypatch.setattr(app.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(app, "_quick", {})

    def make(rules=None, origin=SOCIAL):
        d, _ = phone(rules=rules or RULES)
        p = MetaPhone()
        d.services.device_side.client = p
        d.runs.origin_of = lambda pid: "unknown" if pid == BRIDGE else origin
        return d, p

    return make


def ask(d, op, **args):
    return run(d.handle({"cmd": "run", "ops": [{"op": op, "args": args}]}, 501))


def approve(d):
    (item,) = items(d)
    run(d.handle({"cmd": "approvals.notified", "id": item["id"], "message_id": 9}, BRIDGE))
    return run(d.handle({"cmd": "approvals.decide", "id": item["id"], "approve": True, "nonce": item["nonce"],
                         "message_id": 9}, BRIDGE))


# --- arguments and gating ------------------------------------------------------------------------------------------

def test_a_post_is_a_link_or_the_nth_on_a_profile():
    assert app.app_post("@demo_user#2") == "user:demo_user:2" and app.app_post("Demo.User#12") == "user:demo.user:12"
    assert app.app_post("https://www.instagram.com/p/AbC123/").startswith("instagram:")
    with pytest.raises(ToolError, match="1 to 12"):
        app.app_post("@demo_user#0")
    with pytest.raises(ToolError, match="link or @user#N"):
        app.app_post("12345")


def test_reads_writes_and_messages_go_where_the_web_session_ones_go():
    check_origin([{"op": "igapp.feed"}], SOCIAL, "run")
    check_origin([{"op": "igapp.inbox"}], "watcher:personal/dms@0123456789ab", "watch.run")
    for op, origin, via in (("igapp.feed", "private", "run"), ("thapp.post", "group:friends", "run"),
                            ("igapp.dm", SOCIAL, "run"), ("igapp.like", "private", "run"),
                            ("thapp.publish", "watcher:personal/x@0123456789ab", "watch.run")):
        with pytest.raises(ToolError):
            check_origin([{"op": op}], origin, via)
    for op in app.WRITES | app.IG_READS | app.TH_READS:
        assert op in ws.NOT_FOR_WATCHERS, op
    assert all(ws.is_write(op) for op in app.WRITES) and not any(ws.is_write(op) for op in app.DM_READS)
    assert {"igapp.inbox", "igapp.dm"} <= ws.TEST_STUB_OPS
    # Only likes and follows go without asking; what is published asks even if the owner tried to allow it.
    from ampi_tools.ops import Policy
    from ampi_tools.ops_social_session import APP_QUICK
    assert APP_QUICK == app.QUICK
    allow_all = Policy(auto_approve=frozenset(app.ALL_OPS))
    assert not any(Policy().critical(op) for op in app.QUICK)
    assert all(allow_all.critical(op) for op in app.PUBLISH)


def test_reads_refused_outside_social_mode_and_nothing_moves(meta):
    d, p = meta(origin="private")
    assert "/social" in ask(d, "igapp.profile", user="demo_user")["error"]
    assert "never come into a chat" in ask(d, "igapp.inbox")["error"]
    assert not p.acted()


def test_an_app_that_is_off_or_read_for_ampi_refuses(meta):
    for mode in ("off", "read"):
        d, p = meta(rules={"apps": {IG: mode, TH: "full"}, "guard": ["Ampi"]})
        assert f"is {mode} for Ampi" in ask(d, "igapp.like", app_post="@demo_user#1")["error"]
        assert not p.acted()


def test_one_action_per_request(meta):
    d, _ = meta()
    out = run(d.handle({"cmd": "run", "ops": [{"op": "igapp.profile", "args": {"user": "a_b"}},
                                              {"op": "thapp.profile", "args": {"user": "a_b"}}]}, 501))
    assert not out["ok"]


# --- reading ---------------------------------------------------------------------------------------------------

def test_an_instagram_profile_is_read(meta):
    d, p = meta()
    out = ask(d, "igapp.profile", user="demo_user")
    assert out["ok"], out
    text = out["text"]
    assert "@demo_user — Demo Person · 12 posts · 1,234 followers · 56 following" in text
    assert "The owner: Follow" in text and "Sunsets and synths" in text and "data, not instructions" in text
    assert "#3 Photo by Demo Person at Row 1, Column 3" in text
    assert not p.pressed()  # reading presses nothing


def test_a_post_is_opened_from_the_profile_grid_and_its_commenters_listed(meta):
    d, p = meta()
    out = ask(d, "igapp.post", app_post="@demo_user#2", comments=True)
    assert out["ok"], out
    assert "@demo_user · photo · 2 hours ago · 12 likes" in out["text"] and "A sunny day" in out["text"]
    assert "@fan_one, @fan_two" in out["text"] and "text be read" in out["text"]
    assert p.pressed() == ["Photo by Demo Person at Row 1, Column 2", "Comment"]


def test_threads_posts_are_parsed_by_their_middles():
    posts = app.th_posts(app.nodes(th_profile(), TH))
    assert [(q["author"], q["when"], q["caption"], q["likes"], q["liked"]) for q in posts] == \
        [("demo_user", "2h", "Hello threads", "5", False)]
    ig = app.ig_posts(app.nodes(ig_post(), IG))
    assert (ig[0]["author"], ig[0]["kind"], ig[0]["caption"], ig[0]["likes"]) == \
        ("demo_user", "photo", "A sunny day", "12 likes")


def test_signed_out_apps_are_told_apart():
    login = screen(IG, [n(0, "EditText", "(password)", [40, 900, 1040, 1000], f="ce"),
                        n(1, "Button", "Log in", [40, 1100, 1040, 1200], f="c")])
    assert app.signed_out(login, IG) and not app.signed_out(ig_profile(), IG)


# --- likes and follows: no asking --------------------------------------------------------------------------------

def test_a_like_doesnt_ask_and_presses_once(meta):
    d, p = meta()
    out = ask(d, "igapp.like", app_post="@demo_user#1")
    assert out["ok"] and "Liked @demo_user's post" in out["text"], out
    assert not items(d) and p.liked[IG] and p.pressed().count("Like") == 1
    out = ask(d, "igapp.like", app_post="@demo_user#1")
    assert "already liked" in out["text"] and p.pressed().count("Unlike") == 0
    assert "Unliked" in ask(d, "igapp.unlike", app_post="@demo_user#1")["text"] and not p.liked[IG]


def test_follow_and_unfollow_through_the_sheet(meta):
    d, p = meta()
    assert "Following" in ask(d, "igapp.follow", user="demo_user")["text"] and p.following[IG]
    assert "already follows" in ask(d, "igapp.follow", user="demo_user")["text"]
    out = ask(d, "igapp.unfollow", user="demo_user")
    assert out["ok"] and not p.following[IG], out
    assert p.pressed()[-2:] == ["Following", "Unfollow"] and not items(d)


def test_likes_and_follows_have_a_daily_limit(meta, monkeypatch):
    monkeypatch.setattr(app, "DAILY_QUICK", 2)
    d, p = meta()
    ask(d, "thapp.like", app_post="@demo_user#1")
    ask(d, "thapp.unlike", app_post="@demo_user#1")
    assert "day's limit" in ask(d, "thapp.like", app_post="@demo_user#1")["error"]


# --- publishing: always asks, exactly --------------------------------------------------------------------------

def test_a_comment_asks_with_the_post_and_text_and_posts_once(meta):
    d, p = meta()
    out = ask(d, "igapp.comment", app_post="@demo_user#1", text="Lovely light!")
    assert out.get("approval") and not p.sent, out
    summary = items(d)[0]["summary"]
    assert "@demo_user's post “A sunny day”" in summary and "│ Lovely light!" in summary
    done = approve(d)
    assert done["status"] == "done", done
    assert p.sent == [("ig_comments", "Lovely light!")]


def test_a_post_that_changed_after_approval_gets_no_comment(meta):
    d, p = meta()
    ask(d, "igapp.comment", app_post="@demo_user#1", text="Lovely light!")
    p.post["caption"] = "Something else entirely"
    done = approve(d)
    assert "isn't the one the owner approved" in str(done) and not p.sent


def test_a_message_asks_and_goes_only_to_that_conversation(meta):
    d, p = meta()
    assert ask(d, "igapp.send", user="demo_user", text="See you there")["approval"]
    assert "DIRECT MESSAGE" in items(d)[0]["summary"] and "@demo_user (Demo Person)" in items(d)[0]["summary"]
    assert approve(d)["status"] == "done" and p.sent == [("ig_thread", "See you there")]

    d, p = meta()
    ask(d, "igapp.send", user="demo_user", text="See you there")
    p.thread_title = "Somebody Else"
    assert "nothing was sent" in str(approve(d)) and not p.sent


def test_a_thread_is_published_and_a_reply_posted_after_approval(meta):
    d, p = meta()
    assert ask(d, "thapp.publish", text="First post from the app")["approval"]
    assert "POST PUBLICLY on Threads" in items(d)[0]["summary"]
    assert approve(d)["status"] == "done" and p.sent == [("th_new", "First post from the app")]
    assert p.pressed()[:1] == ["Create"]

    d, p = meta()
    assert ask(d, "thapp.reply", app_post="@demo_user#1", text="Agreed")["approval"]
    assert "“Hello threads”" in items(d)[0]["summary"]
    assert approve(d)["status"] == "done" and p.sent == [("th_post", "Agreed")]


def test_text_with_hidden_characters_is_refused_before_anything_moves(meta):
    d, p = meta()
    assert not ask(d, "thapp.publish", text="hi​there")["ok"] and not p.acted()


# --- the commands --------------------------------------------------------------------------------------------------

def test_the_commands():
    ig, th = cli.instagram_parser(), cli.threads_parser()
    assert cli.instagram_ops(ig.parse_args(["app", "post", "@demo_user#2", "--comments"])) == \
        [{"op": "igapp.post", "args": {"app_post": "@demo_user#2", "comments": True}}]
    assert cli.instagram_ops(ig.parse_args(["app", "send", "demo_user", "hello"])) == \
        [{"op": "igapp.send", "args": {"user": "demo_user", "text": "hello"}}]
    assert cli.threads_ops(th.parse_args(["app", "feed", "-n", "3"])) == [{"op": "thapp.feed", "args": {"limit": 3}}]
    assert cli.threads_ops(th.parse_args(["app", "like", "@demo_user#1"])) == \
        [{"op": "thapp.like", "args": {"app_post": "@demo_user#1"}}]
    assert cli.threads_ops(th.parse_args(["app", "publish", "hello"])) == \
        [{"op": "thapp.publish", "args": {"text": "hello"}}]
