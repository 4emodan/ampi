"""What the Ampi hub's pages show and change. Runs in the ampi-tools daemon (the only writer); the hub asks over its socket,
checked by user id. The dashboard is the owner (docs/adr/0001): what they save applies at once and is reported in
Telegram, and Ampi's requests can be answered there. Only while approvals need the owner's fingerprint (confirm_on_phone)
is anything looser still asked for first."""

from __future__ import annotations

import json
from typing import Any

from . import permissions as perms, watch_spec as ws
from .ops import clean_block
from .ops_social_session import is_social_request
from .todoist import ToolError

ADAPTER_NAMES = {"todoist": "Todoist", "gmail": "Gmail", "youtube": "YouTube", "threads": "Threads", "instagram": "Instagram",
                 "igweb": "Instagram (your session)", "thweb": "Threads (your session)",
                 "igapp": "Instagram (app on Ampi's phone)", "thapp": "Threads (app on Ampi's phone)", "telegram": "Telegram as you", "device": "Ampi's phone",
                 "maps": "Google Maps", "wolt": "Wolt", "info": "Personal info", "checkout": "Checkout browser",
                 "payment": "Payments", "phone": "Your phone", "signin": "Logins and accounts", "tg-read": "Reading your Telegram",
                 "web": "Web search", "browse": "Web browser", "calendar": "Google Calendar",
                 "contacts": "Google Contacts", "drive": "Google Drive", "sheets": "Google Sheets", "docs": "Google Docs",
                 "feeds": "RSS feeds"}


def critical_ops(d: Any) -> set[str]:
    return {n for n in d.facts.ops if d._policy_critical(n)}


def rule(d: Any, scope: str, op: str) -> str:
    """The built-in rule, in a few words."""
    if perms.kind(scope) == "watcher":
        if op in ws.NOT_FOR_WATCHERS:
            return "never for watchers"
        if not ws.is_write(op):
            return "reads freely"
        if op == "gmail.label":
            return "its AI step labels up to 25 emails freely if you allowed all; moving out of the inbox counts as archiving"
        if op in perms.REPORT_ONLY:
            return "asks, unless allowed for this watcher; \"report\" only changes how you hear of it"
        if op == "gmail.trash":
            return "asks, unless allowed; with \"report\": 25 a request, 50 a day, new unimportant mail, never about security"
        return "asks, unless allowed for this watcher"
    kind = op.split(".", 1)[0]
    if op in d.facts.checkout_private or kind == "signin":
        return "your private chat only; " + ("asks" if d._policy_critical(op) else "doesn't ask by itself")
    if op == "telegram.mark_read":
        return "channels and groups of 100+ only; doesn't ask in your chat (nothing is sent)"
    if op == "telegram.annotate":
        return "asks, unless you approved the chat with a watcher (your text stays, a note is added under it)"
    if kind == "telegram" and ws.is_write(op):
        return "asks, unless you allowed the chat"
    if kind in ("igweb", "thweb"):
        return "social conversations only; changes ask"
    if kind in ("igapp", "thapp"):
        if op in ("igapp.inbox", "igapp.dm"):
            return "watchers' own steps only"
        return "social conversations only; posts, comments, replies and messages ask" if ws.is_write(op) else             "social conversations only"
    if op in ("youtube.ids", "youtube.show", "gmail.meta"):
        return "Ampi's own checks only"
    if op == "todoist.attach":
        return "your private chat only; always asks"
    if op == "todoist.add":
        return "your private chat freely; elsewhere asks when others would see it" if not d._policy_critical(op) else "asks"
    if op == "gmail.download":
        return "your private chat only"
    if kind == "wolt" and op not in d.facts.always_critical and (ws.is_write(op) or op == "wolt.checkout"):
        return "your private chat only; doesn't ask"
    if op in ("feeds.add", "feeds.remove"):
        return "your private chat only; doesn't ask (only feeds on your list are ever read)"
    if op in ("phone.status", "phone.alarms", "phone.cancel"):
        return "your private chat only"
    if kind == "phone":
        return "your chat freely; groups ask"
    if op in d.facts.always_critical:
        return "always asks"
    if d._policy_critical(op):
        return "asks"
    if ws.is_write(op):
        return "does it" if kind == "gmail" else "does it; asks when others would see it"
    return "reads freely"


def check_scope(d: Any, scope: Any) -> None:
    if not isinstance(scope, str) or not perms.SCOPE_RE.fullmatch(scope):
        raise ToolError("bad scope")
    if perms.kind(scope) == "watcher":
        profile, name = scope.removeprefix("watcher:").split("/", 1)
        w = d.keeper.watcher(profile, name) if d.keeper else None
        if not w or w["status"] in ("deleted", "proposed"):
            raise ToolError("no such watcher")
    elif perms.kind(scope) == "topic" and not any(t["scope"] == scope for t in d.permissions.topics()):
        raise ToolError("no such topic (write something there first)")


