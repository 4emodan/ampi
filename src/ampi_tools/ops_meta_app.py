"""Instagram and Threads through their own apps on Ampi's phone (docs/DEVICE.md), signed in to the owner's account
(`signin app instagram`): `igapp.*` and `threads`' `thapp.*` operations. They sit beside the web-session adapter
(ops_social_session.py, `igweb.*`/`thweb.*`) and follow its rules exactly (check_origin there):

- What they read (feed, profiles, posts, search results) was written by strangers: only a conversation the owner
  switched to social mode (/social, no web tools) gets it. Direct messages (`igapp.inbox`, `igapp.dm`) only go to a
  watcher's own adapter step, never into a chat.
- Likes and follows don't ask the owner (their choice), at most DAILY_QUICK a day per app; comments, posts, replies
  and direct messages always ask, show exactly what will be published, and are checked again on the phone right
  before (the post or the account must still be what the owner approved).

Screens are recognised by the apps' own element ids (Instagram 4xx, Threads 4xx, English). Anything unexpected stops
the step and says what is on screen; nothing is pressed on a guess. What the apps don't expose to accessibility isn't
read: Instagram's comment texts (only who commented), photos and videos.
"""

from __future__ import annotations

import asyncio
import re
import time
from datetime import date
from typing import Any
from urllib.parse import quote

from . import ops_device as dev
from .meta import check_text, exact_block, social_ref, text_extras
from .ops import FIELDS, OPS, PRE_RESOLVE, Op, Result, Services, clean, need
from .ops_social_session import DATA_NOTE, _done, _vault_warning, one
from .todoist import ToolError

IG = "com.instagram.android"
TH = "com.instagram.barcelona"
NAMES = {IG: "Instagram", TH: "Threads"}
IG_LINK = "https://www.instagram.com/"
TH_LINK = "https://www.threads.com/"

IG_READS = frozenset({"igapp.feed", "igapp.profile", "igapp.post", "igapp.search"})
TH_READS = frozenset({"thapp.feed", "thapp.profile", "thapp.post", "thapp.search"})
DM_READS = frozenset({"igapp.inbox", "igapp.dm"})
QUICK = frozenset({"igapp.like", "igapp.unlike", "igapp.follow", "igapp.unfollow",
                   "thapp.like", "thapp.unlike", "thapp.follow", "thapp.unfollow"})
PUBLISH = frozenset({"igapp.comment", "igapp.send", "thapp.publish", "thapp.reply"})
WRITES = QUICK | PUBLISH
ALL_OPS = IG_READS | TH_READS | DM_READS | WRITES

WAIT = 20  # seconds for a screen to come
DAILY_QUICK = 60  # likes and follows (and their undoing) a day, per app
MAX_ITEMS = 15
IG_COMMENT_LIMIT, IG_DM_LIMIT, TH_LIMIT = 2200, 1000, 500
TIME_RE = re.compile(r"^(?:just now|yesterday|\d{1,2} (?:second|minute|hour|day|week)s? ago|\d{1,2}[smhdw]|"
                     r"[A-Z][a-z]{2,8} \d{1,2}(?:, \d{4})?|\d{1,2}/\d{1,2}/\d{2,4})$", re.I)
LIKES_RE = re.compile(r"^(?:[\d.,]+[KkMm]? likes?|Liked by .+)$")
COMMENTS_RE = re.compile(r"^View (?:all )?([\d.,]+[KkMm]?) comments?$")
POST_REF_RE = re.compile(r"^@?([A-Za-z0-9._]{1,30})#(\d{1,2})$")


class Moving(ToolError):
    """The screen changed while it was read: nothing was pressed."""


# --- arguments ----------------------------------------------------------------------------------------------------


def app_post(v: Any) -> str:
    """A post: its link (instagram.com/p/…, threads.com/@user/post/…) or @user#N, the Nth post their profile shows."""
    s = v.strip() if isinstance(v, str) else v
    if isinstance(s, str):
        m = POST_REF_RE.fullmatch(s)
        if m:
            n = int(m.group(2))
            if not 1 <= n <= 12:
                raise ToolError("@user#N: N is 1 to 12 (the Nth post their profile shows)")
            return f"user:{m.group(1).lower()}:{n}"
    ref = social_ref(v)
    if ref.startswith("id:"):
        raise ToolError("in the app, a post is its link or @user#N (the Nth post on their profile)")
    return ref


def _flag(v: Any) -> bool:
    if not isinstance(v, bool):
        raise ToolError("expected true or false")
    return v


FIELDS.update({"app_post": app_post, "comments": _flag})


# --- reading the screen -------------------------------------------------------------------------------------------


def rid(n: dict) -> str:
    return str(n.get("rid") or "").rsplit("/", 1)[-1]


def label(n: dict) -> str:
    return str(n.get("text") or "").strip() or str(n.get("desc") or "").strip()


def nodes(layout: dict, pkg: str) -> list[dict]:
    """The app's own elements: its topmost app window (not the keyboard, not dialogs of other apps)."""
    for w in layout.get("windows") or []:
        if w.get("app") == pkg and w.get("type") == "app":
            return [n for n in layout.get("nodes") or [] if n.get("w") == w.get("i")]
    return []


def by_rid(ns: list[dict], *ids: str) -> list[dict]:
    return [n for n in ns if rid(n) in ids]


def first(ns: list[dict], *ids: str) -> dict | None:
    hits = sorted(by_rid(ns, *ids), key=lambda n: (n["b"][1], n["b"][0]))
    return hits[0] if hits else None


def inside(n: dict, box: list[int], slack: int = 2) -> bool:
    b = n.get("b") or [0, 0, 0, 0]
    return b[0] >= box[0] - slack and b[1] >= box[1] - slack and b[2] <= box[2] + slack and b[3] <= box[3] + slack


def texts_in(ns: list[dict], box: list[int]) -> list[str]:
    """The texts of TextViews inside a box, top to bottom."""
    got = [n for n in ns if n.get("cls") in ("TextView", "IgTextLayoutView") and inside(n, box) and label(n)]
    return [label(n) for n in sorted(got, key=lambda n: (n["b"][1], n["b"][0]))]


def visible(n: dict, layout: dict) -> bool:
    b = n.get("b") or [0, 0, 0, 0]
    return b[3] - b[1] >= 8 and b[2] - b[0] >= 8 and b[1] < dev._height(layout)


def is_selected(n: dict) -> bool:
    return "S" in str(n.get("f") or "")


def is_disabled(n: dict) -> bool:
    return "d" in str(n.get("f") or "")


def what_is_there(layout: dict, pkg: str) -> str:
    if layout.get("app") != pkg:
        return f"{layout.get('app') or 'nothing readable'} is in front, not {NAMES[pkg]}"
    words = [label(n) for n in nodes(layout, pkg) if label(n) and visible(n, layout)]
    return f"{NAMES[pkg]} shows: " + "; ".join(one(w, 60) for w in words[:14])


def signed_out(layout: dict, pkg: str) -> bool:
    ns = nodes(layout, pkg)
    labels = {label(n) for n in ns}
    if pkg == IG:
        return "(password)" in {str(n.get("text") or "") for n in ns} and bool(labels & {"Log in", "Log In"})
    return bool(labels & {"Log in or sign up", "Use another profile", "Continue with Instagram"})


