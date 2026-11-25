"""Connecting the accounts the adapters use (`signin connect NAME`; docs/CONNECT.md; registered into ops.OPS).

An adapter declares how its account is connected (a Setup); the rest is the same for all. Now there is one way: the link a
site emails to sign in. The site's own sign-in page opens in the Ampi app on the owner's phone, with the email filled in: if it
checks for bots, the owner answers (nothing here does that part). Then this service takes the link from the owner's Gmail, once, within minutes, and only from a mail
that really came from that site. Ampi never gets the link or the login: it names the adapter, the owner approves, and the
outcome goes to the owner.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any
from urllib.parse import unquote, urlsplit

from . import ops as _ops
from . import ops_phone
from .gmail import _walk, recipients, sender_address
from .meta import redact, register_secret
from .ops import FIELDS, OPS, PRE_RESOLVE, Op, Result, Services, need
from .todoist import ToolError
from .wolt import WoltBlocked

log = logging.getLogger(__name__)

APPROVAL_TTL = 24 * 3600  # (what happens then is in the request, and approved at that moment)
RENEW_EVERY, RENEW_AGE = 6 * 3600, 7 * 86400
WAIT, EVERY = 600, 5  # seconds for the mail to come; between two looks
URL_RE = re.compile(r"https://[^\s\"'<>()]{1,3000}")


@dataclass(frozen=True)
class EmailLink:
    domain: str                # the mail's sender (or a name below it), vouched for by Gmail's DMARC check
    host: str                  # where the link leads
    path: re.Pattern           # (the whole path)
    param: str                 # the part of the link that signs in
    value: re.Pattern
    wrapper: tuple[re.Pattern, str] | None = None  # a page of that host that is given the link (path, parameter)


@dataclass(frozen=True)
class Setup:
    name: str
    title: str
    access: str                # what Ampi can do with it, for the owner
    page: str                  # the site's own sign-in page
    link: EmailLink
    connected: Callable[[Services], bool]
    redeem: Callable[[Services, str], Awaitable[None]]  # turns the link's value into a kept login
    renew: Callable[[Services], Awaitable[None]]        # when it wasn't used for a while (RENEW_AGE)
    test: Callable[[Services], Awaitable[None]]         # one harmless read that needs the login
    disconnect: Callable[[Services], Awaitable[str]]    # signs out there and forgets it here; what to tell the owner
    state: Callable[[Services], str] = lambda s: "connected"


SETUPS: dict[str, Setup] = {}


def setup(v: Any) -> str:
    if not isinstance(v, str) or v not in SETUPS:
        raise ToolError(f"accounts that can be connected here: {', '.join(sorted(SETUPS)) or 'none'}")
    return v


FIELDS["account"] = setup


# --- the mail ------------------------------------------------------------------------------------


def below(host: str, domain: str) -> bool:
    return host == domain or host.endswith("." + domain)


def _plain(address: str) -> str:
    """Gmail's own addresses: dots and +tags make no difference."""
    user, _, host = address.lower().rpartition("@")
    if host in ("gmail.com", "googlemail.com"):
        return user.split("+", 1)[0].replace(".", "") + "@gmail.com"
    return f"{user}@{host}"


def _values(msg: dict, name: str) -> list[str]:
    return [str(h.get("value")) for h in (msg.get("payload") or {}).get("headers") or [] if str(h.get("name", "")).lower() == name]


def vouched(msg: dict, domain: str) -> bool:
    """Gmail itself says the mail is from that domain (the first such header; a sender's own ones are below it)."""
    senders, results = _values(msg, "from"), _values(msg, "authentication-results")
    if len(senders) != 1 or not results or not below(sender_address(senders[0]).rpartition("@")[2].lower(), domain):
        return False
    # Parts of it are the sender's words (smtp.mailfrom): nothing quoted, and nothing that could be a second verdict.
    said = re.sub(r'header\.b="[a-z0-9+/=]{0,64}"', "", " ".join(results[0].lower().split()))  # (a piece of a signature, which Gmail quotes)
    if any(c in said for c in '"\\') or said.count("dmarc") != 1 or said.count("header.from") != 1:
        return False
    parts = [x.strip() for x in re.sub(r"\([^()]*\)", " ", said).split(";")]
    if parts[0] != "mx.google.com" or any(c in "".join(parts) for c in "()"):
        return False
    for x in parts[1:]:
        m = re.fullmatch(r"dmarc=pass header\.from=([a-z0-9.-]+)", " ".join(x.split()))
        if m and below(m[1], domain):
            return True
    return False


