import asyncio
import base64
import time

import httpx
import pytest

from ampi_tools import client as cli
from ampi_tools import ops_connect as oc
from ampi_tools import watch_spec as ws
from ampi_tools.ops import Services, validate
from ampi_tools.todoist import ToolError
from ampi_tools.wolt import Wolt

from test_ampi_tools import decide, pending, run, tools  # noqa: F401

LINK = "https://wolt.com/en/me/magic_login?token=TOKEN-1234567890&amp;ref=x"
GOOD = 'mx.google.com; dkim=pass header.i=@wolt.com header.s=s1 header.b="ab+/cd12"; spf=pass (google.com: domain of b@em.wolt.com designates 1.2.3.4 as permitted sender) smtp.mailfrom=b@em.wolt.com; dmarc=pass (p=REJECT sp=REJECT dis=NONE) header.from=wolt.com'


def mail(body=f'<a href="{LINK}">Log in</a>', auth=(GOOD,), sender="Wolt <info@wolt.com>", at=None, more=(), to="Me <j.doe+w@gmail.com>"):
    return {"id": "m1", "internalDate": str(int((at or time.time()) * 1000) + 1000), "payload": {
        "mimeType": "text/html", "body": {"data": base64.urlsafe_b64encode(body.encode()).decode()},
        "headers": [{"name": "Authentication-Results", "value": a} for a in auth] + [{"name": "From", "value": sender}, {"name": "To", "value": to}, *more]}}


class FakeGmail:
    class auth:
        configured = staticmethod(lambda: True)

    def __init__(self, *rounds):
        self.rounds, self.read = list(rounds), []

    async def address(self):
        return "jdoe@gmail.com"

    async def search_ids(self, query, limit):
        assert query.startswith("from:wolt.com after:")
        r = self.rounds.pop(0) if self.rounds else []
        if isinstance(r, Exception):
            raise r
        self.now = {f"m{id(m)}": m for m in r}
        return list(self.now)

    async def message(self, mid):
        self.read.append(mid)
        return self.now[mid]


class Site:
    def __init__(self, status=200, reply=None, count=200):
        self.status, self.reply, self.count, self.calls = status, reply, count, []

    def __call__(self, request):
        self.calls.append((request.url.path, request.content.decode()))
        if request.url.path == "/v1/wauth2/access_token":
            return httpx.Response(self.status, json=self.reply if self.reply is not None else
                                  {"access_token": "A" * 40, "refresh_token": "R" * 40, "expires_in": 1800})
        if request.url.path == "/v1/wauth2/logout":
            return httpx.Response(200, json={})
        return httpx.Response(self.count, json={"count": 0})


def connect(tmp_path, gmail, site, approve=True):
    said, now = [], [time.time()]

    async def sleep(s):
        now[0] += s

    async def main():
        s = Services(gmail_client=gmail, wolt_client=Wolt(httpx.AsyncClient(transport=httpx.MockTransport(site)), tmp_path))
        s.connector = oc.Connector(said.append, sleep, lambda: now[0])
        text = await oc.co_connect(s, {"account": "wolt", "approval_id": 1})
        assert "wolt.com/en/login" in text and "couldn't be opened on your phone" in text
        await s.connector.task
        assert not s.connector.waiting
        return s

    s = asyncio.run(main())
    assert len(said) == 1
    return s, said[0]


def exchanges(site):
    return [b for p, b in site.calls if p == "/v1/wauth2/access_token"]


def test_the_link_becomes_a_login(tmp_path):
    site = Site()
    s, said = connect(tmp_path, FakeGmail([], ToolError("Gmail unreachable"), [mail()]), site)
    assert said == "✅ Wolt is connected (jdoe@gmail.com)." and s.wolt_client.connected
    assert exchanges(site) == ["grant_type=email_login&token=TOKEN-1234567890&audience=wolt-com"]


