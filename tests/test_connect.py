"""Connecting an adapter's account through the sign-in link its site emails (ops_connect). No adapter uses it now
(Wolt works through its app on Ampi's phone), so these tests declare their own: "acme", whose site acme.example
emails a link to /me/magic_login?token=…"""

import asyncio
import base64
import re
import time

import pytest

from ampi_tools import client as cli
from ampi_tools import ops_connect as oc
from ampi_tools import watch_spec as ws
from ampi_tools.ops import Services, validate
from ampi_tools.todoist import ToolError

from test_ampi_tools import decide, pending, run, tools  # noqa: F401

DOMAIN = "acme.example"
LINK = f"https://{DOMAIN}/en/me/magic_login?token=TOKEN-1234567890&amp;ref=x"
GOOD = (f'mx.google.com; dkim=pass header.i=@{DOMAIN} header.s=s1 header.b="ab+/cd12"; spf=pass (google.com: domain of '
        f'b@em.{DOMAIN} designates 1.2.3.4 as permitted sender) smtp.mailfrom=b@em.{DOMAIN}; dmarc=pass (p=REJECT '
        f'sp=REJECT dis=NONE) header.from={DOMAIN}')


class Account:
    """The site's side: what a login link gives, and how it then behaves."""

    def __init__(self, refuse="", broken=False):
        self.login, self.refuse, self.broken = None, refuse, broken
        self.redeemed, self.renewed, self.signed_out = [], 0, 0

    async def redeem(self, s, value):
        self.redeemed.append(value)
        if self.refuse:
            raise ToolError(self.refuse)
        self.login = "L-" + value

    async def renew(self, s):
        self.renewed += 1

    async def test(self, s):
        if self.broken:
            raise ToolError("HTTP 500")

    async def disconnect(self, s):
        self.login = None
        self.signed_out += 1
        return "Acme is disconnected."


@pytest.fixture
def acme(monkeypatch):
    def make(**kw):
        a = Account(**kw)
        su = oc.Setup(
            name="acme", title="Acme", access="seeing your orders", page=f"https://{DOMAIN}/en/login",
            link=oc.EmailLink(DOMAIN, DOMAIN, re.compile(r"/(?:[a-z]{2}/)?me/magic_login"), "token",
                              re.compile(r"[A-Za-z0-9+_-]{10,200}"), (re.compile(r"/email-login"), "fallback_url")),
            connected=lambda s: a.login is not None, redeem=a.redeem, renew=a.renew, test=a.test,
            disconnect=a.disconnect)
        monkeypatch.setitem(oc.SETUPS, "acme", su)
        return a
    return make


def mail(body=f'<a href="{LINK}">Log in</a>', auth=(GOOD,), sender=f"Acme <info@{DOMAIN}>", at=None, more=(),
         to="Me <j.doe+w@gmail.com>"):
    return {"id": "m1", "internalDate": str(int((at or time.time()) * 1000) + 1000), "payload": {
        "mimeType": "text/html", "body": {"data": base64.urlsafe_b64encode(body.encode()).decode()},
        "headers": [{"name": "Authentication-Results", "value": a} for a in auth]
        + [{"name": "From", "value": sender}, {"name": "To", "value": to}, *more]}}


class FakeGmail:
    class auth:
        configured = staticmethod(lambda: True)

    def __init__(self, *rounds):
        self.rounds, self.read = list(rounds), []

    async def address(self):
        return "jdoe@gmail.com"

    async def search_ids(self, query, limit):
        assert query.startswith(f"from:{DOMAIN} after:")
        r = self.rounds.pop(0) if self.rounds else []
        if isinstance(r, Exception):
            raise r
        self.now = {f"m{id(m)}": m for m in r}
        return list(self.now)

    async def message(self, mid):
        self.read.append(mid)
        return self.now[mid]


def connect(gmail):
    said, now = [], [time.time()]

    async def sleep(s):
        now[0] += s

    async def main():
        s = Services(gmail_client=gmail)
        s.connector = oc.Connector(said.append, sleep, lambda: now[0])
        text = await oc.co_connect(s, {"account": "acme", "approval_id": 1})
        assert f"{DOMAIN}/en/login" in text and "couldn't be opened on your phone" in text
        await s.connector.task
        assert not s.connector.waiting
        return s

    s = asyncio.run(main())
    assert len(said) == 1
    return s, said[0]


def test_the_link_becomes_a_login(acme):
    a = acme()
    _, said = connect(FakeGmail([], ToolError("Gmail unreachable"), [mail()]))
    assert said == "✅ Acme is connected (jdoe@gmail.com)." and a.login == "L-TOKEN-1234567890"
    assert a.redeemed == ["TOKEN-1234567890"]