def check_role(role: Any) -> str:
    if not isinstance(role, str) or len(role) > perms.MAX_ROLE:
        raise ToolError(f"a role is text of at most {perms.MAX_ROLE} characters")
    lines = clean_block(role.strip()).split("\n") if role.strip() else []
    return "\n".join(x.removeprefix("│ ") for x in lines)


def extra_lines(d: Any, extra: dict) -> list[str]:
    out = []
    if "role" in extra:
        out.append("• Role (instructions for Ampi there):\n" + (clean_block(extra["role"][1]) if extra["role"][1] else "(none)"))
    if extra.get("resume"):
        out.append("• Turn on again: " + ", ".join(s.split("/", 1)[1] for s in extra["resume"]))
    if extra.get("deliver"):
        out.append(f"• Its messages and requests go to: {perms.words(extra['deliver'][1])}")
    return out


def check_extra(d: Any, scope: str, extra: dict) -> None:
    if set(extra) - {"role", "resume", "deliver", "unstop"}:
        raise ToolError("bad request")
    if "role" in extra:
        check_scope(d, scope)
        old, new = extra["role"]
        if perms.kind(scope) != "topic" or check_role(new) != new:
            raise ToolError("bad role")
        if d.permissions.role(scope) != old:
            raise ToolError("the role was changed meanwhile; nothing was changed now")
    for s in extra.get("resume") or []:
        check_scope(d, s)
    if extra.get("deliver"):
        check_scope(d, scope)
        old, new = extra["deliver"]
        check_delivery(scope, new)
        if d.permissions.delivery(scope) != old:
            raise ToolError("that was changed meanwhile; nothing was changed now")


def check_delivery(scope: str, topic: Any) -> None:
    where = perms.private_thread(topic) if isinstance(topic, str) else None
    if perms.kind(scope) != "watcher" or not where or where[0] != scope.removeprefix("watcher:").split("/", 1)[0]:
        raise ToolError("a watcher's messages go to a topic of its own private chat")


def apply_extra(d: Any, scope: str, extra: dict, how: str) -> None:
    if "role" in extra:
        d.permissions.set_role(scope, extra["role"][1], how)
    for s in extra.get("resume") or []:
        profile, name = s.removeprefix("watcher:").split("/", 1)
        if (d.keeper.watcher(profile, name) or {}).get("status") in ("paused", "failing"):
            d.keeper.set_status(profile, name, "active")
    if extra.get("unstop"):
        d.permissions.remember("stopped", None)
    if extra.get("deliver"):
        d.permissions.set_delivery(scope, extra["deliver"][1], how)


def check_changes(d: Any, scope: str, changes: Any) -> None:
    check_scope(d, scope)
    if not isinstance(changes, dict) or not 1 <= len(changes) <= 60:
        raise ToolError("no changes")
    for op, pair in changes.items():
        if not (isinstance(pair, list) and len(pair) == 2 and all(m in perms.RANK for m in pair) and pair[0] != pair[1]):
            raise ToolError("bad change")
        if pair[1] != "default" and pair[1] not in perms.allowed_modes(scope, op, d.facts.ops, critical_ops(d)):
            raise ToolError(f"{op} can't be set to {pair[1]}")


def set_(d: Any, scope: Any, changes: Any) -> dict:
    check_changes(d, scope, changes)
    for op, (old, _) in changes.items():
        if d.permissions.get(scope, op) != old:
            raise ToolError("something was changed meanwhile; reload the page")
    stricter = {op: c for op, c in changes.items() if perms.RANK[c[1]] < perms.RANK[c[0]]}
    looser = {op: c for op, c in changes.items() if op not in stricter}
    if not d.owner_edits_ask():
        d.permissions.apply(scope, changes, "dashboard")
        return {"ok": True, "changed": len(changes), "approval": None}
    approval = d.ask_settings(scope, looser) if looser else None
    if stricter:
        d.permissions.apply(scope, stricter, "hub")
    return {"ok": True, "changed": len(stricter), "approval": approval}


def loosen(d: Any, scope: str, changes: dict, extra: dict) -> dict:
    """The owner's own change: applied now, or asked for first while approvals need their fingerprint."""
    if d.owner_edits_ask():
        return {"ok": True, "changed": 0, "approval": d.ask_settings(scope, changes, extra)}
    check_extra(d, scope, extra)
    if changes:
        check_changes(d, scope, changes)
        d.permissions.apply(scope, changes, "dashboard")
    apply_extra(d, scope, extra, "dashboard")
    return {"ok": True, "changed": 1, "approval": None}