@pytest.mark.parametrize("kw", [
    {"auth": ()}, {"auth": ("mx.google.com; dmarc=fail header.from=wolt.com",)},
    {"auth": ("mx.google.com; dmarc=none header.from=x.com", GOOD)},  # (the sender's own header below Gmail's)
    {"auth": ("evil.example; dmarc=pass header.from=wolt.com",)},
    {"auth": ("mx.google.com; spf=pass (dmarc=pass header.from=wolt.com; x) smtp.mailfrom=a@x.com",)},
    {"auth": ("mx.google.com; dmarc=pass header.from=notwolt.com",)},
    {"auth": ('mx.google.com; spf=pass smtp.mailfrom="x; dmarc=pass header.from=wolt.com; y"@evil.com; dmarc=fail header.from=wolt.com',)},
    {"auth": ("mx.google.com; spf=pass smtp.mailfrom=x;dmarc=pass header.from=wolt.com;@evil.com; dmarc=fail (p=NONE) header.from=wolt.com",)},
    {"to": "attacker@evil.com"}, {"to": "jdoe@gmail.com, attacker@evil.com"}, {"to": ""},
    {"more": ({"name": "To", "value": "b@evil.com"},)},
    {"sender": "wolt.com <a@evil.com>"}, {"sender": "a@wolt.com.evil.com"},
    {"more": ({"name": "From", "value": "b@evil.com"},)}, {"at": 1000},
    {"body": '<a href="https://wolt.com.evil.com/en/me/magic_login?token=TOKEN-1234567890">x</a>'},
    {"body": '<a href="http://wolt.com/en/me/magic_login?token=TOKEN-1234567890">x</a>'},
    {"body": '<a href="https://a@wolt.com/en/me/magic_login?token=TOKEN-1234567890">x</a>'},
    {"body": '<a href="https://click.wolt.com/x?token=TOKEN-1234567890">x</a>'},
    {"body": '<a href="https://wolt.com/email-login?fallback_url=https%3A%2F%2Fevil.com%2Fme%2Fmagic_login%3Ftoken%3DTOKEN-1234567890">x</a>'},
    {"body": '<a href="https://wolt.com/other?fallback_url=https%3A%2F%2Fwolt.com%2Fme%2Fmagic_login%3Ftoken%3DTOKEN-1234567890">x</a>'},
    {"body": '<a href="https://evil.com/email-login?fallback_url=https%3A%2F%2Fwolt.com%2Fme%2Fmagic_login%3Ftoken%3DTOKEN-1234567890">x</a>'},
    {"body": f'<a href="{LINK}">x</a><a href="https://wolt.com/me/magic_login?token=OTHER-1234567890">y</a>'},
])
def test_any_other_mail_is_not_used(tmp_path, kw):
    site = Site()
    s, said = connect(tmp_path, FakeGmail([mail(**kw)]), site)
    assert not site.calls and not s.wolt_client.connected and "no sign-in email" in said and "TOKEN" not in said


def test_where_unknown_links_lead_is_said(tmp_path):
    _, said = connect(tmp_path, FakeGmail([mail(body='<a href="https://click.wolt.com/x?t=SECRETSECRET">x</a>')]), Site())
    assert "click[.]wolt[.]com" in said and "SECRET" not in said


@pytest.mark.parametrize("site,why", [
    (Site(400, {"error": "invalid"}), "didn't accept the link"), (Site(400, {"error_code": 130, "access_confirmation_token": "x"}), "code from the phone"),
    (Site(400, {"message": "No valid hcaptcha token provided"}), "check for bots"), (Site(403, {}), "check for bots"),
    (Site(200, {"mfa": True}), "another step")])
def test_a_refusal_is_final(tmp_path, site, why):
    s, said = connect(tmp_path, FakeGmail([mail()], [mail()]), site)
    assert why in said and said.startswith("❌") and len(exchanges(site)) == 1 and not s.wolt_client.connected


def test_signed_in_but_unusable_is_said(tmp_path):
    _, said = connect(tmp_path, FakeGmail([mail()]), Site(count=500))
    assert said.startswith("⚠️")


