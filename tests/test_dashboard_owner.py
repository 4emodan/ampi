"""The dashboard is the owner (docs/adr/0001): what they save applies at once and is told in Telegram, and Ampi's requests are
read in full and answered there, through the same `decide` as a tap in Telegram."""

from __future__ import annotations

import asyncio

import pytest
from test_abilities import SCOPE, agent, env, pending, writes  # noqa: F401 (fixture)
from test_device import phone, run  # noqa: F401 (fixture)

import ampi_tools.server as srv
from ampi_tools.web_sessions import WebSessions

DASH = 4242
T = "topic:personal/private/7"


@pytest.fixture
def web(env, monkeypatch):  # noqa: F811
    d, gm, store = env
    d.web = WebSessions("https://192.0.2.1")
    monkeypatch.setattr(srv, "dash_uid", lambda: DASH)
    session = d.web.login(d.web.new_link().split("k=", 1)[1])
    d.permissions.seen(T, "x")

    async def ask(cmd, **kw):
        return await d.handle({"cmd": cmd, "session": session, **kw}, 1, DASH)

    return d, gm, store, ask


def last(store):
    return store.unsent_notices()[-1]["text"]


def test_every_edit_applies_at_once_and_is_told(web):
    d, _, store, ask = web
    for cmd, kw, says in (
            ("hub.set", {"scope": SCOPE, "changes": {"gmail.star": ["default", "report"]}}, "gmail.star: default → report"),
            ("hub.role", {"scope": T, "role": "Accountant."}, "Accountant."),
            ("hub.deliver", {"scope": SCOPE, "topic": T}, "topic 7"),
            ("hub.pause", {"scopes": [SCOPE]}, "paused sorter"),
            ("hub.resume", {"scopes": [SCOPE]}, "turned on sorter"),
            ("hub.stop", {}, "stopped"), ("hub.resume", {"everything": True}, "on again")):
        out = run(ask(cmd, **kw))
        assert out["ok"] and out["changed"] and not out.get("approval"), (cmd, out)
        assert says in last(store) and "/dashboard off" in last(store), cmd
    assert not pending(d)
    assert d.permissions.get(SCOPE, "gmail.star") == "report" and d.permissions.role(T) == "Accountant."
    assert d.permissions.delivery(SCOPE) == T and d.keeper.watcher("personal", "sorter")["status"] == "active"
    assert "dashboard" in {r["how"] for r in d.permissions.log(50)}


def test_what_can_never_be_set_still_cant(web):
    d, _, store, ask = web
    before = len(store.unsent_notices())
    assert not run(ask("hub.set", scope="chat", changes={"gmail.star": ["default", "report"]}))["ok"]
    assert not run(ask("hub.set", scope=SCOPE, changes={"gmail.star": ["off", "report"]}))["ok"]  # changed meanwhile
    assert not d.permissions.all("chat") and not d.permissions.all(SCOPE) and len(store.unsent_notices()) == before


def test_phone_modes_apply_at_once_unless_approvals_need_a_fingerprint(phone):  # noqa: F811
    from ampi_tools import hub_data
    app = "com.news"
    d, _ = phone(rules={"default": "ask"})
    out = run(hub_data.answer(d, "hub.phoneset", {"changes": {app: ["ask", "full"]}}))
    assert out == {"ok": True, "changed": 1, "approval": None} and d.services.device_side.rules.mode(app) == "full"
    # The owner's Telegram may then be open on Ampi's phone, and the sign-in link comes through it: looser asks again.
    d, _ = phone(rules={"default": "ask", "confirm_on_phone": True})
    assert d.owner_edits_ask()
    out = run(hub_data.answer(d, "hub.phoneset", {"changes": {app: ["ask", "full"]}}))
    assert out["approval"] and not out["changed"] and d.services.device_side.rules.mode(app) == "ask"


def asked(d):
    agent(d, "gmail.star", id="n1")
    (item,) = pending(d)
    return item