INFO_SAVE_KEYS = ("kind", "fields", "name", "entry", "rev", "search", "revealable", "default")


def info_gate(d: Any) -> None:
    """Personal info is closed to the pages while approvals need the owner's fingerprint (docs/adr/0001: Ampi might be the
    one who opened the dashboard). Checked here, before the call, in the order of today's `vault_of`: not set up first."""
    if not d.hello["vault"]:
        raise ToolError("personal info isn't set up")
    if d.owner_edits_ask():
        raise ToolError("while approvals need your fingerprint (confirm_on_phone), personal info is only on the server: "
                        "ampi-tools info-show, info-set")


TOLD_LINES = 25


def told(d: Any, cmd: str, req: dict, out: dict) -> str:
    """What the owner's change in the dashboard was, for the notice in Telegram."""
    scope, lines = str(req.get("scope") or "chat"), []
    names = ", ".join(str(s).split("/", 1)[-1] for s in req.get("scopes") or [])
    if cmd in ("hub.set", "hub.phoneset"):
        rank = perms.RANK if cmd == "hub.set" else {m: i for i, m in enumerate(d.facts.device["modes"])}
        pairs = {k: c for k, c in req["changes"].items() if not out.get("approval") or rank[c[1]] < rank[c[0]]}
        what = f"what {perms.words(scope)} may do" if cmd == "hub.set" else "what Ampi may do on her phone"
        lines = [f"• {'every app not listed' if k == '*' else k}: {old} → {new}" for k, (old, new) in pairs.items()]
    elif cmd == "hub.role":
        what, role = f"the role of {perms.words(scope)}", d.permissions.role(scope)
        lines = [clean_block(role[:600]) + (" …(cut)" if len(role) > 600 else "") if role else "(none)"]
    elif cmd == "hub.deliver":
        what = f"messages of {perms.words(scope)} go to {perms.words(req['topic']) if req.get('topic') else 'the main chat'}"
    elif cmd == "hub.pause":
        what = f"paused {names}"
    elif cmd == "hub.resume":
        what = "everything is on again" if req.get("everything") is True else f"turned on {names}"
    elif cmd in ("hub.infosave", "hub.infodelete"):
        what = out["what"]
    else:
        what = {"hub.stop": "everything was stopped", "hub.revoke": "a permission was removed",
                "hub.forget": "a topic was forgotten"}.get(cmd, "something was changed")
    if len(lines) > TOLD_LINES:
        lines = [*lines[:TOLD_LINES], f"… and {len(lines) - TOLD_LINES} more (Log in the dashboard)"]
    return "\n".join([f"🔧 Dashboard: {what}", *lines, "Not you? Send /dashboard off"])


def waiting(d: Any, scope: str) -> dict[str, str]:
    d.approvals.expire()
    for r in d.approvals.recent(50):
        if r["status"] == "pending" and r.get("kind") == "settings.change":
            meta = json.loads(r.get("meta") or "{}")
            if meta.get("scope") == scope:
                return {op: c[1] for op, c in meta["changes"].items()} | (
                    {"role": meta["extra"]["role"][1] or "(none)"} if "role" in (meta.get("extra") or {}) else {})
    return {}


def pending_extra(d: Any, key: str) -> dict[str, Any]:
    """scope -> what waits for approval there."""
    out = {}
    for r in d.approvals.recent(100):
        if r["status"] == "pending" and r.get("kind") == "settings.change":
            meta = json.loads(r.get("meta") or "{}")
            if (meta.get("extra") or {}).get(key):
                out[meta["scope"]] = meta["extra"][key]
    return out


def ops_rows(d: Any, scope: str, flow_list: list[dict]) -> list[dict]:
    now, crit, rows = d.permissions.all(scope), critical_ops(d), []
    OPS = d.facts.ops
    watcher = perms.kind(scope) == "watcher"
    extra = [] if watcher else [f"flow:{f['name']}" for f in flow_list if f["ok"]]
    for adapter in (*perms.ADAPTERS, *(k for k in perms.OUTSIDE_TOOLS if scope != "chat" and perms.allowed_modes(scope, f"{k}.*", OPS, crit))):
        mine = sorted(o for o in OPS if o.split(".", 1)[0] == adapter) + (extra if adapter == "checkout" else [])
        items = [{"op": o, "mode": now.get(o, "default"), "modes": perms.allowed_modes(scope, o, OPS, crit),
                  "write": ws.is_write(o) or o in crit or o in perms.CHANGES,
                  "now": d.permissions.mode(scope, o, {"flow": o[5:]} if o.startswith("flow:") else {}) if o in OPS else None, "label": (d.facts.label(o) if o in OPS else "Booking script"),
                  "rule": rule(d, scope, o) if o in OPS else "asks once, then runs"} for o in mine]
        rows.append({"adapter": adapter, "name": ADAPTER_NAMES[adapter], "mode": now.get(f"{adapter}.*", "default"),
                     "modes": perms.allowed_modes(scope, f"{adapter}.*", OPS, crit),
                     "ops": [i for i in items if i["modes"]],
                     "never": [i["op"] for i in items if not i["modes"]]})
    return rows