def test_disconnecting_forgets_it(tmp_path):
    site = Site()
    s, _ = connect(tmp_path, FakeGmail([mail()]), site)
    assert run(oc.co_disconnect(s, {"account": "wolt"})) == "Wolt is disconnected."
    assert not s.wolt_client.connected and not (tmp_path / "wolt-token.json").exists() and site.calls[-1][0] == "/v1/wauth2/logout"
    assert run(oc.co_disconnect(s, {"account": "wolt"})) == "Wolt isn't connected."


def test_a_dead_login_is_told_once(tmp_path):
    site, said = Site(400, {}), []
    w = Wolt(httpx.AsyncClient(transport=httpx.MockTransport(site)), tmp_path)
    w.auth.save("R" * 40)
    w.auth.notify = said.append
    for _ in range(2):
        with pytest.raises(ToolError, match="signin connect wolt"):
            run(w.auth.token())
    assert len(said) == 1 and w.auth.dead and len(site.calls) == 1  # (not asked again)


def test_only_the_owners_chat_and_only_after_approval(tools, tmp_path):  # noqa: F811
    daemon, _, _ = tools()
    s = daemon.services
    s.gmail_client = FakeGmail()
    s.wolt_client = Wolt(httpx.AsyncClient(transport=httpx.MockTransport(Site())), tmp_path)
    started = []
    s.connector = oc.Connector(lambda t: None)
    s.connector.start = lambda s_, su, n: (started.append(su.name), setattr(s.connector, "attempt", n))
    req = {"cmd": "run", "ops": [{"op": "signin.connect", "args": {"account": "wolt"}}]}
    assert "own chat" in run(daemon.handle(req, 99))["error"]
    resp = run(daemon.handle(req, 1))
    assert "already waiting" in run(daemon.handle(req, 1))["error"]
    assert "approval" in resp and "seeing your orders" in resp["text"] and not started
    out = decide(daemon, pending(daemon)[0])
    assert out["status"] == "done" and "Don't open the link" in out["text"] and "wolt.com/en/login" in out["text"] and started == ["wolt"]
    assert "wolt: Wolt, not connected" in run(daemon.handle({"cmd": "run", "ops": [{"op": "signin.connections", "args": {}}]}, 1))["text"]
    for bad in ("gmail", "../x", 1):
        with pytest.raises(ToolError, match="can be connected"):
            validate([{"op": "signin.connect", "args": {"account": bad}}])
    with pytest.raises(ToolError):
        validate([{"op": "signin.connect", "args": {"account": "wolt", "approval_id": 1}}])
    assert oc.BROWSERLESS <= ws.NOT_FOR_WATCHERS
    with pytest.raises(ToolError, match="approval"):
        run(oc.co_connect(s, {"account": "wolt"}))


def test_the_command():
    p = cli.signin_parser()
    assert cli.signin_ops(p.parse_args(["connect", "wolt"])) == [{"op": "signin.connect", "args": {"account": "wolt"}}]
    assert cli.signin_ops(p.parse_args(["connections"])) == [{"op": "signin.connections", "args": {}}]


def test_links_as_mails_write_them():
    def value(body, mime="text/html"):
        m = mail(body)
        m["payload"]["mimeType"] = mime
        return oc.link_value(m, oc.SETUPS["wolt"].link)[0]
    assert value("Log in: https://wolt.com/me/magic_login?token=TOKEN-1234567890.", "text/plain") == "TOKEN-1234567890"
    assert value('<a href="https://wolt.com/en/me/magic_login?token=TOKEN+12%2B34567890">x</a>') == "TOKEN+12+34567890"
    assert oc.shown({"a" * 30 + ".click.wolt.com", "\u202eevil.com", "x" * 300 + ".com"}) == "…[.]click[.]wolt[.]com"


def waiting(tmp_path, gmail, then, site=None):
    said = []

    async def main():
        s = Services(gmail_client=gmail, wolt_client=Wolt(httpx.AsyncClient(transport=httpx.MockTransport(site or Site())), tmp_path))
        s.connector = oc.Connector(said.append, lambda t: asyncio.sleep(0.01))
        await oc.co_connect(s, {"account": "wolt", "approval_id": 1})
        await asyncio.sleep(0.03)
        out = await then(s)
        await s.connector.task
        assert not s.connector.waiting
        return out

    return asyncio.run(main()), said