def test_a_request_is_read_in_full_and_answered(web):
    d, gm, store, ask = web
    item = asked(d)
    r = run(ask("hub.request", id=item["id"]))
    assert r["status"] == "pending" and r["summary"] == item["summary"] and "nonce" not in r
    assert [b["key"] for b in r["buttons"]] == [c["key"] for c in item["choices"]]
    assert not run(ask("hub.decide", id=item["id"], choice="all"))["ok"] and not writes(gm)  # not one of its buttons
    assert run(ask("hub.decide", id=item["id"], choice="approve"))["status"] == "done"
    assert len(writes(gm)) == 1 and "answered in the dashboard" in last(store)
    r = run(ask("hub.request", id=item["id"]))
    assert r["status"] == "done" and not r["buttons"] and r["result"]
    run(ask("hub.decide", id=item["id"], choice="approve"))  # once only
    assert len(writes(gm)) == 1


def test_rejecting(web):
    d, gm, _, ask = web
    item = asked(d)
    assert run(ask("hub.decide", id=item["id"], choice="reject"))["status"] == "rejected" and not writes(gm)


def test_plain_requests_have_approve_and_reject(web):
    d, gm, _, ask = web
    d.permissions.apply("chat", {"changes.*": ["default", "ask"]}, "t")
    agent(d, "gmail.star", pid=1, id="n1")
    (item,) = pending(d)
    assert [b["key"] for b in run(ask("hub.request", id=item["id"]))["buttons"]] == ["approve", "reject"]
    assert run(ask("hub.decide", id=item["id"], choice="approve"))["status"] == "done" and writes(gm)


def test_high_risk_asks_twice(web):
    d, _, _, ask = web
    aid = d.approvals.add([], "New watcher", None, kind="watch.activate", choices=srv.ACTIVATE_CHOICES, confirm_keys=["all", "ask"])
    assert [b["confirm"] for b in run(ask("hub.request", id=aid))["buttons"]] == [True, True, False]
    out = run(ask("hub.decide", id=aid, choice="ask"))
    assert out.get("need_confirm") and d.approvals.get(aid)["status"] == "pending"


def test_the_fingerprint_is_never_skipped(web):
    d, gm, store, ask = web
    item, shown = asked(d), []
    d._phone_confirms = lambda: True

    async def on_phone(current, args):
        shown.append(current["id"])
        return {"ok": True, "status": "confirming", "text": "Confirm it on your phone"}

    d._ask_phone = on_phone
    before = len(store.unsent_notices())
    assert run(ask("hub.decide", id=item["id"], choice="approve"))["status"] == "confirming"
    assert shown == [item["id"]] and not writes(gm) and len(store.unsent_notices()) == before


def test_social_requests_stay_in_telegram_and_info_ones_while_the_fingerprint_is_on(web):
    d, _, _, ask = web
    info = [{"op": "info.reveal", "args": {"fields": ["me.email"]}}]
    aid = d.approvals.add(info, "Show Ampi your me.email", None)
    assert "me.email" in run(ask("hub.request", id=aid))["summary"]
    d.owner_edits_ask = lambda: True
    for ops, meta in ((info, None), ([{"op": "igweb.like", "args": {}}], {"origin": "forwarded:social"})):
        aid = d.approvals.add(ops, "secret", None, meta=meta)
        for cmd in ("hub.request", "hub.decide"):
            out = run(ask(cmd, id=aid, choice="approve"))
            assert not out["ok"] and "secret" not in str(out)
        assert d.approvals.get(aid)["status"] == "pending"
    for bad in (None, "1", True, 10 ** 6):
        assert not run(ask("hub.request", id=bad))["ok"]


def test_a_slow_action_goes_on_and_is_told_later(web, monkeypatch):
    d, _, store, ask = web
    item = asked(d)
    monkeypatch.setattr(srv, "HUB_DECIDE_WAIT", 0.01)
    go = asyncio.Event()

    async def slow(*a, **k):
        await go.wait()
        return {"ok": True, "status": "done", "text": "Starred."}

    d.decide = slow

    async def both():
        out = await ask("hub.decide", id=item["id"], choice="approve")
        go.set()
        await asyncio.wait(set(d._hub_decides))
        await asyncio.sleep(0)
        return out

    assert run(both())["status"] == "working"
    assert "✅ Done" in last(store) and "Starred." in last(store)