# --- acting ---------------------------------------------------------------------------------------------------------


def allowed(s: Services, pkg: str) -> None:
    mode = dev.mode_of(s, pkg)
    if mode in ("off", "read"):
        raise ToolError(f"the {NAMES[pkg]} app on Ampi's phone is {mode} for Ampi (the owner's [device] settings); "
                        "moving through it is acting there")


async def screen(s: Services, pkg: str) -> dict:
    await dev.side(s).client.call({"cmd": "wake"})
    layout = await dev._guard(s, acts=True, reading=True)
    if layout.get("app") == pkg and signed_out(layout, pkg):
        raise ToolError(f"the {NAMES[pkg]} app on Ampi's phone isn't signed in: `signin app "
                        f"{'instagram' if pkg == IG else 'threads'}` (the owner unlocks the login)")
    return layout


async def open_link(s: Services, pkg: str, link: str) -> None:
    woke = await dev.side(s).client.call({"cmd": "wake"})
    if not woke.get("screen_on", True):
        raise ToolError("Ampi's phone didn't turn its screen on; nothing was done")
    await dev._act(s, {"app": pkg}, {"cmd": "open", "link": link})


async def confirm(s: Services, pkg: str, ok, what: str, secs: float = 10) -> dict | str:
    """After a press: the screen once ok(), or a text saying the press happened but wasn't seen to take."""
    try:
        return await wait_for(s, pkg, ok, what, secs)
    except ToolError:
        return f"Pressed {what} in {NAMES[pkg]} on Ampi's phone, but it didn't show the change: look at the screen (`device screen`) before trying again."


async def wait_for(s: Services, pkg: str, ok, what: str, secs: float = WAIT) -> dict:
    """Reads the screen until ok(layout) is true (it gets the app's own elements)."""
    deadline = time.monotonic() + secs
    while True:
        await asyncio.sleep(1.0)
        layout = await screen(s, pkg)
        if layout.get("app") == pkg and ok(nodes(layout, pkg)):
            return layout
        if time.monotonic() >= deadline:
            raise ToolError(f"{NAMES[pkg]} didn't show {what}; " + what_is_there(layout, pkg))