def flows_of(services: Any) -> list[dict]:
    """The booking scripts (the executor's: the folder is on its side)."""
    from . import ops_flow
    fl, out = services.flows, []
    if fl is None or not fl.folder.is_dir():
        return out
    for p in sorted(fl.folder.glob("*.json")):
        try:
            c, _ = ops_flow.load(fl.folder, p.stem)
            out.append({"name": p.stem, "ok": True, "title": c["title"], "site": c["site"], "per_day": c["max_per_day"]})
        except (ToolError, KeyError, ValueError, OSError):
            out.append({"name": p.stem, "ok": False, "title": "can't be read", "site": "", "per_day": 0})
    return out


def overview(d: Any, accounts: list[dict], tg_rows: list[dict], flow_list: list[dict]) -> dict:
    p = d.policy

    def row(what: str, now: Any, where: str) -> dict:
        return {"what": what, "now": str(now), "where": where}

    rules = [
        row("Actions allowed without asking in chat", ", ".join(sorted(p.auto_approve)) or "none", "server: config.toml auto_approve"),
        row("Harmless actions that ask anyway", ", ".join(sorted(p.require_approval)) or "none", "server: config.toml require_approval"),
        row("Your chats and groups: changed here", len(d.permissions.all("chat")), "Abilities"),
    ]
    rules += tg_rows  # (the Telegram and personal-info rows: the integrations' own settings)
    auto = [row(f"Watcher {w['name']}", f"{w['status']}, {w['risk']} risk, {w['actions_today']} actions today", "Watchers")
            for w in (d.keeper.list_all() if d.keeper else [])]
    auto += [row(f"Booking script {f['name']}", f["title"], "server: /home/ampitools/flows") for f in flow_list]
    chat = [row("Tone and character", "", "Telegram: /persona"), row("Answer only when tagged", "", "Telegram: /protect"),
            row("Model", "", "Telegram: /model"), row("Personal info: you, places, cards, notes", "", "Info; server: ampi-tools info-set"),
            row("Groups and profiles", "", "server: /home/assistant/config.toml")]
    return {"ok": True, "sections": [
        {"title": "Accounts", "rows": accounts}, {"title": "What Ampi may do", "rows": rules},
        {"title": "Runs by itself", "rows": auto}, {"title": "Conversation and data", "rows": chat}]}


def watchers(d: Any) -> list[dict]:
    out = []
    for w in d.keeper.list_all() if d.keeper else []:
        entries = json.loads(w["manifest"] or "[]")
        out.append({"scope": perms.watcher_scope(w["profile"], w["name"]), "name": w["name"], "status": w["status"],
                    "risk": w["risk"], "mode": w["mode"], "last": w.get("last"),
                    "deliver_waiting": (pending_extra(d, "deliver").get(perms.watcher_scope(w["profile"], w["name"])) or ["", ""])[1],
                    "resume_waiting": any(perms.watcher_scope(w["profile"], w["name"]) in x for x in pending_extra(d, "resume").values()),
                    "deliver": d.permissions.delivery(perms.watcher_scope(w["profile"], w["name"])),
                    "limits": d._limits_of(w["hash"]) if w["hash"] else {}, "description": w["description"], "actions_today": w["actions_today"],
                    "triggers": [ws.trigger_text(e) for e in entries if e.get("kind") == "trigger"],
                    "tools": sorted({t for e in entries if e.get("kind") == "llm" for t in e.get("tools", [])}),
                    "grants": [{"op": g["op"], "step": g["step"], "route": g["route"]} for g in
                               d.keeper.grants(w["profile"], w["name"], w["hash"] or "")]})
    return out