def test_waiting_can_be_stopped(tmp_path):
    out, said = waiting(tmp_path, FakeGmail(), lambda s: oc.co_disconnect(s, {"account": "wolt"}))
    assert "Stopped waiting" in out and len(said) == 1 and "stopped" in said[0]


def test_switched_off_meanwhile(tmp_path):
    site = Site()

    async def off(s):
        def refuse(n):
            raise ToolError("switched off")
        s.connector.allowed = refuse
        s.gmail_client.rounds = [[mail()]]
    _, said = waiting(tmp_path, FakeGmail(), off, site)
    assert "switched off" in said[0] and not site.calls


def test_a_block_pauses_wolt(tmp_path):
    s, _ = connect(tmp_path, FakeGmail([mail()]), Site(403, {}))
    with pytest.raises(ToolError, match="paused"):
        s.wolt_client.limiter.check()


def test_gmail_or_wolt_off_means_no_connecting(tools):  # noqa: F811
    daemon, _, _ = tools()
    for k in ("gmail.*", "wolt.*", "signin.*"):
        daemon.permissions.db.execute("INSERT INTO settings VALUES ('chat', ?, 'off', 0)", (k,))
        assert daemon.permissions.mode("chat", "signin.connect") == "off"
        daemon.permissions.db.execute("DELETE FROM settings")


def test_still_allowed_reads_the_settings_again(tools):  # noqa: F811
    daemon, _, _ = tools()
    n = daemon.approvals.add([{"op": "signin.connect", "args": {"account": "wolt"}}], "x", None, None, meta={"scope": "chat", "origin": "private"})
    daemon.still_allowed(n)
    daemon.permissions.db.execute("INSERT INTO settings VALUES ('chat', 'signin.connect', 'off', 0)")
    with pytest.raises(ToolError):
        daemon.still_allowed(n)


def test_cancelled_before_it_ran(tmp_path):
    async def main():
        c = oc.Connector(lambda t: None)
        c.start(Services(gmail_client=FakeGmail()), oc.SETUPS["wolt"], 1)
        assert c.cancel()
        await asyncio.sleep(0.01)
        assert not c.waiting and not c.cancel()
        c.claim(oc.SETUPS["wolt"])
        assert not c.cancel()
    asyncio.run(main())


class Phone:
    def __init__(self, answer=None):
        self.asked, self.answer = [], answer or {"ok": True, "data": {}}

    async def call(self, req):
        self.asked.append((req["kind"], req["body"]))
        return {"ok": True, "answer": self.answer, "hello": {}}


@pytest.mark.parametrize("answer,ok", [(None, True), ({"ok": False, "error": "unknown_kind"}, False)])
def test_the_page_opens_on_the_phone(tmp_path, answer, ok):
    phone, said = Phone(answer), []

    async def main():
        s = Services(gmail_client=FakeGmail([], [mail()]), phone_client=phone,
                     wolt_client=Wolt(httpx.AsyncClient(transport=httpx.MockTransport(Site())), tmp_path))
        s.connector = oc.Connector(said.append, lambda t: asyncio.sleep(0.01))
        text = await oc.co_connect(s, {"account": "wolt", "approval_id": 1})
        await s.connector.task
        return text

    text = asyncio.run(main())
    assert ("Look at your phone" in text) == ok and ("any browser" in text) != ok and said[0].startswith("✅")
    assert phone.asked[0] == ("connect", {"account": "wolt", "email": "jdoe@gmail.com", "id": 1, "wait": oc.WAIT - 20})
    assert phone.asked[-1] == ("connect.end", {"account": "wolt", "id": 1})


