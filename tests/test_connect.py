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
        assert "wolt.com/en/login" in text
        with pytest.raises(ToolError, match="right now"):
            await oc.co_connect(s, {"account": "wolt", "approval_id": 2})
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
    assert len(said) == 1


def test_only_the_owners_chat_and_only_after_approval(tools, tmp_path):  # noqa: F811
    daemon, _, _ = tools()
    s = daemon.services
    s.gmail_client = FakeGmail()
    s.wolt_client = Wolt(httpx.AsyncClient(transport=httpx.MockTransport(Site())), tmp_path)
    started = []
    s.connector = oc.Connector(lambda t: None)
    s.connector.start = lambda s_, su, n: started.append(su.name)
    req = {"cmd": "run", "ops": [{"op": "signin.connect", "args": {"account": "wolt"}}]}
    assert "own chat" in run(daemon.handle(req, 99))["error"]
    resp = run(daemon.handle(req, 1))
    assert "already waiting" in run(daemon.handle(req, 1))["error"]
    assert "approval" in resp and "seeing your orders" in resp["text"] and not started
    out = decide(daemon, pending(daemon)[0])
    assert out["status"] == "done" and "Don't open the link" in out["text"] and started == ["wolt"]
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