@pytest.mark.parametrize("kw", [
    {"auth": ()}, {"auth": (f"mx.google.com; dmarc=fail header.from={DOMAIN}",)},
    {"auth": ("mx.google.com; dmarc=none header.from=x.com", GOOD)},  # (the sender's own header below Gmail's)
    {"auth": (f"evil.example; dmarc=pass header.from={DOMAIN}",)},
    {"auth": (f"mx.google.com; spf=pass (dmarc=pass header.from={DOMAIN}; x) smtp.mailfrom=a@x.com",)},
    {"auth": ("mx.google.com; dmarc=pass header.from=notacme.example",)},
    {"auth": (f'mx.google.com; spf=pass smtp.mailfrom="x; dmarc=pass header.from={DOMAIN}; y"@evil.com; dmarc=fail '
              f'header.from={DOMAIN}',)},
    {"auth": (f"mx.google.com; spf=pass smtp.mailfrom=x;dmarc=pass header.from={DOMAIN};@evil.com; dmarc=fail (p=NONE) "
              f"header.from={DOMAIN}",)},
    {"to": "attacker@evil.com"}, {"to": "jdoe@gmail.com, attacker@evil.com"}, {"to": ""},
    {"more": ({"name": "To", "value": "b@evil.com"},)},
    {"sender": f"{DOMAIN} <a@evil.com>"}, {"sender": f"a@{DOMAIN}.evil.com"},
    {"more": ({"name": "From", "value": "b@evil.com"},)}, {"at": 1000},
    {"body": f'<a href="https://{DOMAIN}.evil.com/en/me/magic_login?token=TOKEN-1234567890">x</a>'},
    {"body": f'<a href="http://{DOMAIN}/en/me/magic_login?token=TOKEN-1234567890">x</a>'},
    {"body": f'<a href="https://a@{DOMAIN}/en/me/magic_login?token=TOKEN-1234567890">x</a>'},
    {"body": f'<a href="https://click.{DOMAIN}/x?token=TOKEN-1234567890">x</a>'},
    {"body": f'<a href="https://{DOMAIN}/email-login?fallback_url=https%3A%2F%2Fevil.com%2Fme%2Fmagic_login%3Ftoken%3DTOKEN-1234567890">x</a>'},
    {"body": f'<a href="https://{DOMAIN}/other?fallback_url=https%3A%2F%2F{DOMAIN}%2Fme%2Fmagic_login%3Ftoken%3DTOKEN-1234567890">x</a>'},
    {"body": f'<a href="https://evil.com/email-login?fallback_url=https%3A%2F%2F{DOMAIN}%2Fme%2Fmagic_login%3Ftoken%3DTOKEN-1234567890">x</a>'},
    {"body": f'<a href="{LINK}">x</a><a href="https://{DOMAIN}/me/magic_login?token=OTHER-1234567890">y</a>'},
])
def test_any_other_mail_is_not_used(acme, kw):
    a = acme()
    _, said = connect(FakeGmail([mail(**kw)]))
    assert not a.redeemed and a.login is None and "no sign-in email" in said and "TOKEN" not in said


def test_where_unknown_links_lead_is_said(acme):
    acme()
    _, said = connect(FakeGmail([mail(body=f'<a href="https://click.{DOMAIN}/x?t=SECRETSECRET">x</a>')]))
    assert "click[.]acme[.]example" in said and "SECRET" not in said


def test_a_refusal_is_final(acme):
    a = acme(refuse="the site didn't accept the link")
    _, said = connect(FakeGmail([mail()], [mail()]))
    assert "didn't accept the link" in said and said.startswith("❌") and len(a.redeemed) == 1 and a.login is None


def test_signed_in_but_unusable_is_said(acme):
    acme(broken=True)
    _, said = connect(FakeGmail([mail()]))
    assert said.startswith("⚠️") and "a first look failed (HTTP 500)" in said


def test_disconnecting_forgets_it(acme):
    a = acme()
    s, _ = connect(FakeGmail([mail()]))
    assert run(oc.co_disconnect(s, {"account": "acme"})) == "Acme is disconnected."
    assert a.login is None and a.signed_out == 1
    assert run(oc.co_disconnect(s, {"account": "acme"})) == "Acme isn't connected."


