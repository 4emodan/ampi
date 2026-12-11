"""The executor: everything the daemon's generic rules need from the integrations, behind one object.

The rules (server.py: who is asking, modes, caps, approvals, the keeper, the hub's and dashboard's commands) never touch
`services`; they call the methods below. Nothing in here decides whether something needs the owner's approval, and
nothing approves anything. See docs/rust/stage3-tools-front.md, section 4.

Every argument and every result is a plain JSON value, so that the calls can cross a link (link.py) to a front in another
process. The in-process wrapper must not suspend where today's code doesn't: no tasks, timeouts or threads of its own (the
Telegram lock's 10 s wait in `execute` is today's, and part of that call).

A job is a request's parsed ops, kept here under a number: the front gets a *view* (the ops without their `data`), and
later calls name the job, so a large attachment crosses once and what is executed is the very object that was judged.
The front always ends the job (`end`); a job is executed once.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

from . import cards, hub_info, ops_attach, ops_connect, ops_device, ops_feeds, ops_firefox, ops_flow, ops_meta_app, ops_phone
from . import ops_signin, ops_social, ops_wolt_app, permissions as perms, report, web_sessions
from . import ops as _ops
from .keeper import parse_origin, resolve_routes
from .maps import latlng, zone
from .meta import redact
from .ops import ALWAYS_CRITICAL, OPS, Policy, Services, clean, execute as run_ops, pre_resolve, prepare, shares_with_others, summarize
from .ops import validate as validate_ops
from .ops_checkout import PRIVATE_ONLY as CHECKOUT_PRIVATE
from .ops_social_session import SOCIAL_ORIGIN, clip
from .ops_telegram import (
    WRITE_OPS, TelegramStore, check_approval_size, check_duplicate, grant_offer, needs_approval, note_requested,
)
from .todoist import ToolError
from .vault import mask_cards, mask_coords

log = logging.getLogger("ampi-tools")

PROTOCOL = 1
# Where the executor's `execute` waits for the Telegram lock (today's 10 s): a request that never got its turn sent nothing.
TG_LOCK_WAIT = 10
BUSY_TEXT = "another Telegram message is being sent; nothing was sent, try again shortly"
MODES = ("auto", "approved")
OUTSIDE = "Not asked by you in chat: outside content (emails, messages, pages) may be behind it"


class Busy(ToolError):
    """The Telegram lock wasn't free in time (the link's `kind: "busy"`)."""


class ExecutorCrash(Exception):
    """Any other error in the executor, as it crossed the link: the text is "ExceptionName: message"."""


def _json(v: Any) -> Any:
    """What the front sees: a plain JSON copy."""
    return json.loads(json.dumps(v))


def _plain(v: Any) -> Any:
    """`_json` without the copy of the strings (a downloaded file's data is one string of many MB): the same plain JSON
    value, or the error `json.dumps` would give."""
    if v is None or isinstance(v, (str, int, float, bool)):
        return v
    if isinstance(v, dict):
        return {str(k) if not isinstance(k, str) else k: _plain(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_plain(x) for x in v]
    raise TypeError(f"Object of type {type(v).__name__} is not JSON serializable")


def _view(ops: list[dict]) -> list[dict]:
    return _json([{"op": o["op"], "args": {k: v for k, v in o["args"].items() if k != "data"}} for o in ops])


class Executor:
    takes_lines = False  # (the proxy over a link takes the request line itself: link.py)

    def __init__(self, services: Services, policy: Policy, *, unit: str = "claude-assistant.service", web_url: str = ""):
        self.services = services
        self.policy = policy if policy is not None else Policy()  # (the vectors build a Daemon without one)
        self.unit = unit
        self.web_url = web_url
        self.jobs: dict[int, dict] = {}
        self._tg_lock = asyncio.Lock()
        self.front: Any = None  # what the executor asks the front: `allowed(n)`, `asked(n)` (awaits)
        self._have_modes = services.device_side is None  # until the front has given the hub's modes, no change on the phone
        self._tasks: list[asyncio.Task] = []
        self._facts: dict | None = None

    # --- the first message ----------------------------------------------------------------------------------

    def op_facts(self) -> dict:
        """The tables the front's rules read, as they are once every module has registered its ops."""
        if self._facts is None:
            self._facts = self._build_facts()
        return self._facts

    def _build_facts(self) -> dict:
        ops = {}
        for name, op in sorted(OPS.items()):
            ops[name] = {"critical": op.critical, "label": op.label, "card_label": cards.LABELS.get(name),
                         "note": cards.note_of(name), "level": cards.level_of(name)}
        return {
            "ops": ops, "always_critical": sorted(_ops.ALWAYS_CRITICAL), "telegram_writes": list(WRITE_OPS),
            "device_writes": sorted(ops_device.WRITES), "device_reads": sorted(ops_device.READS),
            "phone_writes": sorted(ops_phone.WRITES), "checkout_private": sorted(CHECKOUT_PRIVATE),
            "browserless": sorted(ops_connect.BROWSERLESS), "watcher_only": sorted({"youtube.ids", "youtube.show", "gmail.meta"} | ops_social.WATCHER_ONLY),
            "reaches_others": sorted(_ops.REACHES_OTHERS),
            "phone_ttl": ops_phone.APPROVAL_TTL, "connect_ttl": ops_connect.APPROVAL_TTL,
            "device": {"modes": list(ops_device.MODES), "never": sorted(ops_device.NEVER),
                       "settings_app": ops_device.SETTINGS_APP, "app_re": ops_device.APP_RE.pattern,
                       "telegram_apps": sorted(ops_device.TELEGRAM_APPS)},
        }

    def hello(self) -> dict:
        s = self.services
        dev = s.device_side
        base = None
        if dev is not None:
            base = {"default": dev.base.default, "apps": dict(dev.base.apps), "guard": list(dev.base.guard),
                    "confirm_on_phone": bool(dev.rules.confirm_on_phone)}
        return {"protocol": PROTOCOL, "facts": self.op_facts(),
                "policy": {"auto_approve": sorted(self.policy.auto_approve),
                           "require_approval": sorted(self.policy.require_approval)},
                "trusted_unit": self.unit, "web_url": self.web_url,
                "telegram": s.telegram_side is not None, "phone": s.phone_client is not None,
                "vault": s.checkout_side is not None, "device": base}

    def device_modes_now(self, rows: dict) -> None:
        """The hub's modes over config.toml's (plain function: the in-process daemon's constructor uses it)."""
        if self.services.device_side is not None:
            ops_device.apply_modes(self.services.device_side, {a: tuple(v) for a, v in rows.items()})
        self._have_modes = True

    async def device_modes(self, rows: dict) -> dict:
        self.device_modes_now(rows)
        return {}

    def wire_front(self, front: Any) -> None:
        """What goes on after an approval asks the front whether it is still allowed, and when it was asked for."""
        self.front = front
        c = self.services.connector
        if c is not None:
            c.allowed = front.allowed
            c.asked = front.asked

    async def start(self, certs: bool = True) -> None:
        """The executor's own background work (tokens, connections, tg-reader, the certificate, a stuck session)."""
        from .server import keep_telling_tg_reader, refresh_meta_tokens  # (there: they are server.py's today)
        s = self.services
        self._tasks.append(asyncio.create_task(ops_connect.keep_renewed(s)))
        if certs and self.web_url:
            notice = s.telegram_side.store.notice if s.telegram_side is not None else (lambda text: None)
            self._tasks.append(asyncio.create_task(web_sessions.watch_cert(self.web_url, notice)))
        self._tasks.append(asyncio.create_task(refresh_meta_tokens(s)))
        self._tasks.append(asyncio.create_task(keep_telling_tg_reader(s)))
        self._tasks.append(asyncio.create_task(ops_flow.free(s, 3)))

    # --- jobs -------------------------------------------------------------------------------------------------

    def _new_job(self, job: int, ops: list[dict]) -> dict:
        if not isinstance(job, int) or isinstance(job, bool):
            raise ToolError("job")
        if job in self.jobs:
            raise ToolError("that job number is in use")
        self.jobs[job] = {"ops": ops, "done": False, "notes": [], "judged": {}}
        return {"job": job, "view": _view(ops)}

    def _ops(self, job: int) -> list[dict]:
        j = self.jobs.get(job)
        if j is None:
            raise ToolError("no such job")
        return j["ops"]

    async def validate(self, job: int, ops: Any = None, line: str | bytes | None = None) -> dict:
        """The request's ops (or the raw request line) -> the job (its number chosen by the front, so that it can always end
        it) and its view, or today's error."""
        if line is not None:
            parsed = json.loads(line)
            ops = parsed.get("ops") if isinstance(parsed, dict) else None
            del parsed, line
        return self._new_job(job, validate_ops(ops))

    async def adopt(self, job: int, ops: list[dict]) -> dict:
        """Ops that were validated already (Daemon.run, which `reconnect` and the tests call with a list)."""
        return self._new_job(job, [{"op": o["op"], "args": dict(o["args"])} for o in ops])

    async def end(self, job: int) -> dict:
        self.jobs.pop(job, None)
        return {}

    # --- a request: the checks, then the lookups --------------------------------------------------------------

    async def checks(self, job: int, origin: str, own: bool = False) -> dict:
        """Phone, device, wolt, meta app, feeds, firefox, signin, attach; the browser freed if a session was left; busy."""
        ops = self._ops(job)
        ops_phone.check_phone(ops, origin)
        ops_device.check_who(ops, origin, own and all(o["op"] == "device.events" for o in ops))
        ops_wolt_app.check(self.services, ops, origin)
        ops_meta_app.check(self.services, ops, origin)
        ops_feeds.check(ops, origin)
        ops_firefox.check(self.services, ops, origin)
        ops_signin.check(ops, origin)
        ops_attach.check(ops, origin)
        if any(o["op"].startswith(("checkout.", "signin.")) and o["op"] not in ops_connect.BROWSERLESS for o in ops):
            await ops_flow.free(self.services)
        ops_flow.check_busy(self.services, ops)
        return {}

    async def free(self) -> dict:
        await ops_flow.free(self.services)
        return {}

    async def busy(self, job: int | None = None, stored: str | None = None) -> dict:
        ops_flow.check_busy(self.services, self._ops(job) if job is not None else json.loads(stored or "[]"))
        return {}

    async def meta_check(self, job: int, origin: str) -> dict:
        ops_meta_app.check(self.services, self._ops(job), origin)
        return {}

    def _places_for(self, origin: str, uses: list[str] | None = None) -> dict[str, str]:
        """Places a request may use for searches ({name: "lat,lng"}): the owner's private chat gets the places with
        searches switched on; a watcher only those it declares in `uses`; groups, forwarded messages and unknown
        processes none (a few routes from "home" would pinpoint it)."""
        side = self.services.checkout_side
        places = dict(side.vault.search_places()) if side is not None else {}
        env_home = getattr(self.services, "env_home", None)
        home = side.vault.entry("home") if side is not None else None
        # The env setting stands in until the home entry has a location of its own (an upgraded vault's home has
        # only the address); a home with a location but searches switched off stays off.
        if env_home and "home" not in places and not (home and (home["fields"].get("location") or not home.get("search", True))):
            places["home"] = env_home
        if origin == "private":
            return places
        if parse_origin(origin) is not None and uses is not None:
            names = {u.split(".", 1)[0] for u in uses if u.endswith(".location") or "." not in u}
            return {n: v for n, v in places.items() if n in names}
        return {}

    def _refresh_timezone(self) -> None:
        """Route and calendar times use home's timezone as it is now (the owner may change it in the hub without a
        restart)."""
        maps, side = getattr(self.services, "maps_client", None), self.services.checkout_side
        google = getattr(self.services, "google_client", None)
        if (maps is None and google is None) or side is None:
            return
        try:
            tz = zone(side.vault.home().get("timezone") or getattr(self.services, "env_tz", "UTC"))
        except (ToolError, ValueError):
            return
        for client in (maps, google):
            if client is not None:
                client.tz = tz

    def _add_places(self, ops: list[dict], origin: str, uses: list[str] | None = None) -> None:
        for o in ops:
            if o["op"] == "feeds.new":  # (what's new is per reader: the owner's chat, or one watcher)
                o["args"]["reader"] = ops_feeds.reader_of(origin)
        if any(o["op"].startswith("calendar.") for o in ops):
            self._refresh_timezone()
        if not any(o["op"].startswith("maps.") for o in ops):
            return
        self._refresh_timezone()
        places = self._places_for(origin, uses)
        for o in ops:
            if o["op"].startswith("maps."):
                o["args"]["places_allowed"] = places

    async def add_places(self, ops: list[dict], origin: str, uses: list[str] | None = None) -> list[dict]:
        """For the tests that look at what a request would be given: the same ops with their places."""
        ops = [{"op": o["op"], "args": dict(o["args"])} for o in ops]
        self._add_places(ops, origin, uses)
        return _json(ops)

    async def resolve_run(self, job: int, origin: str, uses: list[str] | None = None, keep: list[str] = ()) -> dict:
        """In this order: defer (phone writes from a group), the sweep of kept attachments, the places (with the manifest's
        `uses` for an agent step's reads), what the ops resolve before the decision, the origin the revoke is checked by."""
        ops = self._ops(job)
        if any(o["op"] in ops_phone.WRITES for o in ops) and origin != "private":
            ops_phone.defer(ops, origin)
        if any(o["op"] == ops_attach.OP for o in ops):
            ops_attach.sweep_kept(self.services, set(keep))
        self._add_places(ops, origin, uses)
        async with ops_device.turn(self.services, ops):
            ops = await pre_resolve(self.services, ops)
        for o in ops:
            if o["op"] == "telegram.revoke":
                o["args"]["origin_checked"] = origin
        self.jobs[job]["ops"] = ops
        return {"view": _view(ops)}

    async def resolve_read(self, job: int, origin: str, uses: list[str] | None = None) -> dict:
        """A watcher's read: the places from `uses`, then what the ops resolve."""
        ops = self._ops(job)
        self._add_places(ops, origin, uses)
        async with ops_device.turn(self.services, ops):
            ops = await pre_resolve(self.services, ops)
        self.jobs[job]["ops"] = ops
        return {"view": _view(ops)}

    async def resolve_write(self, job: int) -> dict:
        """A watcher's change: only what the ops resolve (no places, no time zone refresh)."""
        ops = self._ops(job)
        async with ops_device.turn(self.services, ops):
            ops = await pre_resolve(self.services, ops)
        self.jobs[job]["ops"] = ops
        return {"view": _view(ops)}

    async def prepare(self, job: int) -> dict:
        """What the owner will see is fixed: the view, and the ops' JSON text as it will be stored."""
        ops = await prepare(self.services, self._ops(job))
        self.jobs[job]["ops"] = ops
        return {"view": _view(ops), "ops": json.dumps(ops)}

    async def fact(self, job: int, what: str, index: int = 0, origin: str = "private", watcher: bool = False) -> dict:
        """Something only an integration knows, about one op of the job. Where today's code looks it up, and not otherwise."""
        o = self._ops(job)[index]
        if what == "needs_approval":  # (also refuses "never" chats)
            value = bool(needs_approval(self.services, o, origin))
        elif what == "device_check":  # (raises when the app isn't allowed at all)
            value = bool(ops_device.check(self.services, o, origin, watcher=watcher))
        else:
            value = None
        if value is not None:  # what was asked and answered: `execute` asks again in its own stretch (a stricter setting wins)
            self.jobs[job]["judged"][(what, index)] = (origin, watcher, value)
            return {"value": value}
        if what == "shares_with_others":
            return {"value": bool(await shares_with_others(self.services, o))}
        raise ToolError(f"unknown fact {what!r}")

    async def approval_size(self, job: int) -> dict:
        for o in self._ops(job):
            if o["op"] in WRITE_OPS:
                check_approval_size(o)
        return {}

    async def summarize(self, job: int) -> dict:
        return {"text": await summarize(self.services, self._ops(job), self.policy)}

    async def card(self, job: int, summary: str, who: str, outside: str | None = None, extra: list[str] = ()) -> dict:
        return {"card": cards.make_card(self._ops(job), summary, who, outside, list(extra))}

    async def hold(self, job: int) -> dict:
        """Keeps the checkout session open while the owner decides (the controller caps it at 30 minutes)."""
        o = self._ops(job)[0]
        if o["op"] in ("checkout.fill", "checkout.pay", "checkout.submit"):
            try:
                await self.services.checkout_side.client.call(
                    {"cmd": "hold", "session": o["args"]["resolved"]["session"], "until": o["args"]["resolved"]["expires"]})
            except ToolError:
                pass
        return {}

    async def finalize(self, job: int, origin: str, claimed_origin: Any = None, asker: str = "", reason: Any = None) -> dict:
        """What a request that asks needs before it is recorded: prepare, summarize, the origin line, the grant offered,
        the checkout hold, the card, the ops' JSON text. The front keeps every decision (`always_ask` drops the grants)."""
        ops = await prepare(self.services, self._ops(job))
        self.jobs[job]["ops"] = ops
        telegram = [o for o in ops if o["op"] in WRITE_OPS]
        summary = await summarize(self.services, ops, self.policy)
        actions, who = summary, None
        if origin.startswith(("group:", "watcher:", "forwarded:")):
            who = ("a social-mode conversation (Instagram/Threads content)" if origin == SOCIAL_ORIGIN
                   else "a forwarded message in your chat" if origin.startswith("forwarded:") else origin)
        elif origin == "unknown":
            if isinstance(claimed_origin, str) and claimed_origin.strip():
                who = claimed_origin
            elif telegram:
                who = "a process outside any known chat run"
        if who:
            # Not the owner typing in chat: a run that read outside content (or an unknown process).
            summary = (f"⚠ Asked for by {clean(who, 80)} while handling outside content, not by you in "
                       f"chat.\n{summary}")
        grants = grant_offer(self.services, ops, origin) if telegram else None
        if ops[0]["op"] == "checkout.fill":  # "✅ + always here": these fields on this exact site, 30 days
            r = ops[0]["args"]["resolved"]
            grants = [{"kind": "site", "origin": r["origin"], "fields": r["fields"]}]
        await self.hold(job)
        reason = clean(reason, 300) if isinstance(reason, str) and reason.strip() else None
        card = cards.make_card(ops, actions, who or asker or ("Ampi, in your chat" if origin == "private" else
                                                              "an unidentified process"), OUTSIDE if who else None)
        # A phone action approved much later would do something else than meant (an alarm for tomorrow, a timer).
        ttl = ops_phone.APPROVAL_TTL if any(o["op"] in ops_phone.WRITES | ops_device.CHANGES for o in ops) else \
            ops_connect.APPROVAL_TTL if ops[0]["op"] == "signin.connect" else None
        return {"ops": json.dumps(ops), "summary": summary, "reason": reason, "grants": _json(grants), "card": _json(card),
                "ttl": ttl, "view": _view(ops)}

    # --- R5: the duplicate guard in one step ------------------------------------------------------------------

    async def requested(self, job: int) -> dict:
        """Telegram sends: checks for a duplicate and writes the note that the request waits, without suspending (the
        caller records the request right after it, or calls `unrequested`)."""
        j = self.jobs[job] if job in self.jobs else None
        if j is None:
            raise ToolError("no such job")
        for o in j["ops"]:
            if o["op"] != "telegram.send":
                continue
            r = o["args"]["resolved"]
            side = self.services.telegram_side
            check_duplicate(side, r["chat"]["peer_id"], r["text"])
            j["notes"].append(note_requested(self.services, o))
        return {}

    async def unrequested(self, job: int) -> dict:
        j = self.jobs.get(job)
        side = self.services.telegram_side
        if j is not None and side is not None:
            for row in j["notes"]:
                side.store.forget_note(row)
            j["notes"] = []
        return {}

    # --- running ---------------------------------------------------------------------------------------------

    def _mask_reply(self, resp: dict, names: list[str], clipped: bool = False) -> dict:
        """Every reply to Ampi: card numbers and coordinates near the owner's places are masked everywhere; Maps, Wolt,
        checkout and payment replies also mask every stored personal value. (`info collect` is the one reply meant
        to carry values, after the owner approved; cards are never in it.)"""
        out = self._masked(resp, names)
        if clipped and isinstance(out.get("text"), str):
            out["text"] = clip(out["text"])  # (after masking)
        return out

    def _masked(self, resp: dict, names: list[Any]) -> dict:
        names = [n["op"] if isinstance(n, dict) else n for n in names]  # (op names, or the ops themselves)
        if any(n == "info.collect" for n in names):
            return resp
        if any(n.startswith(("checkout.", "payment.", "signin.")) for n in names):
            level = "all"
        elif any(n.startswith(("maps.", "wolt.")) for n in names):
            level = "places"  # places in the owner's city stay readable: street, full address, email, phone, names
        else:
            level = "light"
        jpeg = resp.pop("jpeg", None) if any(n == "device.screenshot" for n in names) else None
        if jpeg is not None:  # a picture can't be masked (cards show at most their last digits on screens)
            return {**self._mask_obj(resp, level), "jpeg": jpeg}
        file = resp.pop("file", None) if any(n == "gmail.download" for n in names) else None
        masked = self._mask_obj(resp, level)
        if file is None:
            return masked
        # What is in it can't be masked; what is said about it is.
        return {**masked, "file": {**self._mask_obj({k: v for k, v in file.items() if k != "data"}, level),
                                   "data": file.get("data")}}

    def _locations(self) -> list[tuple[float, float]]:
        vault = getattr(self.services.checkout_side, "vault", None)
        locs = vault.locations() if vault is not None else []
        env_home = getattr(self.services, "env_home", None)
        if env_home:
            ll = latlng(env_home)
            if ll:
                locs.append((ll["latitude"], ll["longitude"]))
        return locs

    def _mask_obj(self, obj: Any, level: str | None) -> Any:
        """Masks every string in a reply. light: the stored card numbers (not every Luhn-valid run: chat ids and
        timestamps look like that) and coordinates of the owner's places; places/all: personal values too."""
        side = self.services.checkout_side
        mask_any = getattr(side, "mask_any", None)
        vault = getattr(side, "vault", None)
        card_numbers = vault.card_numbers() if vault is not None else []
        locs = self._locations()

        def one(t: str) -> str:
            if mask_any is not None and level != "light":
                t = mask_any(t, level=level)
            t = mask_cards(t, card_numbers)
            return mask_coords(t, locs) if locs else t

        def walk(x: Any) -> Any:
            if isinstance(x, str):
                return one(x)
            if isinstance(x, list):
                return [walk(v) for v in x]
            if isinstance(x, dict):
                return {k: walk(v) for k, v in x.items()}
            return x
        return walk(obj)

    async def mask(self, obj: Any, level: str | None = None, redacted: bool = False) -> dict:
        """`redacted`: first take out the secrets the service holds. `level` None: nothing else (an error that isn't a
        ToolError); "light", "places" or "all" otherwise."""
        def red(x: Any) -> Any:
            if isinstance(x, str):
                return redact(x)
            if isinstance(x, list):
                return [red(v) for v in x]
            if isinstance(x, dict):
                return {k: red(v) for k, v in x.items()}
            return x
        if redacted:
            obj = red(obj)
        return {"value": obj if level is None else self._mask_obj(obj, level)}

    async def mask_reply(self, reply: dict, ops: list[str], clipped: bool = False) -> dict:
        """The level of the ops (names), then the clip of a social run."""
        return {"reply": _json(self._mask_reply(_json(reply), list(ops), clipped))}

    async def now(self) -> dict:
        """The checkout side's clock (the front's expiry of checkout requests reads it; time.time() in production)."""
        side = self.services.checkout_side
        return {"now": float(side.clock() if side is not None else time.time())}

    async def execute(self, job: int | None = None, stored: str | None = None, mode: str | None = None,
                      approval_id: int | None = None, mask: dict | None = None) -> dict:
        """Runs a job (once) or stored ops. mode `auto`: nobody was asked (sets `auto` on Telegram writes, which the daily
        caps, the duplicate re-check and the notice of an unasked send depend on); `approved`: the owner answered
        (`approval_id` is handed to ops that hand something back later). `mask`: {"clip": bool} also returns the finished
        reply, masked by the level of the ops."""
        if mode not in MODES:
            raise ToolError("bad mode")
        if (job is None) == (stored is None):
            raise ToolError("a job or stored ops")
        if job is not None:
            j = self.jobs.get(job)
            if j is None:
                raise ToolError("no such job")
            if j["done"]:
                raise ToolError("that job was executed already")
            j["done"] = True
            ops = j["ops"]
        else:
            ops = json.loads(stored)
        if mode == "approved":
            if not isinstance(approval_id, int) or isinstance(approval_id, bool):
                raise ToolError("approval_id")
            for o in ops:  # ops that hand something back to Ampi later (info.reveal) key it by the request
                o["args"]["approval_id"] = approval_id
        if not self._have_modes and any(o["op"] in ops_device.CHANGES for o in ops):
            raise ToolError("Ampi's phone isn't ready yet; try again shortly")
        ops_flow.check_busy(self.services, ops)  # (a scenario may have started since the caller looked)
        judged = self.jobs[job]["judged"] if job is not None else {}
        telegram = [o for o in ops if o["op"] in WRITE_OPS]
        async with ops_device.turn(self.services, ops):  # (first: the owner's settings are judged after the waiting)
            if mode == "auto" and telegram:
                for o in telegram:
                    o["args"]["resolved"]["auto"] = True
                # One automatic write at a time, so the caps can't be raced past; a short wait keeps the caller's
                # deadline, and a request that never got its turn sent nothing.
                try:
                    await asyncio.wait_for(self._tg_lock.acquire(), TG_LOCK_WAIT)
                except asyncio.TimeoutError:
                    raise Busy(BUSY_TEXT) from None
                try:
                    self._rejudge(ops, mode, judged)
                    ok, text, extra = await run_ops(self.services, ops)
                finally:
                    self._tg_lock.release()
            else:
                self._rejudge(ops, mode, judged)
                ok, text, extra = await run_ops(self.services, ops)
        reply = {"ok": ok, "text": text, **extra} if ok else {"ok": False, "error": text}
        del extra
        return {"success": ok, "text": text,
                "reply": self._mask_reply(_plain(reply), [o["op"] for o in ops], bool(mask.get("clip")))
                if mask is not None else _plain(reply)}

    def _rejudge(self, ops: list[dict], mode: str, judged: dict) -> None:
        """Right before the ops run, in the same stretch (no await since): what the owner's settings said when the front
        was told is said again, and a stricter answer refuses. `auto`: the facts the front was given for this job (the
        device's mode, whether a Telegram write asks, a site's standing permission); `approved`: an app on the phone made
        stricter since the owner was asked."""
        s = self.services
        if mode == "approved":
            for o in ops:
                if o["op"] in ops_device.WRITES and s.device_side is not None:
                    ops_device.check(s, o, "private")
            return
        for (what, index), (origin, watcher, was) in judged.items():
            o = ops[index]
            now = bool(needs_approval(s, o, origin)) if what == "needs_approval" else \
                bool(ops_device.check(s, o, origin, watcher=watcher))
            if now and not was:  # (a watcher's True, which the keeper's grant went past, stays True: nothing changed)
                raise ToolError("the owner's settings changed just now, so this one needs an answer; try again")
        for o in ops:
            r = o["args"].get("resolved") or {}
            if o["op"] == "checkout.fill" and r.get("granted") and not (
                    s.checkout_side is not None and s.checkout_side.vault.granted(r["origin"], r["fields"])):
                raise ToolError("the owner's permission for this site is gone, so this one needs an answer; try again")

    # --- after the answer -------------------------------------------------------------------------------------

    async def device_check(self, stored: str) -> dict:
        """The stored ops: an app on Ampi's phone made stricter (the hub's Phone page) since it was asked."""
        self._rejudge(json.loads(stored), "approved", {})
        return {}

    async def drop(self, stored: str) -> dict:
        ops_attach.drop(self.services, json.loads(stored))
        return {}

    async def sweep(self, keep: list[str] = ()) -> dict:
        ops_attach.sweep_kept(self.services, set(keep))
        return {}

    async def grant(self, grants: list[dict]) -> dict:
        """A standing permission, from the stored request (never from the button): a site (30 days) or Telegram chats."""
        s = self.services
        if grants and grants[0].get("kind") == "site":
            g = grants[0]
            s.checkout_side.vault.grant(g["origin"], g["fields"])
            return {"kind": "site"}
        if s.telegram_side is not None:
            for g in grants:
                s.telegram_side.store.grant(int(g["peer_id"]), g["action"], g["title"])
            return {"kind": "telegram"}
        return {"kind": None}

    async def notice(self, text: str, where: list | None = None) -> dict:
        side = self.services.telegram_side
        if side is None:
            return {"stored": False}
        side.store.notice(text, tuple(where) if where else None)
        return {"stored": True}

    async def unsent_notices(self) -> dict:
        side = self.services.telegram_side
        return {"notices": side.store.unsent_notices() if side is not None else []}

    async def report_texts(self, name: str, rows: list[dict]) -> dict:
        return {"texts": report.texts(name, rows)}

    async def resolve_routes(self, entries: list[dict]) -> dict:
        return {"entries": _json(await resolve_routes(self.services, entries))}

    async def checkout_session(self, status: bool = True) -> dict:
        """The checkout browser's session (a watcher may only use the one it opened). Refuses when there is no browser."""
        side = self.services.checkout_side
        if side is None:
            raise ToolError("the checkout browser isn't set up")
        return {"status": _json(await side.client.call({"cmd": "status"})) if status else {}}

    async def vault_facts(self, uses: list[str], entries: list[str]) -> dict:
        """The vault's canonical names for a watcher's `uses`, and when each named entry was created."""
        side = self.services.checkout_side
        vault = side.vault if side is not None else None
        created = {}
        for name in entries:
            e = vault.entry(name) if vault is not None else None
            created[name] = float(e.get("created") or 0) if e else None
        return {"vault": vault is not None,
                "canonical": [u if "." not in u or vault is None else vault.canonical(u) for u in uses],
                "created": created}

    async def email_items(self, ids: list[str], hiding: dict | None = None) -> dict:
        """Who and what, before anything happens to them. `hiding`: {"op", "now"}: also the check that an AI step can't make
        mail like this disappear unseen (it can only refuse)."""
        items = await perms.email_items(self.services, ids)
        if hiding is not None:
            perms.check_hiding(hiding["op"], items, ids, hiding["now"])
        return {"items": _json(items)}

    async def phone_ask(self, kind: str, body: dict) -> dict:
        data, _ = await ops_phone.ask(self.services, kind, body)
        return {"data": _json(data)}

    # --- what the hub's pages need from the integrations ------------------------------------------------------

    async def hub_accounts(self) -> dict:
        s = self.services

        def on(v: Any) -> str:
            return "on" if v else "off"

        def row(what: str, now: Any, where: str) -> dict:
            return {"what": what, "now": str(now), "where": where}
        return {"rows": [
            row("Todoist", on(s.todoist_client), "server: /home/ampitools/env"),
            row("Gmail", on(s.gmail_client and s.gmail_client.auth.configured()), "server: ampi-tools gmail-login"),
            row("YouTube", s.youtube_client.status() if s.youtube_client else "off", "server: ampi-tools youtube-login"),
            row("Google Calendar, Contacts, Drive, Sheets, Docs",
                s.google_client.status() if getattr(s, "google_client", None) else "off",
                "server: ampi-tools google-login [--write]"),
            row("Instagram session", on(s.igweb_client and s.igweb_client.configured()), "server: ampi-tools instagram-session"),
            row("Threads session", on(s.thweb_client and s.thweb_client.configured()), "server: ampi-tools threads-session"),
            row("Phone and saved logins", "see the app", "the companion app; server: ampi-phone"),
        ]}

    async def hub_rules(self) -> dict:
        """The rows of "What Ampi may do" that come from the integrations' own settings."""
        s = self.services
        side, tg = s.checkout_side, s.telegram_side

        def row(what: str, now: Any, where: str) -> dict:
            return {"what": what, "now": str(now), "where": where}
        rules = []
        if tg is not None:
            rules += [row("Telegram chats Ampi may write to", len(tg.rules.allow), "server: config.toml [telegram]"),
                      row("Telegram permissions for 30 days", len(tg.store.grants()), "ask Ampi: telegram permissions"),
                      row("Telegram chats never", len(tg.rules.never), "server: config.toml [telegram]")]
        if side is not None:
            rules += [row("Sites that may be filled without asking", len(side.vault.grants()), "Telegram: /info"),
                      row("Payment limits", f"{side.rules.max_amount} {side.rules.currency} per purchase, "
                                            f"{side.rules.max_per_day} a day", "server: config.toml [payment]")]
        return {"rows": rules}

    async def flows(self) -> dict:
        from . import hub_data
        return {"flows": hub_data.flows_of(self.services)}

    async def given(self) -> dict:
        """The standing permissions of Telegram and of sites (the watchers' are the keeper's)."""
        out = []
        tg, side = self.services.telegram_side, self.services.checkout_side
        for g in tg.store.grants() if tg is not None else []:
            out.append({"kind": "telegram", "key": [g["peer_id"], g["action"]],
                        "what": f"{g['action']} in {g['title']} as you", "until": g["expires"]})
        for g in side.vault.grants() if side is not None else []:
            out.append({"kind": "site", "key": [g["origin"], g["fields"]], "what": f"fill {g['fields']} on {g['origin']}",
                        "until": g["expires"]})
        return {"given": out}

    async def revoke(self, kind: str, key: list) -> dict:
        """Takes away a standing permission (the vault and the Telegram store have one writer: here)."""
        s = self.services
        n = 0
        if kind == "telegram":
            n = s.telegram_side.store.revoke(key[0], str(key[1]))
        elif kind == "site":
            db = s.checkout_side.vault.db
            n = db.execute("DELETE FROM grants WHERE origin=? AND fields=?", (str(key[0]), str(key[1]))).rowcount
            db.commit()
        return {"changed": n}

    async def phone_known(self) -> dict:
        side = self.services.device_side
        return {"known": _json(side.known_apps) if side is not None else []}

    # --- personal info in the dashboard (docs/adr/0002): the vault, the Maps lookup and the secrets are here ----------
    # The front decides whether the pages may have it (closed while approvals need the owner's fingerprint) and asks
    # before the call. A card's number and CVC go in and never come out: the view has the last four digits. Nothing in
    # here logs or quotes a value: an unexpected error crosses as a fixed text, with no cause.

    async def _info(self, call: Any, *args: Any) -> dict:
        try:
            out = call(self, *args)
            return await out if asyncio.iscoroutine(out) else out
        except (ToolError, asyncio.CancelledError):
            raise
        except Exception:
            log.error("a personal info call failed (%s)", call.__name__)  # (no traceback: it would carry the values)
            raise RuntimeError("the personal info call failed") from None

    async def info_show(self) -> dict:
        return await self._info(hub_info.show)

    async def info_save(self, req: dict) -> dict:
        """Adds an entry or replaces one as a whole. A new address waits here for Google Maps (8 s): the entry and the
        revision are read before and compared again by the write itself, in the same stretch as the write."""
        return await self._info(hub_info.save, req)

    async def info_delete(self, entry: Any, rev: Any) -> dict:
        return await self._info(hub_info.delete, {"entry": entry, "rev": rev})

    # --- answers that only pass through (the front checks who asks) ---------------------------------------------

    async def answer(self, cmd: str, request: dict) -> dict:
        return {"reply": await self._answer(cmd, request)}

    async def _answer(self, cmd: str, request: dict) -> dict:
        s = self.services
        if cmd == "home.timezone":
            # Only the bridge (schedules); Ampi never asks for it.
            side = s.checkout_side
            tz = side.vault.home().get("timezone") if side is not None else None
            return {"ok": True, "timezone": tz}
        if cmd in ("info.overview", "info.revoke_grant"):
            # /info in the owner's Telegram chat (through the bridge): masked entries, and removing site grants.
            side = s.checkout_side
            if side is None:
                raise ToolError("personal info isn't set up")
            if cmd == "info.revoke_grant":
                origin, fields = request.get("origin"), request.get("fields")
                if not isinstance(origin, str) or not isinstance(fields, str):
                    raise ToolError("origin and fields")
                n = side.vault.db.execute("DELETE FROM grants WHERE origin=? AND fields=?", (origin, fields)).rowcount
                return {"ok": True, "removed": n}
            return {"ok": True, "lines": side.vault.masked(),
                    "grants": [{"origin": r["origin"], "fields": r["fields"], "expires": r["expires"]}
                               for r in side.vault.grants()]}
        if cmd == "social.sessions":
            # Which web sessions exist (no names, no state): the instagram/threads commands pick their ops by it.
            return {"ok": True, **{k: bool(c is not None and c.configured()) for k, c in (
                ("instagram", s.igweb_client), ("threads", s.thweb_client))}}
        if cmd == "notices.ack":
            if s.telegram_side is not None:
                s.telegram_side.store.ack_notice(request["id"])
            return {"ok": True}
        if cmd == "device.quiet":
            # The bridge, before it handles anything from the owner: how long since Ampi last acted on its phone
            # (where the owner's Telegram may be signed in).
            side = s.device_side
            return {"ok": True, "since": side.quiet_for() if side is not None else None,
                    "last": side.last_act or None if side is not None else None, "configured": side is not None}
        if cmd == "telegram.protect":
            ids = request["ids"]
            if s.telegram_side is not None:
                store: TelegramStore = s.telegram_side.store
                store.set_protected(ids, request.get("complete") is not False)
                bots = request.get("bots")
                if isinstance(bots, list) and all(isinstance(i, int) and not isinstance(i, bool) for i in bots):
                    store.add_own_bots(bots)  # tg-reader hears it from keep_telling_tg_reader
            return {"ok": True}
        raise ToolError(f"unknown command {cmd!r}")


# What may be called over the link (link.py): the methods above, by name.
CALLS = frozenset({
    "validate", "adopt", "end", "checks", "free", "busy", "meta_check", "add_places", "resolve_run", "resolve_read",
    "resolve_write", "prepare", "fact", "approval_size", "summarize", "card", "hold", "finalize", "requested",
    "unrequested", "mask", "mask_reply", "now", "execute", "device_check", "drop", "sweep", "grant", "notice",
    "unsent_notices", "report_texts", "resolve_routes", "checkout_session", "vault_facts", "email_items", "phone_ask",
    "hub_accounts", "hub_rules", "flows", "given", "revoke", "phone_known", "answer", "device_modes", "start",
    "info_show", "info_save", "info_delete",
})