def aim(layout: dict, n: dict) -> tuple[int, int]:
    """A point where the phone names `n` itself."""
    b = n["b"]
    pts = [dev._center(n)] + [(b[0] + (b[2] - b[0]) * (2 * i + 1) // 12, b[1] + (b[3] - b[1]) * (2 * j + 1) // 6)
                              for j in range(3) for i in range(6)]
    for x, y in pts:
        if dev.named_at(layout, n.get("w"), x, y) is n:
            return x, y
    raise Moving(f"“{one(label(n), 40)}” is covered on the screen; nothing was pressed")


async def press(s: Services, pkg: str, layout: dict, n: dict) -> None:
    """Presses `n` after the phone confirms it is still what is at that point."""
    text = label(n)
    if not text:
        raise ToolError("internal: an element without a label isn't pressed")
    x, y = aim(layout, n)
    at = await dev._at(s, x, y)
    if at.get("app") != pkg or str(at.get("label") or "").strip() != text:
        raise Moving(f"{NAMES[pkg]}'s screen changed while it was read; nothing was pressed")
    await dev._act(s, {"app": pkg}, {"cmd": "tap", "x": x, "y": y, "expect": text, "long": False})


async def press_box(s: Services, pkg: str, n: dict) -> None:
    """Presses an unlabelled box (a tab, an icon button) in its middle, as what the phone names there."""
    x, y = dev._center(n)
    at = await dev._at(s, x, y)
    text = str(at.get("label") or "").strip()
    if at.get("app") != pkg or not text:
        raise Moving(f"nothing of {NAMES[pkg]}'s to press there; nothing was pressed")
    await dev._act(s, {"app": pkg}, {"cmd": "tap", "x": x, "y": y, "expect": text, "long": False})


async def press_label(s: Services, pkg: str, layout: dict, text: str, within: list[int] | None = None) -> None:
    hits = [n for n in nodes(layout, pkg) if label(n) == text and visible(n, layout) and (within is None or inside(n, within))]
    if len(hits) != 1:
        raise ToolError(f"{'no' if not hits else len(hits)} “{text}” on {NAMES[pkg]}'s screen; nothing was pressed ("
                        + what_is_there(layout, pkg) + ")")
    await press(s, pkg, layout, hits[0])


async def put_text(s: Services, pkg: str, field_rid: str, value: str) -> dict:
    """Puts `value` into the app's field `field_rid` (replacing what it had); returns the screen after, with the field
    checked to hold exactly that."""
    layout = await screen(s, pkg)
    f = first(nodes(layout, pkg), field_rid)
    if f is None:
        raise ToolError(f"the text field isn't on {NAMES[pkg]}'s screen; " + what_is_there(layout, pkg))
    x, y = dev._center(f)
    at = await dev._at(s, x, y)
    if at.get("app") != pkg:
        raise Moving(f"something other than {NAMES[pkg]} is at its text field; nothing was typed")
    await dev._act(s, {"app": pkg}, {"cmd": "act", "x": x, "y": y, "expect": str(at.get("label") or ""),
                                     "gesture": "set_text", "text": value})
    await asyncio.sleep(0.8)
    layout = await screen(s, pkg)
    f = first(nodes(layout, pkg), field_rid)
    if f is None or str(f.get("text") or "") != value:
        raise ToolError(f"{NAMES[pkg]}'s field didn't take the text exactly; nothing was sent (the field may still hold "
                        "some of it: look at the screen)")
    return layout


def left(field_rid: str, text: str):
    """The field no longer holds `text` (composers show their hint as text again once sent)."""
    return lambda ns: str((first(ns, field_rid) or {}).get("text") or "") != text


async def clear_text(s: Services, pkg: str, field_rid: str) -> None:
    try:
        layout = await screen(s, pkg)
        f = first(nodes(layout, pkg), field_rid)
        if f is not None and f.get("text"):
            x, y = dev._center(f)
            at = await dev._at(s, x, y)
            await dev._act(s, {"app": pkg}, {"cmd": "act", "x": x, "y": y, "expect": str(at.get("label") or ""),
                                             "gesture": "set_text", "text": ""})
    except ToolError:
        pass


async def scroll(s: Services, pkg: str, layout: dict) -> None:
    h = dev._height(layout)
    x, y, y2 = 540, int(h * 0.68), int(h * 0.32)
    at = await dev._at(s, x, y)
    if at.get("app") != pkg:
        raise ToolError(f"something other than {NAMES[pkg]} is on the phone's screen now; stopped")
    await dev._act(s, {"app": pkg}, {"cmd": "swipe", "x": x, "y": y, "x2": x, "y2": y2, "ms": 450})
    await asyncio.sleep(1.0)


_quick: dict[str, list] = {}


def count_quick(pkg: str) -> None:
    today = date.today().isoformat()
    day, n = _quick.get(pkg, [today, 0])
    if day != today:
        n = 0
    if n >= DAILY_QUICK:
        raise ToolError(f"{DAILY_QUICK} likes and follows in {NAMES[pkg]} today already: that's the day's limit")
    _quick[pkg] = [today, n + 1]


# --- Instagram: reading -----------------------------------------------------------------------------------------------


def ig_posts(ns: list[dict]) -> list[dict]:
    """The posts a feed-like list shows (home feed, a post opened from a profile or a link), top to bottom."""
    posts: list[dict] = []
    cur: dict | None = None
    for n in sorted(ns, key=lambda n: (n["b"][1], 0 if rid(n) == "row_feed_profile_header" else 1, n.get("i", 0))):
        r, lab = rid(n), label(n)
        if r == "row_feed_profile_header":
            m = re.match(r"^(\S+)\s+posted\s+(?:an?\s+)?(\w+)\s*(.*)$", lab)  # (names end in a no-break space)
            cur = {"author": m.group(1) if m else "", "kind": m.group(2) if m else "", "when": m.group(3) if m else "",
                   "caption": "", "likes": "", "comments": "", "flags": [], "liked": None, "like": None,
                   "comment": None, "top": n["b"][1]}
            posts.append(cur)
            continue
        if cur is None:
            continue
        if r == "row_feed_photo_profile_name" and lab:
            cur["author"] = lab.replace("\xa0", " ").strip()
        elif r == "secondary_label" and lab in ("Sponsored", "Suggested for you"):
            cur["flags"].append(lab.lower())
        elif r == "row_feed_button_like":
            cur["like"], cur["liked"] = n, (lab != "Like") or is_selected(n)
        elif r == "row_feed_button_comment":
            cur["comment"] = n
        elif LIKES_RE.match(lab):
            cur["likes"] = lab
        elif COMMENTS_RE.match(lab):
            cur["comments"] = COMMENTS_RE.match(lab).group(1)
        elif n.get("cls") == "IgTextLayoutView" and lab and not cur["caption"]:
            cap = lab
            if cur["author"] and cap.startswith(cur["author"] + " "):
                cap = cap[len(cur["author"]) + 1:]
            cur["caption"] = re.sub(r"\s*(?:…|\.\.\.)?\s*more$", "…", cap)
        elif n.get("cls") == "TextView" and TIME_RE.match(lab) and not cur["when"]:
            cur["when"] = lab
    for p in posts:
        p["author"] = p["author"].replace("\xa0", " ").strip()
    return posts


def ig_caption_buttons(ns: list[dict], post: dict) -> str:
    """In a single post's view the caption comes as buttons: the author, then its text, then "more"."""
    below = sorted([n for n in ns if n.get("cls") == "Button" and n["b"][1] > post["top"] and label(n)],
                   key=lambda n: (n["b"][1], n["b"][0]))
    for i, n in enumerate(below):
        if label(n).replace("\xa0", " ").strip() == post["author"] and i + 1 < len(below) \
                and below[i + 1]["b"][1] == n["b"][1] and label(below[i + 1]) != "more":
            return label(below[i + 1])
    return ""


def post_line(p: dict, i: int | None = None) -> str:
    bits = [f"@{p['author']}" + (f" ({', '.join(p['flags'])})" if p["flags"] else "")]
    if p.get("kind"):
        bits.append(p["kind"])
    if p.get("when"):
        bits.append(p["when"])
    if p.get("likes"):
        bits.append(p["likes"])
    if p.get("comments"):
        bits.append(f"{p['comments']} comments")
    if p.get("liked"):
        bits.append("liked by the owner")
    head = (f"{i}. " if i is not None else "") + " · ".join(bits)
    return head + (f"\n   {one(p['caption'], 600)}" if p.get("caption") else "")


def ig_profile_of(ns: list[dict]) -> dict:
    get = lambda *ids: label(first(ns, *ids) or {})  # noqa: E731
    info = first(ns, "profile_user_info_compose_view")
    bio = texts_in(ns, info["b"]) if info else []
    return {"user": get("action_bar_title"),
            "name": get("profile_header_full_name_above_vanity", "profile_header_full_name"),
            "posts": get("profile_header_familiar_post_count_value"),
            "followers": get("profile_header_familiar_followers_value"),
            "following": get("profile_header_familiar_following_value"),
            "follow": get("profile_header_follow_button"),
            "context": get("profile_header_follow_context_text"),
            "bio": bio,
            "private": any(label(n) == "This account is private" for n in ns),
            "grid": [label(n) for n in sorted(by_rid(ns, "image_button"), key=lambda n: (n["b"][1], n["b"][0]))]}


def ig_on_profile(user: str):
    def ok(ns: list[dict]) -> bool:
        t = first(ns, "action_bar_title")
        return (t is not None and label(t).lower() == user.lower() and first(ns, "row_profile_header") is not None) or \
            any(label(n).startswith("Sorry, this page") or label(n) == "User not found" for n in ns)
    return ok


async def ig_open_profile(s: Services, user: str) -> dict:
    await open_link(s, IG, f"{IG_LINK}{user}/")
    layout = await wait_for(s, IG, ig_on_profile(user), f"@{user}'s profile")
    if first(nodes(layout, IG), "row_profile_header") is None:
        raise ToolError(f"Instagram has no account @{user} (or it isn't available)")
    return layout


def ig_has_post(ns: list[dict]) -> bool:
    return first(ns, "row_feed_profile_header") is not None and first(ns, "row_feed_button_like") is not None


async def ig_open_post(s: Services, ref: str) -> tuple[dict, dict]:
    """Opens the post `ref` (app_post) in Instagram; (screen, the post as read)."""
    kind, _, rest = ref.partition(":")
    if kind == "instagram":
        await open_link(s, IG, f"{IG_LINK}p/{rest}/")
    elif kind == "user":
        user, _, n = rest.rpartition(":")
        layout = await ig_open_profile(s, user)
        for _ in range(4):
            grid = sorted(by_rid(nodes(layout, IG), "image_button"), key=lambda n: (n["b"][1], n["b"][0]))
            whole = [g for g in grid if g["b"][3] <= dev._height(layout) - 120 and g["b"][3] - g["b"][1] > 200]
            if len(whole) >= int(n):
                await press(s, IG, layout, whole[int(n) - 1])
                break
            if ig_profile_of(nodes(layout, IG))["private"]:
                raise ToolError(f"@{user}'s account is private: its posts aren't shown")
            await scroll(s, IG, layout)
            layout = await screen(s, IG)
        else:
            raise ToolError(f"@{user}'s profile doesn't show {n} posts")
    else:
        raise ToolError("that's a Threads post; use `threads app`")
    layout = await wait_for(s, IG, ig_has_post, "the post")
    ns = nodes(layout, IG)
    posts = ig_posts(ns)
    if not posts:
        raise ToolError("the post didn't open; " + what_is_there(layout, IG))
    p = posts[0]
    if not p["caption"]:
        p["caption"] = ig_caption_buttons(ns, p)
    return layout, p


async def ig_post_read(s: Services, ref: str, comments: bool) -> str:
    layout, p = await ig_open_post(s, ref)
    if p["like"] is None or p["likes"] == "":
        await scroll(s, IG, layout)
        layout = await screen(s, IG)
        more = ig_posts(nodes(layout, IG))
        if more and more[0]["author"] == p["author"]:
            for k in ("likes", "comments", "caption", "when"):
                p[k] = p[k] or more[0][k]
            p["like"], p["liked"], p["comment"] = more[0]["like"], more[0]["liked"], more[0]["comment"]
    out = [post_line(p)]
    if comments and p["comment"] is not None:
        await press(s, IG, layout, p["comment"])
        layout = await wait_for(s, IG, lambda ns: any(label(n) == "Comments" for n in ns), "its comments")
        people = []
        for n in nodes(layout, IG):
            m = re.match(r"^(?:Go to|View) (\S+?)'s (?:profile|story)$", label(n))
            if m and m.group(1) not in people:
                people.append(m.group(1))
        out.append("Commented (newest first as the app sorts them; Instagram's app doesn't let their text be read): "
                   + (", ".join(f"@{u}" for u in people[:20]) or "nobody yet"))
        await dev._act(s, {"app": IG}, {"cmd": "key", "key": "back"})
    return "\n".join(out)


async def ig_feed(s: Services, a: dict) -> Result:
    allowed(s, IG)
    want = min(int(a.get("limit") or 5), MAX_ITEMS)
    await open_link(s, IG, IG_LINK)
    layout = await wait_for(s, IG, lambda ns: first(ns, "feed_tab") is not None, "its home feed")
    seen: dict[tuple, dict] = {}
    for _ in range(want * 2 + 2):
        for p in ig_posts(nodes(layout, IG)):
            key = (p["author"], p["when"])  # (the caption may come in only after a scroll)
            if p["author"] and key not in seen:
                seen[key] = p
            elif key in seen:
                old = seen[key]
                for k in ("likes", "comments", "caption", "when"):
                    old[k] = old[k] or p[k]
                if p["like"] is not None:
                    old["liked"] = p["liked"]
        if len(seen) > want:
            break
        await scroll(s, IG, layout)
        layout = await screen(s, IG)
    items = list(seen.values())[:want]
    if not items:
        return "Instagram's home feed on Ampi's phone shows no posts now (" + what_is_there(layout, IG) + ")"
    return _done(f"Instagram home feed in the app on Ampi's phone {DATA_NOTE}:\n"
                 + "\n".join(post_line(p, i + 1) for i, p in enumerate(items))
                 + "\nTo act on one: its author's profile (`instagram app profile USER`) or a link; `@user#N` names the "
                   "Nth post on a profile.")


async def ig_profile(s: Services, a: dict) -> Result:
    (user,) = need(a, "user")
    allowed(s, IG)
    layout = await ig_open_profile(s, user)
    p = ig_profile_of(nodes(layout, IG))
    lines = [f"@{p['user'] or user}" + (f" — {one(p['name'], 80)}" if p["name"] else "")
             + f" · {p['posts'] or '?'} posts · {p['followers'] or '?'} followers · {p['following'] or '?'} following",
             f"The owner: {p['follow'] or '?'}" + (" (private account)" if p["private"] else ""),
             f"Bio {DATA_NOTE}: " + (one(" / ".join(p["bio"]), 500) if p["bio"] else "(none)")]
    if p["context"]:
        lines.append(one(p["context"], 120))
    if p["grid"]:
        lines.append("Posts on the profile (@user#N is the Nth): " + "; ".join(
            f"#{i + 1} {one(g, 80)}" for i, g in enumerate(p["grid"][:9])))
    return _done("\n".join(lines))


async def ig_post(s: Services, a: dict) -> Result:
    (ref,) = need(a, "app_post")
    allowed(s, IG)
    return _done(f"Instagram post in the app on Ampi's phone {DATA_NOTE}:\n"
                 + await ig_post_read(s, ref, bool(a.get("comments"))))


async def ig_search(s: Services, a: dict) -> Result:
    (q,) = need(a, "query")
    q = clean(q, 60)
    allowed(s, IG)
    await open_link(s, IG, IG_LINK)
    layout = await wait_for(s, IG, lambda ns: first(ns, "search_tab") is not None, "its tabs")
    await press(s, IG, layout, first(nodes(layout, IG), "search_tab"))
    layout = await wait_for(s, IG, lambda ns: first(ns, "action_bar_search_edit_text") is not None, "its search field")
    await put_text(s, IG, "action_bar_search_edit_text", q)
    await asyncio.sleep(2.0)
    layout = await screen(s, IG)
    ns = nodes(layout, IG)
    rows = []
    for t in sorted(by_rid(ns, "row_search_keyword_title", "row_search_user_username"), key=lambda n: n["b"][1]):
        sub = [label(n) for n in by_rid(ns, "row_search_keyword_subtitle", "row_search_user_fullname", "row_search_user_info")
               if n["b"][1] >= t["b"][1] and n["b"][1] - t["b"][3] < 30 and label(n)]
        rows.append(one(label(t), 60) + (f" — {one(sub[0], 80)}" if sub else ""))
    if not rows:
        return f"Instagram found nothing for “{q}” (" + what_is_there(layout, IG) + ")"
    return _done(f"Instagram search for “{q}” in the app {DATA_NOTE} (name — username • followers; a row without "
                 "followers is a search term):\n" + "\n".join(f"- {r}" for r in rows[:MAX_ITEMS]))


def ig_inbox_rows(ns: list[dict], width: int = 1080) -> list[str]:
    rows = []
    for n in ns:
        b = n.get("b") or [0, 0, 0, 0]
        if n.get("cls") == "View" and "c" in str(n.get("f")) and b[0] == 0 and b[2] >= width - 2 and 120 < b[3] - b[1] < 300:
            t = texts_in(ns, b)
            if t:
                rows.append(t)
    return [" · ".join(one(x, 200) for x in r) for r in rows]


async def ig_inbox(s: Services, a: dict) -> Result:
    allowed(s, IG)
    await open_link(s, IG, IG_LINK)
    layout = await wait_for(s, IG, lambda ns: first(ns, "direct_tab") is not None, "its tabs")
    await press(s, IG, layout, first(nodes(layout, IG), "direct_tab"))
    layout = await wait_for(s, IG, lambda ns: first(ns, "inbox_refreshable_thread_list_recyclerview") is not None, "its inbox")
    rows = ig_inbox_rows(nodes(layout, IG))
    return _done(f"Instagram direct messages, newest conversations first {DATA_NOTE} (name · last message · when; "
                 "nothing was opened, nothing marked seen):\n" + ("\n".join(f"- {r}" for r in rows) or "(none)"))


def ig_thread(ns: list[dict]) -> list[str]:
    """A conversation's messages on screen, oldest first: who (them / the owner, by side) and what."""
    out = []
    marks = [n for n in ns if n.get("cls") == "TextView" and not rid(n) and n["b"][0] < 40 and n["b"][2] > 1000 and label(n)]
    blocks = by_rid(ns, "message_content")
    for n in sorted(blocks + marks, key=lambda n: n["b"][1]):
        if rid(n) != "message_content":
            out.append(f"— {one(label(n), 60)} —")
            continue
        parts = [m for m in ns if inside(m, n["b"]) and m is not n and label(m)
                 and m.get("cls") in ("TextView", "IgTextLayoutView")]
        if not parts:
            continue
        left = min(m["b"][0] for m in parts)
        who = "them" if left < 300 else "owner"
        out.append(f"{who}: " + " / ".join(one(label(m), 400) for m in sorted(parts, key=lambda m: m["b"][1])))
    return out


async def ig_dm(s: Services, a: dict) -> Result:
    (user,) = need(a, "user")
    allowed(s, IG)
    await open_link(s, IG, f"https://ig.me/m/{user}")
    layout = await wait_for(s, IG, lambda ns: first(ns, "row_thread_composer_edittext") is not None, "the conversation")
    ns = nodes(layout, IG)
    title = label(first(ns, "thread_title") or {})
    return _done(f"Instagram conversation with {one(title, 60)} (@{user}), the part on screen {DATA_NOTE} (opening it "
                 "marks it seen for them):\n" + ("\n".join(ig_thread(ns)) or "(no messages)"))


# --- Instagram: changes -------------------------------------------------------------------------------------------------


async def ig_like(s: Services, a: dict, like: bool) -> Result:
    (ref,) = need(a, "app_post")
    allowed(s, IG)
    layout, p = await ig_open_post(s, ref)
    if p["like"] is None:
        await scroll(s, IG, layout)
        layout = await screen(s, IG)
        posts = ig_posts(nodes(layout, IG))
        if not posts or posts[0]["author"] != p["author"] or posts[0]["like"] is None:
            raise ToolError("the post's like button isn't on the screen; nothing was pressed")
        p["like"], p["liked"] = posts[0]["like"], posts[0]["liked"]
    if p["liked"] == like:
        return f"@{p['author']}'s post is already {'liked' if like else 'not liked'} by the owner; nothing was pressed."
    count_quick(IG)
    await press(s, IG, layout, p["like"])
    after = await confirm(s, IG, lambda ns: any(q["liked"] == like for q in ig_posts(ns)[:1]), "Like")
    if isinstance(after, str):
        return after
    q = ig_posts(nodes(after, IG))[0]
    return f"{'Liked' if like else 'Unliked'} @{q['author']}'s post ({one(p['caption'], 80) or p['when']}) on Instagram."


async def ig_follow(s: Services, a: dict, follow: bool) -> Result:
    (user,) = need(a, "user")
    allowed(s, IG)
    layout = await ig_open_profile(s, user)
    b = first(nodes(layout, IG), "profile_header_follow_button")
    if b is None:
        raise ToolError(f"no follow button on @{user}'s profile (is it the owner's own?)")
    state = label(b)
    now = state in ("Following", "Requested")
    if now == follow:
        return f"The owner {'already follows' if follow else 'does not follow'} @{user} ({state}); nothing was pressed."
    count_quick(IG)
    await press(s, IG, layout, b)
    if not follow:
        sheet = await wait_for(s, IG, lambda ns: any(label(n) in ("Unfollow", "Cancel request") for n in ns),
                               "the unfollow choice", 8)
        word = next(label(n) for n in nodes(sheet, IG) if label(n) in ("Unfollow", "Cancel request"))
        await press_label(s, IG, sheet, word)
    after = await confirm(s, IG, lambda ns: (label(first(ns, "profile_header_follow_button") or {}) in
                                             (("Following", "Requested") if follow else ("Follow", "Follow back"))),
                          "Follow" if follow else "Unfollow")
    if isinstance(after, str):
        return after
    return f"Instagram: @{user} — {label(first(nodes(after, IG), 'profile_header_follow_button') or {})}."


async def ig_like_op(s: Services, a: dict) -> Result:
    return await ig_like(s, a, True)


async def ig_unlike_op(s: Services, a: dict) -> Result:
    return await ig_like(s, a, False)


async def ig_follow_op(s: Services, a: dict) -> Result:
    return await ig_follow(s, a, True)


async def ig_unfollow_op(s: Services, a: dict) -> Result:
    return await ig_follow(s, a, False)


def same_post(want: dict, got: dict) -> bool:
    """(A post without text is told apart by when it was posted: one that turns older meanwhile isn't acted on.)"""
    return want.get("author") == got.get("author") and want.get("caption", "")[:80] == got.get("caption", "")[:80] \
        and (bool(want.get("caption")) or want.get("when") == got.get("when"))


async def ig_resolve_comment(s: Services, a: dict) -> dict:
    ref, text = need(a, "app_post", "text")
    text = check_text(text, IG_COMMENT_LIMIT, emoji_bytes=False)
    allowed(s, IG)
    _, p = await ig_open_post(s, ref)
    return {"resolved": {"ref": ref, "author": p["author"], "caption": p["caption"], "when": p["when"], "text": text,
                         "vault": _vault_warning(s, text)}}


async def ig_comment(s: Services, a: dict) -> Result:
    r = a.get("resolved")
    if not isinstance(r, dict):
        raise ToolError("internal: the post wasn't read first")
    allowed(s, IG)
    layout, p = await ig_open_post(s, r["ref"])
    if not same_post(r, p):
        raise ToolError("that post isn't the one the owner approved any more (author or caption differ); nothing was "
                        "commented")
    if p["comment"] is None:
        raise ToolError("the post's comment button isn't on the screen; nothing was commented")
    await press(s, IG, layout, p["comment"])
    await wait_for(s, IG, lambda ns: first(ns, "layout_comment_thread_edittext_multiline") is not None, "its comments")
    layout = await put_text(s, IG, "layout_comment_thread_edittext_multiline", r["text"])
    send = first(nodes(layout, IG), "layout_comment_thread_post_button_icon")
    if send is None or is_disabled(send):
        await clear_text(s, IG, "layout_comment_thread_edittext_multiline")
        raise ToolError("Instagram's Post button isn't there or can't be pressed; nothing was commented")
    await press(s, IG, layout, send)
    try:
        await wait_for(s, IG, left("layout_comment_thread_edittext_multiline", r["text"]), "the comment sent", 15)
    except ToolError:
        return ("Pressed Post on Instagram, but the comment is still in the field after 15 s: look at Ampi's phone "
                "(`device screen`) before trying again.")
    await dev._act(s, {"app": IG}, {"cmd": "key", "key": "back"})
    return f"Commented on @{r['author']}'s Instagram post, from the app on Ampi's phone."


async def describe_ig_comment(s: Services, a: dict) -> str:
    r = a.get("resolved") or {}
    lines = [f"Comment PUBLICLY on Instagram (the app on Ampi's phone, as you) on @{clean(r.get('author', ''), 40)}'s "
             f"post “{clean(r.get('caption', ''), 100)}” ({clean(r.get('when', ''), 30)}), {len(r.get('text', ''))} "
             "characters, exactly as it will appear:", exact_block(r.get("text", ""))]
    lines += [f"  {x}" for x in text_extras(r.get("text", ""))]
    if r.get("vault"):
        lines.append("  ⚠ the text contains something stored in your personal info (or a card-like number)")
    lines.append("Right before, Ampi opens the post again: if it isn't this one, nothing is commented.")
    return "\n".join(lines)


async def ig_resolve_send(s: Services, a: dict) -> dict:
    user, text = need(a, "user", "text")
    text = check_text(text, IG_DM_LIMIT, emoji_bytes=False)
    allowed(s, IG)
    layout = await ig_open_profile(s, user)
    p = ig_profile_of(nodes(layout, IG))
    return {"resolved": {"user": user, "name": p["name"], "follow": p["follow"], "text": text,
                         "vault": _vault_warning(s, text)}}


def thread_is(title: str, want: dict) -> bool:
    t = title.replace("\xa0", " ").strip().lower()
    return bool(t) and t in {str(want.get("name") or "").strip().lower(), str(want.get("user") or "").lower()}


async def ig_send(s: Services, a: dict) -> Result:
    r = a.get("resolved")
    if not isinstance(r, dict):
        raise ToolError("internal: the account wasn't read first")
    allowed(s, IG)
    await open_link(s, IG, f"https://ig.me/m/{r['user']}")
    layout = await wait_for(s, IG, lambda ns: first(ns, "row_thread_composer_edittext") is not None, "the conversation")
    title = label(first(nodes(layout, IG), "thread_title") or {})
    if not thread_is(title, r):
        raise ToolError(f"the conversation that opened is with “{one(title, 40)}”, not @{r['user']}; nothing was sent")
    layout = await put_text(s, IG, "row_thread_composer_edittext", r["text"])
    send = first(nodes(layout, IG), "row_thread_composer_send_button_container")
    if send is None or is_disabled(send):
        await clear_text(s, IG, "row_thread_composer_edittext")
        raise ToolError("Instagram's Send button isn't there or can't be pressed; nothing was sent")
    inner = first(nodes(layout, IG), "row_thread_composer_send_button_background") or send
    await press(s, IG, layout, inner if label(inner) else send)
    try:
        await wait_for(s, IG, left("row_thread_composer_edittext", r["text"]), "the message sent", 15)
    except ToolError:
        return "Pressed Send on Instagram, but the message is still in the field: look at Ampi's phone before trying again."
    return f"Sent the message to @{r['user']} on Instagram, from the app on Ampi's phone."


async def describe_ig_send(s: Services, a: dict) -> str:
    r = a.get("resolved") or {}
    who = f"@{clean(r.get('user', ''), 40)}" + (f" ({clean(r.get('name', ''), 60)})" if r.get("name") else "")
    lines = [f"Send a DIRECT MESSAGE on Instagram (the app on Ampi's phone, as you) to {who}, you: "
             f"{clean(r.get('follow', '?'), 20)}; {len(r.get('text', ''))} characters, exactly:", exact_block(r.get("text", ""))]
    lines += [f"  {x}" for x in text_extras(r.get("text", ""))]
    if r.get("vault"):
        lines.append("  ⚠ the text contains something stored in your personal info (or a card-like number)")
    lines.append("If you don't follow each other it goes as a message request (one message only).")
    return "\n".join(lines)


# --- Threads: reading -----------------------------------------------------------------------------------------------------


def th_posts(ns: list[dict]) -> list[dict]:
    posts: list[dict] = []
    cur: dict | None = None
    text_boxes: list[list[int]] = []
    # By their middles: a header's buttons reach above it (taller than the row they are in).
    for n in sorted(ns, key=lambda n: (n["b"][1] + n["b"][3], 0 if rid(n) == "feed_post_header" else 1, n.get("i", 0))):
        r, lab = rid(n), label(n)
        if r == "feed_post_header":
            m = re.match(r"^(\S+)\s+(?:posted|reposted|replied)", lab)  # (names end in a no-break space)
            cur = {"author": m.group(1) if m else "", "when": "", "text": [], "likes": "", "replies": "", "reposts": "",
                   "liked": None, "like": None, "reply": None, "media": False, "top": n["b"][1], "text_node": None,
                   "when_node": None}
            posts.append(cur)
            text_boxes = []
            continue
        if cur is None:
            continue
        posted = re.match(r"^(\S+)\s+(?:posted|reposted|replied)$", lab)
        if not cur["author"] and posted and n["b"][1] - cur["top"] < 60:  # (the header's label is on its child)
            cur["author"] = posted.group(1)
        elif r == "feed_post_text":
            text_boxes.append(n["b"])
        elif r == "feed_post_ufi_like_button":
            m = re.match(r"^(Like|Unlike|Liked)\s*([\d.,]+[KkM]?)?$", lab)
            cur["like"] = n
            cur["liked"] = (m is not None and m.group(1) != "Like") or is_selected(n)
            cur["likes"] = (m.group(2) if m else "") or ""
        elif r == "feed_post_ufi_reply_button":
            cur["reply"] = n
            cur["replies"] = lab.removeprefix("Reply").strip()
        elif r == "feed_post_ufi_repost_button":
            cur["reposts"] = lab.removeprefix("Repost").strip()
        elif lab == "Photo preview" or lab == "Video preview":
            cur["media"] = True
        elif n.get("cls") == "Button" and re.fullmatch(r"\d{1,3}[smhdw]|\d{2}/\d{2}/\d{2,4}|[A-Z][a-z]{2} \d{1,2}(?:, \d{4})?", lab) and not cur["when"]:
            cur["when"], cur["when_node"] = lab, n
        elif n.get("cls") == "TextView" and not r and any(inside(n, b) for b in text_boxes) and lab:
            if not re.fullmatch(r"\d+/\d+", lab):
                cur["text"].append(lab)
                cur["text_node"] = cur["text_node"] or n
    for p in posts:
        p["caption"] = "\n".join(p["text"])
    return posts


def th_line(p: dict, i: int | None = None) -> str:
    bits = [f"@{p['author']}"]
    if p["when"]:
        bits.append(p["when"])
    for k, w in (("likes", "likes"), ("replies", "replies"), ("reposts", "reposts")):
        if p[k]:
            bits.append(f"{p[k]} {w}")
    if p["media"]:
        bits.append("with photo/video")
    if p["liked"]:
        bits.append("liked by the owner")
    head = (f"{i}. " if i is not None else "") + " · ".join(bits)
    return head + (f"\n   {one(p['caption'], 600)}" if p["caption"] else "")


async def th_home(s: Services) -> dict:
    await open_link(s, TH, TH_LINK)
    layout = await wait_for(s, TH, lambda ns: first(ns, "barcelona_tab_main_feed") is not None, "its feed")
    return layout


async def th_feed(s: Services, a: dict) -> Result:
    allowed(s, TH)
    want = min(int(a.get("limit") or 5), MAX_ITEMS)
    layout = await th_home(s)
    seen: dict[tuple, dict] = {}
    for _ in range(want * 2 + 2):
        for p in th_posts(nodes(layout, TH)):
            key = (p["author"], p["when"], p["caption"][:60])
            if p["author"] and p["caption"] and key not in seen:
                seen[key] = p
            elif key in seen and p["like"] is not None:
                seen[key].update({k: p[k] for k in ("likes", "replies", "reposts", "liked")})
        if len(seen) > want:
            break
        await scroll(s, TH, layout)
        layout = await screen(s, TH)
    items = list(seen.values())[:want]
    return _done(f"Threads feed (For you) in the app on Ampi's phone {DATA_NOTE}:\n"
                 + ("\n".join(th_line(p, i + 1) for i, p in enumerate(items)) or "(nothing)"))


def th_profile_of(ns: list[dict]) -> dict:
    def text_of(r: str) -> str:
        box = first(ns, r)
        return " ".join(texts_in(ns, box["b"])) if box else ""
    return {"name": text_of("profile_screen_full_name"), "user": text_of("Username"), "bio": text_of("ProfileBioText"),
            "followers": text_of("ProfileBioFollowerCount"),
            "follow": label(first(ns, "profile_screen_follow_button") or {})}


async def th_open_profile(s: Services, user: str) -> dict:
    await open_link(s, TH, f"{TH_LINK}@{user}")
    layout = await wait_for(s, TH, lambda ns: first(ns, "ProfileScreen") is not None and
                            label(first(ns, "profile_screen_follow_button") or {}) not in ("", "Loading")
                            or any(label(n) in ("Profile not found", "This profile isn't available") for n in ns),
                            f"@{user}'s profile")
    p = th_profile_of(nodes(layout, TH))
    if p["user"].lower() != user.lower():
        raise ToolError(f"Threads has no profile @{user} (or it isn't available)")
    return layout


def th_has_post(ns: list[dict]) -> bool:
    return first(ns, "PermalinkScreen") is not None and first(ns, "feed_post_ufi_like_button") is not None


async def th_open_post(s: Services, ref: str) -> tuple[dict, dict]:
    kind, _, rest = ref.partition(":")
    if kind == "threads":
        user, _, code = rest.partition(":")
        await open_link(s, TH, f"{TH_LINK}@{user}/post/{code}")
    elif kind == "user":
        user, _, n = rest.rpartition(":")
        layout = await th_open_profile(s, user)
        for _ in range(6):
            posts = [p for p in th_posts(nodes(layout, TH)) if p["author"].lower() == user.lower()
                     and (p["text_node"] or p["when_node"])]
            if len(posts) >= int(n):
                await press(s, TH, layout, posts[int(n) - 1]["text_node"] or posts[int(n) - 1]["when_node"])
                break
            await scroll(s, TH, layout)
            layout = await screen(s, TH)
        else:
            raise ToolError(f"@{user}'s profile doesn't show {n} posts")
    else:
        raise ToolError("that's an Instagram post; use `instagram app`")
    layout = await wait_for(s, TH, th_has_post, "the post")
    posts = th_posts(nodes(layout, TH))
    if not posts:
        raise ToolError("the post didn't open; " + what_is_there(layout, TH))
    return layout, posts[0]


async def th_profile(s: Services, a: dict) -> Result:
    (user,) = need(a, "user")
    allowed(s, TH)
    layout = await th_open_profile(s, user)
    ns = nodes(layout, TH)
    p = th_profile_of(ns)
    posts = [q for q in th_posts(ns) if q["author"].lower() == user.lower()]
    lines = [f"@{user} on Threads — {one(p['name'], 80)} · {p['followers'] or '?'} · the owner: {p['follow'] or '?'}",
             f"Bio {DATA_NOTE}: {one(p['bio'], 500) or '(none)'}"]
    if posts:
        lines.append("Their posts on screen (@user#N is the Nth):")
        lines += [th_line(q, i + 1) for i, q in enumerate(posts[:6])]
    return _done("\n".join(lines))


async def th_post(s: Services, a: dict) -> Result:
    (ref,) = need(a, "app_post")
    allowed(s, TH)
    layout, p = await th_open_post(s, ref)
    replies = th_posts(nodes(layout, TH))[1:]
    lines = [f"Threads post in the app on Ampi's phone {DATA_NOTE}:", th_line(p)]
    if replies:
        lines.append("Replies on screen:")
        lines += [th_line(q, i + 1) for i, q in enumerate(replies[:10])]
    return _done("\n".join(lines))


async def th_search(s: Services, a: dict) -> Result:
    (q,) = need(a, "query")
    q = clean(q, 60)
    allowed(s, TH)
    # Threads' own search link opens the app's results for it (its top posts, sometimes profiles first).
    await open_link(s, TH, f"{TH_LINK}search?q={quote(q)}")

    def ready(ns: list[dict]) -> bool:
        f = first(ns, "BdsSearchBarInput")
        return f is not None and str(f.get("text") or "") == q and (
            first(ns, "FeedPostRow", "BdsPeopleCell") is not None
            or any(label(n).startswith("No results") for n in ns))

    layout = await wait_for(s, TH, ready, f"results for “{q}”")
    await asyncio.sleep(1.5)  # (the rest of the first rows)
    layout = await screen(s, TH)
    ns = nodes(layout, TH)
    rows = []
    for c in sorted(by_rid(ns, "BdsPeopleCell"), key=lambda n: n["b"][1]):
        t = [x for x in texts_in(ns, c["b"]) if x not in ("Follow", "Following")]
        if t:
            rows.append(" · ".join(one(x, 80) for x in t))
    posts = [p for p in th_posts(ns) if p["author"]]
    if not rows and not posts:
        return f"Threads found nothing for “{q}” (" + what_is_there(layout, TH) + ")"
    out = [f"Threads search for “{q}” in the app {DATA_NOTE}:"]
    if rows:
        out += ["Profiles (username · name · followers):"] + [f"- {r}" for r in rows[:MAX_ITEMS]]
    if posts:
        out += ["Top posts:"] + [th_line(p, i + 1) for i, p in enumerate(posts[:8])]
    return _done("\n".join(out))


# --- Threads: changes -----------------------------------------------------------------------------------------------------


async def th_like(s: Services, a: dict, like: bool) -> Result:
    (ref,) = need(a, "app_post")
    allowed(s, TH)
    layout, p = await th_open_post(s, ref)
    if p["like"] is None:
        raise ToolError("the post's like button isn't on the screen; nothing was pressed")
    if p["liked"] == like:
        return f"@{p['author']}'s thread is already {'liked' if like else 'not liked'} by the owner; nothing was pressed."
    count_quick(TH)
    await press(s, TH, layout, p["like"])
    after = await confirm(s, TH, lambda ns: any(q["liked"] == like for q in th_posts(ns)[:1]), "Like")
    if isinstance(after, str):
        return after
    return f"{'Liked' if like else 'Unliked'} @{p['author']}'s thread ({one(p['caption'], 80)}) on Threads."


async def th_follow(s: Services, a: dict, follow: bool) -> Result:
    (user,) = need(a, "user")
    allowed(s, TH)
    layout = await th_open_profile(s, user)
    b = first(nodes(layout, TH), "profile_screen_follow_button")
    state = label(b or {})
    now = state in ("Following", "Requested")
    if b is None or state not in ("Follow", "Follow back", "Following", "Requested"):
        raise ToolError(f"no follow button on @{user}'s Threads profile ({state or 'none'})")
    if now == follow:
        return f"The owner {'already follows' if follow else 'does not follow'} @{user} on Threads; nothing was pressed."
    count_quick(TH)
    await press(s, TH, layout, b)
    if not follow:
        sheet = await wait_for(s, TH, lambda ns: any(label(n) == "Unfollow" for n in ns), "the unfollow choice", 8)
        await press_label(s, TH, sheet, "Unfollow")
    after = await confirm(s, TH, lambda ns: (label(first(ns, "profile_screen_follow_button") or {}) in
                                             (("Following", "Requested") if follow else ("Follow", "Follow back"))),
                          "Follow" if follow else "Unfollow")
    if isinstance(after, str):
        return after
    return f"Threads: @{user} — {label(first(nodes(after, TH), 'profile_screen_follow_button') or {})}."


async def th_like_op(s: Services, a: dict) -> Result:
    return await th_like(s, a, True)


async def th_unlike_op(s: Services, a: dict) -> Result:
    return await th_like(s, a, False)


async def th_follow_op(s: Services, a: dict) -> Result:
    return await th_follow(s, a, True)


async def th_unfollow_op(s: Services, a: dict) -> Result:
    return await th_follow(s, a, False)


async def th_resolve_publish(s: Services, a: dict) -> dict:
    (text,) = need(a, "text")
    text = check_text(text, TH_LIMIT, emoji_bytes=False)
    allowed(s, TH)
    return {"resolved": {"text": text, "vault": _vault_warning(s, text)}}


async def th_publish(s: Services, a: dict) -> Result:
    r = a.get("resolved")
    if not isinstance(r, dict):
        raise ToolError("internal: the text wasn't checked first")
    allowed(s, TH)
    layout = await th_home(s)
    create = first(nodes(layout, TH), "barcelona_tab_create")
    if create is None:
        raise ToolError("Threads' Create tab isn't there; " + what_is_there(layout, TH))
    await press_box(s, TH, create)
    await wait_for(s, TH, lambda ns: first(ns, "new_thread_screen_composer") is not None, "a new thread")
    layout = await put_text(s, TH, "new_thread_screen_composer", r["text"])
    button = first(nodes(layout, TH), "new_thread_screen_post_button")
    post = [n for n in nodes(layout, TH) if label(n) == "Post" and button is not None and inside(n, button["b"], 20)]
    can = [n for n in nodes(layout, TH) if button is not None and inside(n, button["b"], 20) and "c" in str(n.get("f"))]
    if not post or not can or any(is_disabled(n) for n in can):
        await clear_text(s, TH, "new_thread_screen_composer")
        raise ToolError("Threads' Post button isn't there or can't be pressed; nothing was posted")
    await press(s, TH, layout, post[0])
    try:
        await wait_for(s, TH, lambda ns: first(ns, "new_thread_screen_composer") is None, "the thread posted", 20)
    except ToolError:
        return "Pressed Post on Threads, but the new thread is still open after 20 s: look at Ampi's phone before trying again."
    return "Posted the thread on Threads as the owner, from the app on Ampi's phone."


async def describe_th_publish(s: Services, a: dict) -> str:
    r = a.get("resolved") or {}
    lines = [f"POST PUBLICLY on Threads as you (the app on Ampi's phone), {len(r.get('text', ''))} characters, exactly:",
             exact_block(r.get("text", ""))]
    lines += [f"  {x}" for x in text_extras(r.get("text", ""))]
    if r.get("vault"):
        lines.append("  ⚠ the text contains something stored in your personal info (or a card-like number)")
    return "\n".join(lines)


async def th_resolve_reply(s: Services, a: dict) -> dict:
    ref, text = need(a, "app_post", "text")
    text = check_text(text, TH_LIMIT, emoji_bytes=False)
    allowed(s, TH)
    _, p = await th_open_post(s, ref)
    return {"resolved": {"ref": ref, "author": p["author"], "caption": p["caption"], "when": p["when"], "text": text,
                         "vault": _vault_warning(s, text)}}


async def th_reply(s: Services, a: dict) -> Result:
    r = a.get("resolved")
    if not isinstance(r, dict):
        raise ToolError("internal: the post wasn't read first")
    allowed(s, TH)
    _, p = await th_open_post(s, r["ref"])
    if not same_post(r, p):
        raise ToolError("that thread isn't the one the owner approved any more; nothing was replied")
    layout = await put_text(s, TH, "permalink_inline_composer", r["text"])
    field = first(nodes(layout, TH), "permalink_inline_composer")
    posts = [n for n in nodes(layout, TH) if label(n) == "Post" and field is not None and n["b"][1] >= field["b"][1] - 400]
    if len(posts) != 1:
        await clear_text(s, TH, "permalink_inline_composer")
        raise ToolError("Threads' Post button for the reply isn't there; nothing was replied")
    await press(s, TH, layout, posts[0])
    try:
        await wait_for(s, TH, left("permalink_inline_composer", r["text"]), "the reply sent", 15)
    except ToolError:
        return "Pressed Post on Threads, but the reply is still in the field: look at Ampi's phone before trying again."
    return f"Replied to @{r['author']}'s thread on Threads, from the app on Ampi's phone."


async def describe_th_reply(s: Services, a: dict) -> str:
    r = a.get("resolved") or {}
    lines = [f"Reply PUBLICLY on Threads as you (the app on Ampi's phone) to @{clean(r.get('author', ''), 40)}'s thread "
             f"“{clean(r.get('caption', ''), 100)}” ({clean(r.get('when', ''), 20)}), {len(r.get('text', ''))} characters, "
             "exactly:", exact_block(r.get("text", ""))]
    lines += [f"  {x}" for x in text_extras(r.get("text", ""))]
    if r.get("vault"):
        lines.append("  ⚠ the text contains something stored in your personal info (or a card-like number)")
    lines.append("Right before, Ampi opens the thread again: if it isn't this one, nothing is replied.")
    return "\n".join(lines)


# --- the gate -------------------------------------------------------------------------------------------------------------


def check(s: Services, ops: list[dict], origin: str) -> None:
    """Before anything is asked of the phone (server.run; who may ask is ops_social_session.check_origin's)."""
    mine = [o for o in ops if o["op"] in ALL_OPS]
    if not mine:
        return
    if len(ops) > 1:
        raise ToolError("one Instagram/Threads app action per request (each one moves the app on Ampi's phone)")
    dev.side(s)
    allowed(s, IG if mine[0]["op"].startswith("igapp.") else TH)


OPS.update({
    "igapp.feed": Op("igapp.feed", False, ig_feed), "igapp.profile": Op("igapp.profile", False, ig_profile),
    "igapp.post": Op("igapp.post", False, ig_post), "igapp.search": Op("igapp.search", False, ig_search),
    "igapp.inbox": Op("igapp.inbox", False, ig_inbox), "igapp.dm": Op("igapp.dm", False, ig_dm),
    "igapp.like": Op("igapp.like", False, ig_like_op), "igapp.unlike": Op("igapp.unlike", False, ig_unlike_op),
    "igapp.follow": Op("igapp.follow", False, ig_follow_op), "igapp.unfollow": Op("igapp.unfollow", False, ig_unfollow_op),
    "igapp.comment": Op("igapp.comment", True, ig_comment, describe_ig_comment, "COMMENT on Instagram"),
    "igapp.send": Op("igapp.send", True, ig_send, describe_ig_send, "SEND Instagram DM"),
    "thapp.feed": Op("thapp.feed", False, th_feed), "thapp.profile": Op("thapp.profile", False, th_profile),
    "thapp.post": Op("thapp.post", False, th_post), "thapp.search": Op("thapp.search", False, th_search),
    "thapp.like": Op("thapp.like", False, th_like_op), "thapp.unlike": Op("thapp.unlike", False, th_unlike_op),
    "thapp.follow": Op("thapp.follow", False, th_follow_op), "thapp.unfollow": Op("thapp.unfollow", False, th_unfollow_op),
    "thapp.publish": Op("thapp.publish", True, th_publish, describe_th_publish, "POST on Threads"),
    "thapp.reply": Op("thapp.reply", True, th_reply, describe_th_reply, "REPLY on Threads"),
})
dev.TURN_OPS.update(ALL_OPS)
PRE_RESOLVE.update({"igapp.comment": ig_resolve_comment, "igapp.send": ig_resolve_send,
                    "thapp.publish": th_resolve_publish, "thapp.reply": th_resolve_reply})