def test_only_the_owners_chat_and_only_after_approval(tools, acme):  # noqa: F811
    acme()
    daemon, _, _ = tools()
    s = daemon.services
    s.gmail_client = FakeGmail()
    started = []
    s.connector = oc.Connector(lambda t: None)
    s.connector.start = lambda s_, su, n: (started.append(su.name), setattr(s.connector, "attempt", n))
    req = {"cmd": "run", "ops": [{"op": "signin.connect", "args": {"account": "acme"}}]}
    assert "own chat" in run(daemon.handle(req, 99))["error"]
    resp = run(daemon.handle(req, 1))
    assert "already waiting" in run(daemon.handle(req, 1))["error"]
    assert "approval" in resp and "seeing your orders" in resp["text"] and not started
    out = decide(daemon, pending(daemon)[0])
    assert out["status"] == "done" and "Don't open the link" in out["text"] and f"{DOMAIN}/en/login" in out["text"]
    assert started == ["acme"]
    assert "acme: Acme, not connected" in run(daemon.handle({"cmd": "run", "ops": [
        {"op": "signin.connections", "args": {}}]}, 1))["text"]
    for bad in ("gmail", "wolt", "../x", 1):
        with pytest.raises(ToolError, match="can be connected"):
            validate([{"op": "signin.connect", "args": {"account": bad}}])
    with pytest.raises(ToolError):
        validate([{"op": "signin.connect", "args": {"account": "acme", "approval_id": 1}}])
    assert oc.BROWSERLESS <= ws.NOT_FOR_WATCHERS
    with pytest.raises(ToolError, match="approval"):
        run(oc.co_connect(s, {"account": "acme"}))


def test_nothing_can_be_connected_now():
    with pytest.raises(ToolError, match="can be connected here: none"):
        validate([{"op": "signin.connect", "args": {"account": "wolt"}}])


def test_the_command():
    p = cli.signin_parser()
    assert cli.signin_ops(p.parse_args(["connect", "acme"])) == [{"op": "signin.connect", "args": {"account": "acme"}}]
    assert cli.signin_ops(p.parse_args(["connections"])) == [{"op": "signin.connections", "args": {}}]


def test_links_as_mails_write_them(acme):
    acme()

    def value(body, mime="text/html"):
        m = mail(body)
        m["payload"]["mimeType"] = mime
        return oc.link_value(m, oc.SETUPS["acme"].link)[0]
    assert value(f"Log in: https://{DOMAIN}/me/magic_login?token=TOKEN-1234567890.", "text/plain") == "TOKEN-1234567890"
    assert value(f'<a href="https://{DOMAIN}/en/me/magic_login?token=TOKEN+12%2B34567890">x</a>') == "TOKEN+12+34567890"
    assert oc.shown({"a" * 30 + ".click.acme.example", "‮evil.com", "x" * 300 + ".com"}) == \
        "…[.]click[.]acme[.]example"


def waiting(gmail, then):
    said = []

    async def main():
        s = Services(gmail_client=gmail)
        s.connector = oc.Connector(said.append, lambda t: asyncio.sleep(0.01))
        await oc.co_connect(s, {"account": "acme", "approval_id": 1})
        await asyncio.sleep(0.03)
        out = await then(s)
        await s.connector.task
        assert not s.connector.waiting
        return out

    return asyncio.run(main()), said


def test_waiting_can_be_stopped(acme):
    acme()
    out, said = waiting(FakeGmail(), lambda s: oc.co_disconnect(s, {"account": "acme"}))
    assert "Stopped waiting" in out and len(said) == 1 and "stopped" in said[0]


def test_switched_off_meanwhile(acme):
    a = acme()

    async def off(s):
        def refuse(n):
            raise ToolError("switched off")
        s.connector.allowed = refuse
        s.gmail_client.rounds = [[mail()]]
    _, said = waiting(FakeGmail(), off)
    assert "switched off" in said[0] and not a.redeemed


def test_gmail_or_signin_off_means_no_connecting(tools):  # noqa: F811
    daemon, _, _ = tools()
    for k in ("gmail.*", "signin.*"):
        daemon.permissions.db.execute("INSERT INTO settings VALUES ('chat', ?, 'off', 0)", (k,))
        assert daemon.permissions.mode("chat", "signin.connect") == "off"
        daemon.permissions.db.execute("DELETE FROM settings")


def test_still_allowed_reads_the_settings_again(tools, acme):  # noqa: F811
    acme()
    daemon, _, _ = tools()
    n = daemon.approvals.add([{"op": "signin.connect", "args": {"account": "acme"}}], "x", None, None,
                             meta={"scope": "chat", "origin": "private"})
    daemon.still_allowed(n)
    daemon.permissions.db.execute("INSERT INTO settings VALUES ('chat', 'signin.connect', 'off', 0)")
    with pytest.raises(ToolError):
        daemon.still_allowed(n)


def test_cancelled_before_it_ran(acme):
    acme()

    async def main():
        c = oc.Connector(lambda t: None)
        c.start(Services(gmail_client=FakeGmail()), oc.SETUPS["acme"], 1)
        assert c.cancel()
        await asyncio.sleep(0.01)
        assert not c.waiting and not c.cancel()
        c.claim(oc.SETUPS["acme"])
        assert not c.cancel()
    asyncio.run(main())