def topics(d: Any) -> list[dict]:
    p = d.permissions
    going = {}
    for w in d.keeper.list_all() if d.keeper else []:
        s = perms.watcher_scope(w["profile"], w["name"])
        if p.delivery(s):
            going.setdefault(p.delivery(s), []).append(w["name"])
    return [{"scope": t["scope"], "title": t["title"], "where": perms.words(t["scope"]), "role": t["role"], "seen": t["seen"],
             "set": len(p.all(t["scope"])), "changes": p.get(t["scope"], "changes.*"), "off": p.off(t["scope"]),
             "watchers": going.get(t["scope"], []), "private": perms.private_thread(t["scope"]) is not None,
             "waiting": waiting(d, t["scope"])} for t in p.topics()]


def pending_raw(d: Any) -> tuple[list[dict], list[str]]:
    """The waiting requests and their texts, cut to length first (they are masked afterwards, all in one call)."""
    d.approvals.expire()
    rows = [r for r in d.approvals.recent(200) if r["status"] == "pending" and on_pages(d, r)]
    return rows, [(r["summary"] or "")[:400] for r in rows]


def on_pages(d: Any, r: dict) -> bool:
    """Social-mode requests stay in Telegram: the pages never show them. Those about personal info too while the pages don't
    show that either (`info_closed`)."""
    return not is_social_request(r) and ("info." not in (r.get("ops") or "") or not d.owner_edits_ask())


def request_row(d: Any, rid: Any) -> dict:
    d.approvals.expire()
    r = d.approvals.get(rid) if isinstance(rid, int) and not isinstance(rid, bool) else None
    if r is None or not on_pages(d, r):
        raise ToolError("there is no such request here; some can only be answered in Telegram")
    return r


def buttons(r: dict) -> list[dict]:
    """The request's buttons, as in Telegram (approvals.buttons_for). `confirm`: high risk, asked twice."""
    if r["status"] != "pending" or json.loads(r.get("meta") or "{}").get("confirming"):
        return []
    twice = json.loads(r.get("confirm_keys") or "null") or []
    choices = json.loads(r.get("choices") or "null")
    if not choices:
        choices = [{"key": "approve", "label": "✅ Approve"}, {"key": "reject", "label": "❌ Reject"}]
        if json.loads(r.get("grants") or "null"):
            choices.insert(1, {"key": "always", "label": "✅ + always here (30 days)"})
    return [{"key": c["key"], "label": c["label"], "confirm": c["key"] in twice} for c in choices]


async def request(d: Any, rid: Any) -> dict:
    """One request in full: read in one stretch, then the three texts masked ("all") in one call."""
    r = request_row(d, rid)
    shown = await d._mask_all({k: r.get(k) or "" for k in ("summary", "reason", "result")})
    return {"ok": True, "id": r["id"], "at": r["created"], "expires": r.get("expires"), "kind": r.get("kind") or "chat",
            "status": r["status"], "buttons": buttons(r), **shown}


def pending_done(rows: list[dict], summaries: list[str]) -> list[dict]:
    return [{"id": r["id"], "at": r["created"], "expires": r.get("expires"), "kind": r.get("kind") or "chat",
             "summary": m} for r, m in zip(rows, summaries)]


async def pending(d: Any) -> list[dict]:
    rows, texts = pending_raw(d)
    return pending_done(rows, await d._mask_all(texts))


async def home(d: Any) -> dict:
    # Everything is read first, in one stretch; the one call to the executor (the masking of the texts) comes last.
    ws_ = watchers(d)
    k = d.keeper
    today = k.today() if k else {}
    stopped = bool(d.permissions.remembered("stopped"))
    changes = d.permissions.get("chat", "changes.*")
    limits = {"chat": len(d.permissions.all("chat")), "topics": sum(1 for t in topics(d) if t["set"] or t["role"])}
    p_rows, p_texts = pending_raw(d)
    a_rows, a_shown = activity_raw(d, 6)
    masked = await d._mask_all({"pending": p_texts, "activity": a_shown})
    return {"ok": True, "pending": pending_done(p_rows, masked["pending"]), "stopped": stopped, "changes": changes,
            "watchers": [{x: w[x] for x in ("scope", "name", "status", "actions_today", "last")} for w in ws_],
            "today": today, "recent": activity_done(d, a_rows, masked["activity"]), "limits": limits}


async def given(d: Any) -> dict:
    """Standing permissions, each with what removes it."""
    out = list((await d.x.given())["given"])  # (Telegram's, then the sites')
    for w in d.keeper.list_all() if d.keeper else []:
        for g in d.keeper.grants(w["profile"], w["name"], w["hash"] or ""):
            to = " / ".join(str(v) for v in g["route"].values() if v not in (None, ""))
            out.append({"kind": "watcher", "key": [g["id"]], "what": f"watcher {w['name']}: {g['op']}" + (f" → {to}" if to else ""),
                        "until": None, "source": g["source"]})
    return {"ok": True, "given": out}