def test_renewed_when_unused(tmp_path):
    site = Site()
    w = Wolt(httpx.AsyncClient(transport=httpx.MockTransport(site)), tmp_path)
    s = Services(wolt_client=w)
    w.auth.save("R" * 40)
    run(oc._wolt_renew(s))
    assert not site.calls
    f = tmp_path / "wolt-token.json"
    f.write_text('{"refresh_token": "' + "R" * 40 + '", "saved": 1000}')
    run(oc._wolt_renew(s))
    assert len(site.calls) == 1 and w.auth.age() < 60


def test_a_refused_login_is_asked_about(tools, tmp_path):  # noqa: F811
    daemon, _, _ = tools()
    s = daemon.services
    s.gmail_client = FakeGmail()
    s.wolt_client = Wolt(httpx.AsyncClient(transport=httpx.MockTransport(Site(400, {}))), tmp_path)
    s.connector = oc.Connector(lambda t: None)
    s.wolt_client.auth.save("R" * 40)
    s.wolt_client.auth.notify = lambda text: daemon.reconnect("wolt", text)

    async def main():
        with pytest.raises(ToolError):
            await s.wolt_client.auth.token()
        await daemon._asking

    asyncio.run(main())
    (item,) = pending(daemon)
    assert "Connect your Wolt account" in item["summary"] and "the tools service" in str(item) and "in your chat" not in str(item)
    assert "doesn't accept" in run(oc.co_list(s, {}))


def test_stopped_before_the_phone_was_asked(tmp_path):
    phone, said = Phone(), []

    class Slow(FakeGmail):
        async def address(self):
            await asyncio.sleep(0.05)
            return "jdoe@gmail.com"

    async def main():
        s = Services(gmail_client=Slow(), phone_client=phone, wolt_client=Wolt(httpx.AsyncClient(transport=httpx.MockTransport(Site())), tmp_path))
        s.connector = oc.Connector(said.append, lambda t: asyncio.sleep(0.01))
        ask = asyncio.create_task(oc.co_connect(s, {"account": "wolt", "approval_id": 1}))
        await asyncio.sleep(0.01)
        await oc.co_disconnect(s, {"account": "wolt"})
        return await ask

    assert "stopped" in asyncio.run(main()) and not phone.asked and len(said) == 1


def test_one_at_a_time(tmp_path):
    async def second(s):
        with pytest.raises(ToolError, match="right now"):
            await oc.co_connect(s, {"account": "wolt", "approval_id": 2})
        return await oc.co_disconnect(s, {"account": "wolt"})
    assert "Stopped" in waiting(tmp_path, FakeGmail(), second)[0]


WRAPPED = ('<a href="https://wolt.com/email-login?login_link=wolt-app%3A%2F%2Flogin%3Femail%3Dme%2540example.com%26token%3DTOKEN-1234567890'
           '&amp;fallback_url=https%3A%2F%2Fwolt.com%2Fme%2Fmagic_login%3Femail%3Dme%2540example.com%26token%3DTOKEN-1234567890%26attribution%3Dx">Log in</a>')


def test_the_link_as_wolt_sends_it(tmp_path):
    site = Site()
    _, said = connect(tmp_path, FakeGmail([mail(WRAPPED)]), site)
    assert said.startswith("✅") and exchanges(site) == ["grant_type=email_login&token=TOKEN-1234567890&audience=wolt-com"]


@pytest.mark.parametrize("ago,asked,ok", [(60, 120, True), (60, 30, False), (900, 1200, False)])
def test_a_mail_that_came_before_the_approval(tmp_path, ago, asked, ok):
    said, now, site = [], time.time(), Site()

    async def main():
        s = Services(gmail_client=FakeGmail([mail(at=now - ago)]), wolt_client=Wolt(httpx.AsyncClient(transport=httpx.MockTransport(site)), tmp_path))
        clock = [now]

        async def sleep(t):
            clock[0] += t
        s.connector = oc.Connector(said.append, sleep, lambda: clock[0])
        s.connector.asked = lambda n: now - asked
        await oc.co_connect(s, {"account": "wolt", "approval_id": 1})
        await s.connector.task

    asyncio.run(main())
    assert said[0].startswith("✅") == ok and bool(site.calls) == ok