class Phone:
    def __init__(self, answer=None):
        self.asked, self.answer = [], answer or {"ok": True, "data": {}}

    async def call(self, req):
        self.asked.append((req["kind"], req["body"]))
        return {"ok": True, "answer": self.answer, "hello": {}}


@pytest.mark.parametrize("answer,ok", [(None, True), ({"ok": False, "error": "unknown_kind"}, False)])
def test_the_page_opens_on_the_phone(acme, answer, ok):
    acme()
    phone, said = Phone(answer), []

    async def main():
        s = Services(gmail_client=FakeGmail([], [mail()]), phone_client=phone)
        s.connector = oc.Connector(said.append, lambda t: asyncio.sleep(0.01))
        text = await oc.co_connect(s, {"account": "acme", "approval_id": 1})
        await s.connector.task
        return text

    text = asyncio.run(main())
    assert ("Look at your phone" in text) == ok and ("any browser" in text) != ok and said[0].startswith("✅")
    assert phone.asked[0] == ("connect", {"account": "acme", "email": "jdoe@gmail.com", "id": 1, "wait": oc.WAIT - 20})
    assert phone.asked[-1] == ("connect.end", {"account": "acme", "id": 1})


def test_connected_logins_are_renewed(acme):
    a = acme()
    s = Services()
    s.connector = oc.Connector(lambda t: None)
    rounds = []

    async def sleep(t):
        rounds.append(t)
        if len(rounds) == 1:
            return
        if len(rounds) == 2:
            a.login = "L-x"
            return
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        run(oc.keep_renewed(s, sleep))
    assert a.renewed == 1 and rounds[0] == oc.RENEW_EVERY  # (not while it wasn't connected)


def test_a_refused_login_is_asked_about(tools, acme):  # noqa: F811
    acme()
    daemon, _, _ = tools()
    s = daemon.services
    s.gmail_client = FakeGmail()
    s.connector = oc.Connector(lambda t: None)

    async def main():
        daemon.reconnect("acme", "Acme no longer accepts the login")
        await daemon._asking

    asyncio.run(main())
    (item,) = pending(daemon)
    assert "Connect your Acme account" in item["summary"] and "the tools service" in str(item)
    assert "in your chat" not in str(item)


def test_stopped_before_the_phone_was_asked(acme):
    acme()
    phone, said = Phone(), []

    class Slow(FakeGmail):
        async def address(self):
            await asyncio.sleep(0.05)
            return "jdoe@gmail.com"

    async def main():
        s = Services(gmail_client=Slow(), phone_client=phone)
        s.connector = oc.Connector(said.append, lambda t: asyncio.sleep(0.01))
        ask = asyncio.create_task(oc.co_connect(s, {"account": "acme", "approval_id": 1}))
        await asyncio.sleep(0.01)
        await oc.co_disconnect(s, {"account": "acme"})
        return await ask

    assert "stopped" in asyncio.run(main()) and not phone.asked and len(said) == 1


def test_one_at_a_time(acme):
    acme()

    async def second(s):
        with pytest.raises(ToolError, match="right now"):
            await oc.co_connect(s, {"account": "acme", "approval_id": 2})
        return await oc.co_disconnect(s, {"account": "acme"})
    assert "Stopped" in waiting(FakeGmail(), second)[0]


WRAPPED = (f'<a href="https://{DOMAIN}/email-login?login_link=acme-app%3A%2F%2Flogin%3Femail%3Dme%2540example.com%26token'
           f'%3DTOKEN-1234567890&amp;fallback_url=https%3A%2F%2F{DOMAIN}%2Fme%2Fmagic_login%3Femail%3Dme%2540example.com'
           '%26token%3DTOKEN-1234567890%26attribution%3Dx">Log in</a>')


def test_the_link_as_the_site_wraps_it(acme):
    a = acme()
    _, said = connect(FakeGmail([mail(WRAPPED)]))
    assert said.startswith("✅") and a.redeemed == ["TOKEN-1234567890"]


@pytest.mark.parametrize("ago,asked,ok", [(60, 120, True), (60, 30, False), (900, 1200, False)])
def test_a_mail_that_came_before_the_approval(acme, ago, asked, ok):
    a = acme()
    said, now = [], time.time()

    async def main():
        s = Services(gmail_client=FakeGmail([mail(at=now - ago)]))
        clock = [now]

        async def sleep(t):
            clock[0] += t
        s.connector = oc.Connector(said.append, sleep, lambda: clock[0])
        s.connector.asked = lambda n: now - asked
        await oc.co_connect(s, {"account": "acme", "approval_id": 1})
        await s.connector.task

    asyncio.run(main())
    assert said[0].startswith("✅") == ok and bool(a.redeemed) == ok