async def revoke(d: Any, kind: Any, key: Any) -> dict:
    ok = isinstance(key, list) and all(isinstance(x, (str, int)) and not isinstance(x, bool) for x in key)
    n = 0
    if kind == "telegram" and ok and len(key) == 2 and isinstance(key[0], int) and d.hello["telegram"]:
        n = (await d.x.revoke("telegram", key))["changed"]
    elif kind == "site" and ok and len(key) == 2 and d.hello["vault"]:
        n = (await d.x.revoke("site", key))["changed"]
    elif kind == "watcher" and ok and len(key) == 1 and isinstance(key[0], int) and d.keeper is not None:
        n = d.keeper.remove_grant(key[0])
    else:
        raise ToolError("bad request")
    if not n:
        raise ToolError("it was gone already; reload the page")
    return {"ok": True, "changed": n}


def pause(d: Any, scopes: Any) -> int:
    if not isinstance(scopes, list) or not 1 <= len(scopes):
        raise ToolError("which watchers?")
    n = 0
    for s in scopes:
        check_scope(d, s)
        if perms.kind(s) != "watcher":
            raise ToolError("not a watcher")
        profile, name = s.removeprefix("watcher:").split("/", 1)
        if d.keeper.watcher(profile, name)["status"] in ("active", "failing"):
            d.keeper.set_status(profile, name, "paused")
            n += 1
    return n


def stop(d: Any) -> dict:
    """Nothing is changed by Ampi any more: every watcher paused, every change in chats and groups off."""
    running = [perms.watcher_scope(w["profile"], w["name"]) for w in (d.keeper.list_all() if d.keeper else [])
               if w["status"] in ("active", "failing")]
    now = d.permissions.get("chat", "changes.*")
    before = d.permissions.remembered("stopped")
    d.permissions.remember("stopped", {"mode": before["mode"] if before and now == "off" else now,
                                       "watchers": sorted({*(before["watchers"] if before else ()), *running})})
    if now != "off":
        d.permissions.apply("chat", {"changes.*": [now, "off"]}, "hub: stop everything")
    n = pause(d, running) if running else 0
    for r in d.approvals.recent(500):  # nothing asked before may turn something on again
        if r["status"] == "pending" and r.get("kind") == "settings.change":
            d.approvals.claim(r["id"], "expired")
    return {"ok": True, "changed": n + (now != "off"), "paused": n}


def resume(d: Any, scopes: Any, everything: bool) -> dict:
    changes: dict = {}
    if everything:
        was = d.permissions.remembered("stopped")
        if not was:
            raise ToolError("nothing is stopped; reload the page")
        scopes = was["watchers"]
        if d.permissions.get("chat", "changes.*") == "off" and was["mode"] != "off":
            changes = {"changes.*": ["off", was["mode"]]}
    if not isinstance(scopes, list):
        raise ToolError("which watchers?")
    again = []
    for s in scopes:
        try:
            check_scope(d, s)
        except ToolError:
            continue  # deleted meanwhile
        profile, name = s.removeprefix("watcher:").split("/", 1)
        if perms.kind(s) == "watcher" and d.keeper.watcher(profile, name)["status"] in ("paused", "failing"):
            again.append(s)
    if not again and not changes:
        if everything:  # nothing is left to loosen: only the note goes
            d.permissions.remember("stopped", None)
            return {"ok": True, "changed": 1}
        raise ToolError("nothing to turn on")
    extra = {**({"resume": again} if again else {}), **({"unstop": True} if everything else {})}
    return loosen(d, "chat", changes, extra)


def activity_raw(d: Any, limit: int, before: Any = None, name: Any = None, op: Any = None, status: Any = None
                 ) -> tuple[list[dict], list[dict]]:
    rows = d.keeper.activity(limit, before if isinstance(before, int) else None, *(x if isinstance(x, str) and x else None
                                                                                  for x in (name, op, status))) if d.keeper else []
    return rows, [{"args_summary": (a["args_summary"] or "")[:600], "result": (a["result"] or "")[:200],
                   "detail": [f"{i['subject']} · {i['who']}" for i in (_json(a["detail"]) or {}).get("items", [])]}
                  for a in rows]


def activity_done(d: Any, rows: list[dict], shown: list[dict]) -> list[dict]:
    return [{**{k: a[k] for k in ("id", "name", "op", "status", "at", "items", "approval_id")},
             "label": d.facts.ops[a["op"]]["card_label"] if a["op"] in d.facts.ops and d.facts.ops[a["op"]]["card_label"] else a["op"],
             **m} for a, m in zip(rows, shown)]