def sent_to(msg: dict, address: str) -> bool:
    """To the owner and nobody else: somebody else's sign-in mail, sent on to the owner as it is, isn't for them."""
    to = [x.strip() for x in recipients(", ".join(_values(msg, "to")))]
    return len(_values(msg, "to")) == 1 and len(to) == 1 and bool(address) and _plain(to[0]) == _plain(address)


class _Hrefs(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.found: list[str] = []

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag == "a":
            self.found += [v.strip() for k, v in attrs if k == "href" and v]


def links(msg: dict) -> list[str]:
    """Those of the HTML; of the plain text only when there are none."""
    plain: list[str] = []
    htmls: list[str] = []
    _walk(msg.get("payload") or {}, plain, htmls)
    reader = _Hrefs()
    try:
        reader.feed("\n".join(htmls)[:300_000])
        reader.close()
    except Exception:  # malformed HTML: what was found until then
        pass
    return (reader.found or [u.rstrip(".,;:!?]}") for u in URL_RE.findall("\n".join(plain)[:100_000])])[:500]


def link_value(msg: dict, link: EmailLink) -> tuple[str, set[str]]:
    """The value of the one sign-in link in the mail ("" = none, or several), and which hosts its links lead to."""
    values, hosts = set(), set()
    for url in links(msg):
        try:
            u = urlsplit(url)
            if u.hostname:
                hosts.add(u.hostname)
            if link.wrapper and u.scheme == "https" and u.netloc == link.host and link.wrapper[0].fullmatch(u.path):
                inner = [unquote(v) for k, _, v in (x.partition("=") for x in u.query.split("&")) if k == link.wrapper[1]]
                u = urlsplit(inner[0] if len(inner) == 1 else "")
            if u.scheme != "https" or u.hostname != link.host or u.port not in (None, 443) or u.username is not None \
                    or not link.path.fullmatch(u.path):
                continue
            pairs = [x.partition("=") for x in u.query.split("&")]
        except ValueError:
            continue
        values |= {unquote(v) for k, _, v in pairs if k == link.param and link.value.fullmatch(unquote(v))}
    return (values.pop() if len(values) == 1 else ""), hosts


def shown(hosts: set[str]) -> str:
    """Host names for a message: the sender's words, so short, plain and not to be tapped."""
    ok = sorted(h for h in hosts if len(h) <= 80 and re.fullmatch(r"[a-z0-9-]+(\.[a-z0-9-]+)+", h))[:4]
    return ", ".join("[.]".join(x if len(x) <= 20 else "…" for x in h.split(".")) for h in ok) or "nowhere"


async def keep_renewed(s: Services, sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None:
    """Logins nobody used for a while are renewed, so that they don't run out."""
    while True:
        await sleep(RENEW_EVERY)
        for su in SETUPS.values():
            try:
                if su.connected(s) and not s.connector.waiting:
                    await su.renew(s)
            except ToolError as e:
                log.info("renewing %s: %s", su.name, redact(e))
            except Exception:
                log.exception("renewing %s failed", su.name)


class Connector:
    """Waits for one mail at a time. `tell`: a message to the owner. `allowed`: raises when the owner switched it off meanwhile."""

    def __init__(self, tell: Callable[[str], None], sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 clock: Callable[[], float] = time.time):
        self.tell, self.sleep, self.clock = tell, sleep, clock
        self.allowed: Callable[[int], None] = lambda approval: None
        self.asked: Callable[[int], float] = lambda approval: clock()  # when it was asked for: a mail from then on counts
        self.waiting = ""      # the account being connected or disconnected
        self.settled = False   # past the waiting: it can't be cancelled any more
        self.task: asyncio.Task | None = None
        self.attempt = 0  # the approval of what waits now
        self.phone: asyncio.Task | None = None  # asking the phone to open its page

    def start(self, s: Services, su: Setup, approval: int) -> None:
        self.claim(su)
        self.attempt = approval
        self.task = asyncio.create_task(self._run(s, su, approval))
        self.task.add_done_callback(self._ended)  # (one that is cancelled before it ran at all, too)

    def claim(self, su: Setup) -> None:
        if self.waiting:
            raise ToolError(f"{SETUPS[self.waiting].title} is being connected or disconnected right now; wait for that first")
        self.waiting, self.settled, self.task, self.phone = su.name, False, None, None

    def cancel(self) -> bool:
        if not self.waiting or self.settled or self.task is None or self.task.done():
            return False
        self.task.cancel()
        return True

    def _ended(self, task: asyncio.Task) -> None:
        if self.task is task:
            self.waiting, self.attempt = "", 0

    async def _run(self, s: Services, su: Setup, approval: int) -> None:
        said = f"❌ {su.title} isn't connected: the waiting was stopped. Nothing was changed."
        try:
            said = await self._connect(s, su, approval)
        except ToolError as e:
            said = f"❌ {su.title} isn't connected: {e}"
        except asyncio.CancelledError:
            if self.settled:
                said = f"⚠️ {su.title}: stopped while signing in; ask me for the connections to see whether it worked."
        except Exception:
            log.exception("connecting %s failed", su.name)
            said = f"❌ {su.title} isn't connected: something went wrong (see the service's log)."
        finally:
            self.waiting, self.attempt = "", 0
            phone, self.phone = self.phone, None
        self.tell(redact(said))
        if phone is not None:
            try:
                await asyncio.wait([phone])  # (the end must not get there first)
                await ops_phone.ask(s, "connect.end", {"account": su.name, "id": approval})
            except ToolError:
                pass  # (it closes by itself when the time is over)

    async def _connect(self, s: Services, su: Setup, approval: int) -> str:
        start = self.clock()
        since = min(start, max(self.asked(approval), start - WAIT))
        seen: set[str] = set()
        odd, trouble, owner = "", "", ""
        while self.clock() < start + WAIT:
            self.allowed(approval)
            msgs = []
            try:
                owner = owner or await s.gmail.address()
                for mid in await s.gmail.search_ids(f"from:{su.link.domain} after:{int(since) - 1} in:anywhere", 10):
                    if mid not in seen:
                        msgs.append(await s.gmail.message(mid))
                        seen.add(mid)
                trouble = ""
            except ToolError as e:  # (Gmail, for the moment)
                trouble = str(e)
            for msg in msgs:  # the newest first
                if int(msg.get("internalDate") or 0) < int(since) * 1000:
                    continue
                if not vouched(msg, su.link.domain):
                    odd = "a mail came that isn't proven to be from them"
                    continue
                if not sent_to(msg, owner):
                    odd = "a mail came that wasn't sent to your Gmail address alone"
                    continue
                value, hosts = await asyncio.to_thread(link_value, msg, su.link)
                if not value:
                    odd = f"a mail came without the link I know; its links lead to {shown(hosts)}"
                    continue
                self.allowed(approval)
                self.settled = True
                register_secret(value)
                await su.redeem(s, value)
                log.info("connected %s", su.name)
                try:
                    await su.test(s)
                except Exception as e:
                    return f"⚠️ {su.title}: signed in, but a first look failed ({e if isinstance(e, ToolError) else type(e).__name__})."
                return f"✅ {su.title} is connected ({owner})."
            await self.sleep(EVERY)
        raise ToolError("no sign-in email came in 10 minutes" + (f" ({odd or trouble})" if odd or trouble else "") + ". Nothing was changed.")


# --- operations ----------------------------------------------------------------------------------


def connector(s: Services) -> Connector:
    if s.connector is None:
        raise ToolError("connecting accounts isn't set up")
    return s.connector


async def _prepare(s: Services, a: dict) -> dict:
    need(a, "account")
    connector(s)
    if not s.gmail.auth.configured():
        raise ToolError("the sign-in link comes by email: the owner's Gmail has to be connected first")
    return a


async def _describe(s: Services, a: dict) -> str:
    su = SETUPS[a["account"]]
    again = " It is connected already: the login kept now is replaced (at the site, the old one isn't ended)." if su.connected(s) else ""
    return (f"Connect your {su.title} account.{again}\n  For it: {su.access}\n  After you approve, a sign-in link "
            f"{su.link.domain} emails you from now on (until 10 minutes after) is taken from your Gmail and used for this (don't open it yourself).")


async def co_connect(s: Services, a: dict) -> Result:
    name, = need(a, "account")
    if not a.get("approval_id"):  # (never without the owner's answer)
        raise ToolError("connecting an account needs the owner's approval")
    su = SETUPS[name]
    c = connector(s)
    number = int(a["approval_id"])
    c.start(s, su, number)
    rest = f"Don't open the link in the email: I take it from there and tell you here when {su.title} is connected."
    why = ""
    try:
        email = await s.gmail.address()
        if c.attempt != number:
            return "It was stopped meanwhile."
        c.phone = phone = asyncio.create_task(ops_phone.ask(s, "connect", {"account": name, "email": email, "id": number, "wait": WAIT - 20}))
        phone.add_done_callback(lambda t: t.cancelled() or t.exception())  # (seen, whoever waits for it)
        await asyncio.shield(phone)
        return (f"Look at your phone: the notification from Ampi opens {su.title}'s sign-in page, with your email filled in. If it asks "
                f"whether you are a person, answer there. {rest}")
    except ToolError as e:
        why = "no answer from it" if str(e).startswith(ops_phone.UNKNOWN[:20]) else str(e)
    except Exception as e:
        log.exception("asking the phone failed")
        why = type(e).__name__
    return (f"The page couldn't be opened on your phone ({why}). Within 10 minutes: open {su.page} in any browser, enter your email and "
            f"continue. {rest}")


async def co_list(s: Services, a: dict) -> Result:
    c = connector(s)
    return "\n".join(f"{su.name}: {su.title}, " + ("waiting for the sign-in email" if c.waiting == su.name else
                                                   su.state(s) if su.connected(s) else "not connected") for su in SETUPS.values())


async def co_disconnect(s: Services, a: dict) -> Result:
    name, = need(a, "account")
    su = SETUPS[name]
    c = connector(s)
    if c.waiting == name and c.cancel():
        return f"Stopped waiting for {su.title}'s sign-in email."
    c.claim(su)
    try:
        return await su.disconnect(s) if su.connected(s) else f"{su.title} isn't connected."
    finally:
        c.waiting = ""


OPS["signin.connect"] = Op("signin.connect", True, co_connect, _describe, "CONNECT ACCOUNT")
OPS["signin.connections"] = Op("signin.connections", False, co_list)
OPS["signin.disconnect"] = Op("signin.disconnect", False, co_disconnect)
PRE_RESOLVE["signin.connect"] = _prepare
_ops.ALWAYS_CRITICAL = _ops.ALWAYS_CRITICAL | {"signin.connect"}
BROWSERLESS = frozenset({"signin.connect", "signin.connections", "signin.disconnect"})


# --- Wolt ----------------------------------------------------------------------------------------


def _wolt(s: Services) -> Any:
    if s.wolt_client is None or s.wolt_client.auth is None:
        raise ToolError("Wolt isn't set up")
    return s.wolt_client


async def _wolt_redeem(s: Services, value: str) -> None:
    w = _wolt(s)
    w.limiter.check()
    try:
        await w.auth.redeem(value)
    except WoltBlocked:
        w.limiter.block()
        raise


async def _wolt_renew(s: Services) -> None:
    w = _wolt(s)
    if not w.auth.dead and w.auth.age() > RENEW_AGE:
        w.limiter.check()
        await w.auth.token()


async def _wolt_test(s: Services) -> None:
    await _wolt(s).basket_count()


async def _wolt_out(s: Services) -> str:
    return "Wolt is disconnected." + ("" if await _wolt(s).auth.sign_out() else
                                      " Wolt didn't confirm the sign-out, though: to be sure, sign out of all devices in Wolt's settings.")


SETUPS["wolt"] = Setup(
    "wolt", "Wolt", "seeing your orders and filling a basket; it never orders or pays.", "https://wolt.com/en/login",
    EmailLink("wolt.com", "wolt.com", re.compile(r"/(?:[a-z]{2}(?:-[a-z]{2})?/)?me/magic_login/?", re.I), "token", re.compile(r"[\x21-\x7e]{8,2048}"),
              (re.compile(r"/email-login/?"), "fallback_url")),
    lambda s: bool(s.wolt_client and s.wolt_client.connected), _wolt_redeem, _wolt_renew, _wolt_test, _wolt_out,
    lambda s: "connected, but the site doesn't accept the login any more: connect it again" if s.wolt_client.auth.dead else "connected")