async def activity_rows(d: Any, limit: int, before: Any = None, name: Any = None, op: Any = None, status: Any = None) -> list[dict]:
    rows, shown = activity_raw(d, limit, before, name, op, status)
    return activity_done(d, rows, await d._mask_all(shown))


def _json(raw: Any) -> dict | None:
    try:
        v = json.loads(raw or "null")
    except ValueError:
        return None
    return v if isinstance(v, dict) else None


def base_value(d: Any, app: str) -> str:
    """config.toml's own value for an app ("*": the default); "" when it has none."""
    base = d.hello["device"]
    return base["default"] if app == "*" else base["apps"].get(app, "")


def hub_modes(d: Any) -> dict[str, str]:
    """The hub's modes that still count: one set there is dropped once root changes config.toml's value for that app
    (root's file has the last word)."""
    modes = d.facts.device["modes"]
    return {app: mode for app, (mode, base) in d.permissions.device_modes().items()
            if mode in modes and base == base_value(d, app)}


def phone_now(d: Any, app: str) -> str:
    """An app's mode now: the front's own, from config.toml's values (in the first message) and its own rows."""
    base, hub = d.hello["device"], hub_modes(d)
    if app == "*":
        return hub.get("*", base["default"])
    apps = {**base["apps"], **{k: v for k, v in hub.items() if k != "*"}}
    return apps.get(app, hub.get("*", base["default"]))


async def phone(d: Any) -> dict:
    """Ampi's phone: each app's mode (config.toml's, or set here), and what can only be changed on the box."""
    base = d.hello["device"]
    if base is None:
        return {"ok": True, "configured": False}
    dev = d.facts.device
    hub = hub_modes(d)
    known = {a["app"]: a for a in (await d.x.phone_known())["known"]}
    names = sorted(set(base["apps"]) | (set(hub) - {"*"}) | set(known), key=lambda a: (known.get(a, {}).get("label") or a).casefold())
    explicit = {**base["apps"], **{k: v for k, v in hub.items() if k != "*"}}
    is_tg = lambda app: app in dev["telegram_apps"] or "telegram" in app.lower()  # noqa: E731
    apps = [{"app": a, "label": known.get(a, {}).get("label", ""), "system": known.get(a, {}).get("system", False),
             "mode": phone_now(d, a), "explicit": a in explicit, "from": "hub" if a in hub else "box" if a in base["apps"] else "",
             "never": a in dev["never"], "note": "always asks (Settings is never full)" if a == dev["settings_app"] else
             "Ampi's own chat there is never touched" if is_tg(a) else ""} for a in names]
    return {"ok": True, "configured": True, "default": phone_now(d, "*"), "apps": apps, "waiting": phone_waiting(d),
            "confirm_on_phone": base["confirm_on_phone"], "guard": list(base["guard"]), "known": bool(known)}


def phone_waiting(d: Any) -> dict[str, str]:
    d.approvals.expire()
    for r in d.approvals.recent(50):
        if r["status"] == "pending" and r.get("kind") == "device.modes":
            return {a: c[1] for a, c in json.loads(r.get("meta") or "{}").get("changes", {}).items()}
    return {}


def check_phone_changes(d: Any, changes: Any) -> None:
    import re
    if d.hello["device"] is None:
        raise ToolError("Ampi's phone isn't set up ([device] in config.toml)")
    dev = d.facts.device
    if not isinstance(changes, dict) or not 1 <= len(changes) <= 60:
        raise ToolError("no changes")
    for app, pair in changes.items():
        if not (app == "*" or re.fullmatch(dev["app_re"], str(app))) or not (isinstance(pair, list) and len(pair) == 2
                                                                           and all(m in dev["modes"] for m in pair) and pair[0] != pair[1]):
            raise ToolError("bad change")
        if app in dev["never"] and pair[1] != "off":
            raise ToolError(f"{app} acts on its own later: it stays off for Ampi")


async def phone_set(d: Any, changes: Any) -> dict:
    check_phone_changes(d, changes)
    for app, (old, _) in changes.items():
        if phone_now(d, app) != old:
            raise ToolError("something was changed meanwhile; reload the page")
    rank = {m: i for i, m in enumerate(d.facts.device["modes"])}
    asks = d.owner_edits_ask()
    stricter = {a: c for a, c in changes.items() if not asks or rank[c[1]] < rank[c[0]]}
    looser = {a: c for a, c in changes.items() if a not in stricter}
    if stricter:  # (all of it, unless looser modes ask) first: a request still waiting for one of these is left out of the new one
        d.permissions.set_device_modes(stricter, "hub" if asks else "dashboard", {a: base_value(d, a) for a in stricter})
        await d.x.device_modes(d._device_rows())  # (the hub is answered once the executor has the new modes)
    approval = d.ask_device(looser) if looser else None
    return {"ok": True, "changed": len(stricter), "approval": approval}


async def answer(d: Any, cmd: str, req: dict) -> dict:
    scope = req.get("scope", "chat")
    if cmd == "hub.overview":
        return overview(d, (await d.x.hub_accounts())["rows"], (await d.x.hub_rules())["rows"], (await d.x.flows())["flows"])
    if cmd == "hub.home":
        return await home(d)
    if cmd == "hub.request":
        return await request(d, req.get("id"))
    if cmd == "hub.topics":
        return {"ok": True, "topics": topics(d)}
    if cmd == "hub.info":
        info_gate(d)
        return await d.x.info_show()
    if cmd == "hub.infosave":
        info_gate(d)
        return await d.x.info_save({k: req.get(k) for k in INFO_SAVE_KEYS})
    if cmd == "hub.infodelete":
        info_gate(d)
        return await d.x.info_delete(req.get("entry"), req.get("rev"))
    if cmd == "hub.given":
        return await given(d)
    if cmd == "hub.phone":
        return await phone(d)
    if cmd == "hub.phoneset":
        return await phone_set(d, req.get("changes"))
    if cmd == "hub.revoke":
        return await revoke(d, req.get("kind"), req.get("key"))
    if cmd == "hub.pause":
        return {"ok": True, "changed": pause(d, req.get("scopes"))}
    if cmd == "hub.resume":
        return resume(d, req.get("scopes"), req.get("everything") is True)
    if cmd == "hub.stop":
        return stop(d)
    if cmd == "hub.role":
        check_scope(d, scope)
        if perms.kind(scope) != "topic":
            raise ToolError("a role belongs to a topic")
        role = check_role(req.get("role"))
        if role == d.permissions.role(scope):
            raise ToolError("that is the role now")
        return loosen(d, scope, {}, {"role": [d.permissions.role(scope), role]})
    if cmd == "hub.forget":
        check_scope(d, scope)
        if perms.kind(scope) != "topic" or d.permissions.all(scope) or d.permissions.role(scope) \
                or any(t["scope"] == scope and t["watchers"] for t in topics(d)):
            raise ToolError("only a topic without role, limits and watchers can be forgotten")
        d.permissions.forget_topic(scope)
        return {"ok": True, "changed": 1}
    if cmd == "hub.deliver":
        check_scope(d, scope)
        topic = req.get("topic") or ""
        if topic:  # (where requests and reports appear: the owner should know)
            extra = {"deliver": [d.permissions.delivery(scope), topic]}
            check_extra(d, scope, extra)
            check_scope(d, topic)
            return loosen(d, scope, {}, extra)
        for r in d.approvals.recent(100):
            if r["status"] == "pending" and r.get("kind") == "settings.change":
                m = json.loads(r.get("meta") or "{}")
                if m.get("scope") == scope and (m.get("extra") or {}).get("deliver") and not m.get("changes"):
                    d.approvals.claim(r["id"], "expired")
        d.permissions.set_delivery(scope, "", "hub")
        return {"ok": True, "changed": 1}
    if cmd == "hub.set":
        return set_(d, scope, req.get("changes"))
    if cmd == "hub.watchers":
        return {"ok": True, "watchers": watchers(d)}
    if cmd == "hub.abilities":
        if not isinstance(scope, str) or not perms.SCOPE_RE.fullmatch(scope):
            raise ToolError("bad scope")
        flow_list = (await d.x.flows())["flows"]  # (fetched first: everything after it is read in one stretch)
        return {"ok": True, "scope": scope, "changes": d.permissions.get(scope, "changes.*"),
                "adapters": ops_rows(d, scope, flow_list), "waiting": waiting(d, scope)}
    if cmd == "hub.activity":
        chat_rows = [r for r in d.approvals.recent(60) if r.get("kind") != "watch.action" and on_pages(d, r)]
        a_rows, a_shown = activity_raw(d, 60, req.get("before"), req.get("name"), req.get("op"), req.get("status"))
        log = d.permissions.log(50)
        p_rows, p_texts = pending_raw(d)
        masked = await d._mask_all({"chat": [(r["summary"] or "")[:600] for r in chat_rows], "activity": a_shown,
                                    "pending": p_texts})
        asked = [{"id": r["id"], "at": r["created"], "status": r["status"], "kind": r.get("kind") or "chat", "summary": m}
                 for r, m in zip(chat_rows, masked["chat"])]
        return {"ok": True, "watchers": activity_done(d, a_rows, masked["activity"]), "chat": asked, "changes": log,
                "pending": pending_done(p_rows, masked["pending"])}
    raise ToolError("unknown command")
