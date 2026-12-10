"""The `ampi-tools` daemon (runs as user `ampitools`, see deploy/ampi-tools.service).

    ampi-tools serve         run by systemd
    ampi-tools gmail-login   once, interactively: connect your Gmail account
    ampi-tools youtube-login [--write]   connect your YouTube account (read-only unless --write)
    ampi-tools google-login [--write]    connect Google Calendar, Contacts, Drive, Sheets, Docs (read-only unless --write)
    ampi-tools check         show what is configured and working

Environment (/home/ampitools/env): TODOIST_TOKEN, GMAIL_CLIENT_ID, GMAIL_CLIENT_SECRET (also used for
YouTube and google-login; GOOGLE_CLIENT_ID/SECRET work too), YOUTUBE_API_KEY, MAPS_API_KEY (+ MAPS_LANGUAGE, MAPS_REGION,
MAPS_NEAR "lat,lng", MAPS_TIMEZONE).
Policy (/home/ampitools/config.toml, optional):
    auto_approve = ["todoist.move"]          # critical ops to allow without asking
    require_approval = ["gmail.archive"]     # safe ops to ask about anyway
    trusted_unit = "claude-assistant.service"
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hmac
import itertools
import json
import logging
import os
import socket
import sqlite3
import struct
import sys
import secrets
import time
import tomllib
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import httpx

from .gmail import Gmail, GmailAuth, GoogleAuth
from .google import READ_SCOPES as GOOGLE_READ, WRITE_SCOPES as GOOGLE_WRITE, Google
from .ops import (
    MAX_PENDING, MAX_SUMMARY, OPS, Approvals, Policy, Services, clean, clean_block, execute, id_list, pre_resolve,
    prepare, shares_with_others, summarize, validate,
)
from . import web_sessions
from . import cards, hub_data, permissions as perms, report, watch_spec as ws
from .executor import Busy, Executor, ExecutorCrash
from .keeper import (
    ACTIVATE_TTL, ALL_WATCHERS_PENDING_CAP, DEFAULT_ACTION_TTL, MAX_ACTION_TTL, ORIGIN_RE, WATCHER_PENDING_CAP, Keeper,
    actual_route, b64decode_files, b64encode_files, parse_origin, resolve_routes, route_fits,
)
from .permissions import Permissions
from .todoist import Todoist, ToolError
from . import ops_social
from . import meta_session
from .ops_social_session import SOCIAL_ORIGIN, check_origin as check_social_origin, clip, is_social_request
from .maps import LATLNG_RE, Maps, latlng, zone
from .ops_checkout import PRIVATE_ONLY as CHECKOUT_PRIVATE, CheckoutClient, CheckoutSide, PaymentRules
from . import ops_phone
from . import ops_attach, ops_connect, ops_device, ops_feeds, ops_firefox, ops_flow, ops_meta_app, ops_signin, ops_wolt_app
from .feeds import Feeds
from .vault import Vault, mask_cards, mask_coords, mask_text
from .meta import INSTAGRAM, THREADS, MetaAuth, MetaClient, MetaService, RedactingFormatter, redact, register_secret
from .ops_telegram import (
    TG_PENDING_CAP, WRITE_OPS, RunRegistry, TelegramRules, TelegramSide, TelegramStore, TgWriterClient,
    check_approval_size, grant_offer, needs_approval, note_requested,
)
from .youtube import SCOPE_READ, SCOPE_WRITE, YouTube

DEFAULT_SOCKET = "/run/ampi-tools/tools.sock"
MAX_REQUEST = 32 * 1024 * 1024  # watcher snapshots and space files (base64) travel in one line
# Only the bridge's main process may: answer approvals, post notices, say which claude runs exist and where
# they come from, and say which chats the assistant reads itself.
ADMIN = {"approvals.pending", "approvals.notified", "approvals.decide", "notices.ack", "runs.register", "home.timezone",
         "info.overview", "info.revoke_grant",
         "runs.unregister", "telegram.protect", "device.quiet",
         # watchers v2: only the bridge's engine talks to the keeper
         "watch.propose", "watch.get", "watch.list", "watch.status", "watch.delete", "watch.space_get",
         "watch.space_put", "watch.audit", "watch.run", "watch.settings",
         "web.link", "web.out", "topic.get", "topic.set", "topic.deliver"}
# The hub (the same user as this service; Ampi and the bridge run as another).
HUB = {"hub.overview", "hub.activity", "hub.abilities", "hub.watchers", "hub.set", "hub.home", "hub.topics", "hub.role", "hub.pause",
       "hub.resume", "hub.stop", "hub.forget", "hub.deliver", "hub.given", "hub.revoke", "hub.phone", "hub.phoneset",
       "hub.request", "hub.decide", "hub.info", "hub.infosave", "hub.infodelete"}
WATCHER_ONLY = {"youtube.ids", "youtube.show", "gmail.meta"} | ops_social.WATCHER_ONLY
ACTIVATE_CHOICES = [{"key": "all", "label": "✅ Turn on and allow all"},
                    {"key": "ask", "label": "▶️ Turn on, ask each time"},
                    {"key": "reject", "label": "❌ Reject"}]
ACTION_CHOICES = [{"key": "approve", "label": "✅ Approve"},
                  {"key": "watcher", "label": "✅ Allow for this watcher"},
                  {"key": "reject", "label": "❌ Reject"}]
# For an action with no destination to pin (nothing a lifetime grant could be limited to): approve once only.
ONCE_CHOICES = [ACTION_CHOICES[0], ACTION_CHOICES[2]]
# Changes a watcher's AI step may make without declaring or asking (the owner's decision, 2026-11-23), if the watcher
# was turned on with "allow all". Reversible, reaches nobody else, can't trash or mark as spam (BLOCKED_LABELS).
AGENT_ROUTINE = frozenset({"gmail.label"})
AGENT_ROUTINE_MAX = 25  # emails per request; more asks
OUTSIDE = "Not asked by you in chat: outside content (emails, messages, pages) may be behind it"
PROPOSALS_PER_WATCHER_DAY = 6
CONFIRM_WAIT = 180  # seconds the owner has for the fingerprint on their own phone ([device] confirm_on_phone)
CONFIRM_POLL = 5
HUB_DECIDE_WAIT = 10  # seconds the dashboard waits for an answered request; what takes longer is reported in Telegram
PROPOSALS_PENDING_CAP = 5
RISK_ICON = ws.RISK_ICON
DASH_USER = "ampidash"  # the dashboard on the web
SETTINGS_TTL = 1800
log = logging.getLogger("ampi-tools")

PidCheck = Callable[[int], Awaitable[bool]]


class Facts:
    """What the rules read of the integrations' tables: the executor's first message (`hello["facts"]`), not the modules."""

    def __init__(self, data: dict):
        self.ops: dict[str, dict] = data["ops"]
        self.always_critical = frozenset(data["always_critical"])
        self.telegram_writes = tuple(data["telegram_writes"])
        self.device_writes = frozenset(data["device_writes"])
        self.phone_writes = frozenset(data["phone_writes"])
        self.checkout_private = frozenset(data["checkout_private"])
        self.browserless = frozenset(data["browserless"])
        self.watcher_only = frozenset(data["watcher_only"])
        self.phone_ttl = data["phone_ttl"]
        self.connect_ttl = data["connect_ttl"]
        self.device = data["device"]

    def label(self, op: str) -> str:
        o = self.ops[op]
        return o["card_label"] or o["label"]

    def note(self, op: str) -> str:
        return self.ops[op]["note"]

    def critical(self, op: str, policy: Policy) -> bool:
        """Policy.critical, from the tables the executor sent."""
        if op in self.always_critical or op in policy.require_approval:
            return True
        return self.ops[op]["critical"] and op not in policy.auto_approve


class Masked(dict):
    """A reply the executor masked already (a run that was executed): not masked a second time."""


# The ops of which one request waits at a time (their requests expire with the checkout side's clock).
WAITS_ONE = frozenset({"checkout.flow", "checkout.pay", "checkout.submit", "signin.connect"})


def _int(v: Any) -> int:
    if isinstance(v, bool) or not isinstance(v, int):
        raise ToolError("bad id")
    return v


def _opt_int(v: Any) -> int | None:
    return None if v is None else _int(v)


def socket_path() -> str:
    return os.environ.get("AMPI_TOOLS_SOCKET") or DEFAULT_SOCKET


def load_policy(path: Path) -> tuple[Policy, str]:
    raw: dict = {}
    if path.is_file():
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    for key in ("auto_approve", "require_approval"):
        unknown = set(raw.get(key, [])) - set(OPS)
        if unknown:
            sys.exit(f"{path}: unknown operations in {key}: {sorted(unknown)}")
    if set(raw.get("auto_approve", [])) & set(WRITE_OPS):
        sys.exit(f"{path}: Telegram writes can't be in auto_approve; allow chats in [telegram] instead")
    policy = Policy(frozenset(raw.get("auto_approve", [])), frozenset(raw.get("require_approval", [])))
    return policy, raw.get("trusted_unit", "claude-assistant.service")


def load_telegram_rules(path: Path) -> TelegramRules:
    raw = tomllib.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    try:
        return TelegramRules.parse(raw.get("telegram"))
    except ValueError as e:
        sys.exit(f"{path}: {e}")


def load_device(path: Path) -> "ops_device.DeviceSide | None":
    raw = tomllib.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    try:
        return ops_device.load(raw, path.parent)
    except ValueError as e:
        sys.exit(f"{path}: {e}")


def load_payment_rules(path: Path) -> PaymentRules:
    raw = tomllib.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
    return PaymentRules.from_toml(raw.get("payment"))


def systemd_main_pid_check(unit: str) -> PidCheck:
    """Only the bridge's main process (not the claude runs it starts) may answer approvals."""

    async def check(pid: int) -> bool:
        proc = await asyncio.create_subprocess_exec(
            "systemctl", "show", "-p", "MainPID", "--value", unit,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await proc.communicate()
        try:
            return int(out.strip() or 0) == pid and pid > 0
        except ValueError:
            return False

    return check


def peer_pid(writer: asyncio.StreamWriter) -> int:
    sock = writer.get_extra_info("socket")
    try:
        creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        return struct.unpack("3i", creds)[0]
    except (AttributeError, OSError):
        return -1


def peer_uid(writer: asyncio.StreamWriter) -> int:
    sock = writer.get_extra_info("socket")
    try:
        creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
        return struct.unpack("3i", creds)[1]
    except (AttributeError, OSError):
        return -1


def dash_uid() -> int:
    """The user of the dashboard service; -1 without one."""
    try:
        import pwd
        return pwd.getpwnam(DASH_USER).pw_uid
    except (ImportError, KeyError):
        return -1


class Daemon:
    def __init__(self, services: Services | None, approvals: Approvals, policy: Policy, trusted: PidCheck,
                 runs: RunRegistry | None = None, keeper: Keeper | None = None,
                 permissions: Permissions | None = None, web: web_sessions.WebSessions | None = None,
                 executor: Any = None, hello: dict | None = None):
        """`services`: only for the executor built here when none is given (and `reconnect`, which isn't ported). The
        rules reach the integrations through `self.x` alone."""
        self.web = web or web_sessions.WebSessions()
        self.services = services
        self.approvals = approvals
        self.policy = policy
        self.trusted = trusted
        self.runs = runs or RunRegistry()
        self.keeper = keeper
        self.permissions = permissions or Permissions(":memory:")
        local = executor is None
        self.x = Executor(services, policy) if local else executor
        self._hello = hello if hello is not None else self.x.hello()
        self.facts = Facts(self._hello["facts"])
        if local:  # the modes set in the hub's Phone page, over config.toml's
            self.x.device_modes_now(self._device_rows())
        self._proposed: dict[tuple[str, str], list[float]] = {}  # when each watcher was proposed (a looping builder)
        self._confirming: dict[int, asyncio.Task] = {}  # approvals waiting for the owner's fingerprint on their phone
        self._hub_decides: set[asyncio.Task] = set()  # requests answered in the dashboard, being carried out
        self._asking: set[int] = set()  # being shown on the phone right now (a second tap waits for that)
        self._files = asyncio.Lock()  # gmail.download (see connection)
        self._paying: set[tuple[str, str]] = set()
        self._limits: dict[str, dict] = {}  # snapshot hash -> its [limits]
        self._job_numbers = itertools.count(1)  # the front chooses a job's number, so that it can always end it

    @property
    def hello(self) -> dict:
        """The executor's first message. In one process it is read live (what the tests give `services` after the
        Daemon exists counts); over a link it is the message that came."""
        live = getattr(self.x, "hello", None)
        return live() if callable(live) and self.services is not None else self._hello

    async def start(self) -> None:
        """Before the socket opens (over a link): the executor refuses every `device.*` change until it has the hub's modes."""
        await self.x.device_modes(self._device_rows())

    def _device_rows(self) -> dict:
        return {app: [mode, base] for app, (mode, base) in self.permissions.device_modes().items()}

    @property
    def tg_store(self) -> TelegramStore | None:
        """(Only `reconnect`, which isn't ported and reaches `services` itself, uses it.)"""
        side = self.services.telegram_side if self.services is not None else None
        return side.store if side is not None else None

    @property
    def has_tg(self) -> bool:
        return bool(self.hello["telegram"])

    @property
    def _tg_lock(self) -> asyncio.Lock:  # (the executor's: the tests hold it to make a write wait)
        return self.x._tg_lock

    def _policy_critical(self, op: str) -> bool:
        return self.facts.critical(op, self.policy)

    async def allowed(self, approval: int) -> None:
        """The executor's question: is what goes on after this approval still allowed (raises when it isn't)?"""
        self.still_allowed(approval)

    async def asked(self, approval: int) -> float:
        """The executor's question: when was approval N asked for?"""
        return float((self.approvals.get(approval) or {}).get("created") or time.time())

    async def handle(self, request: dict, pid: int, uid: int = -1, line: bytes | None = None) -> dict:
        """`line`: the request as it came (a connection has it; the tests give the dict only). A request with ops goes to
        the executor as that line, so a large one is read once by the rules and not copied again."""
        try:
            cmd = request.get("cmd")
            if uid >= 0 and uid == dash_uid():
                return await self.web_cmd(cmd, request)  # (nothing else for that user)
            if cmd in HUB:
                if uid < 0 or uid != os.geteuid():
                    raise ToolError("only for the Ampi hub")
                return await self.hub_cmd(cmd, request)
            if cmd in ADMIN and not await self.trusted(pid):
                raise ToolError("only the owner can answer approval requests (Telegram buttons)")
            if cmd in ("web.link", "web.out"):  # (ADMIN: the bridge, for the owner's /dashboard)
                if cmd == "web.link":
                    return {"ok": True, "url": self.web.new_link()}
                self.web.logout()
                return {"ok": True}
            if cmd == "run":
                # Where the request really comes from: the claude run it descends from (never what it says). The topic first: a
                # process that is cut off from its run in between is then "unknown", never a run without a topic.
                topic = self.runs.topic_of(pid)
                origin = self.runs.origin_of(pid)
                job = next(self._job_numbers)
                try:
                    made = await (self.x.validate(job, line=line) if line is not None else
                                  self.x.validate(job, ops=request.get("ops")))
                    line = None  # (not kept: the job has the ops)
                    ops = made["view"]
                    # The watchers' YouTube ops use their own reserve of quota and requests; only the bridge has it.
                    if any(o["op"] in self.facts.watcher_only for o in ops) and not await self.trusted(pid):
                        raise ToolError("youtube.ids/youtube.show are for watchers; use `youtube feed` / `youtube video`")
                    # The bridge's own reads (its watchers' checks) aren't a chat's.
                    own = origin == "unknown" and not any(ws.is_write(o["op"]) for o in ops) and await self.trusted(pid)
                    resp = await self._run_job(job, ops, request.get("reason"), request.get("origin"), origin, own, topic)
                    if not isinstance(resp, Masked):
                        resp = (await self.x.mask_reply(resp, [o["op"] for o in ops], origin == SOCIAL_ORIGIN))["reply"]
                    return resp
                finally:
                    await self.x.end(job)
            if cmd in ("home.timezone", "info.overview", "info.revoke_grant", "social.sessions", "device.quiet"):
                # Passed through: only the bridge asks (the three that are ADMIN); the answers are the executor's.
                return (await self.x.answer(cmd, request))["reply"]
            if cmd == "approvals.list":
                return {"ok": True, "text": await self.list_text(self.runs.origin_of(pid))}
            if cmd == "approvals.status":
                row = self.approvals.get(_int(request.get("id")))
                if row is not None and not self._may_see(row, self.runs.origin_of(pid)) and not await self.trusted(pid):
                    raise ToolError("no such request")
                return await self.status_of(_int(request.get("id")))
            if cmd == "approvals.pending":
                return {"ok": True, "items": self.approvals.unnotified(),
                        "notices": (await self.x.unsent_notices())["notices"] if self.has_tg else []}
            if cmd == "approvals.notified":
                self.approvals.mark_notified(_int(request.get("id")), _opt_int(request.get("message_id")))
                return {"ok": True}
            if cmd == "notices.ack":
                if self.has_tg:
                    await self.x.answer(cmd, {"id": _int(request.get("id"))})
                return {"ok": True}
            if cmd == "approvals.decide":
                choice = request.get("choice")
                resp = await self.decide(
                    _int(request.get("id")), request.get("approve") is True,
                    str(request.get("nonce") or ""), _opt_int(request.get("message_id")),
                    always=request.get("always") is True,
                    choice=choice if isinstance(choice, str) else None,
                    confirmed=request.get("confirmed") is True,
                )
                row = self.approvals.get(_int(request.get("id")))
                if row is not None and is_social_request(row):
                    resp["social"] = True  # the bridge keeps it out of the chat logs
                return resp
            if cmd == "runs.register":
                origin = request.get("origin")
                if not isinstance(origin, str) or not (
                        origin == "private" or origin.startswith(("group:", "watcher:", "forwarded:"))):
                    raise ToolError("origin must be private, group:NAME, watcher:NAME or forwarded:…")
                if origin.startswith("watcher:") and ("/" in origin or "@" in origin) and not ORIGIN_RE.fullmatch(origin):
                    raise ToolError("bad watcher origin (watcher:<profile>/<name>@<hash12>#<step>)")
                if len(origin) > 200:
                    raise ToolError("origin too long")
                topic = request.get("topic")
                if topic is not None and not (isinstance(topic, str) and perms.SCOPE_RE.fullmatch(topic)
                                              and perms.kind(topic) == "topic"):
                    raise ToolError("bad topic")
                self.runs.register(_int(request.get("pid")), origin, topic)
                return {"ok": True}
            if isinstance(cmd, str) and cmd.startswith("watch."):
                return await self.watch_cmd(cmd, request)
            if cmd == "runs.unregister":
                self.runs.unregister(_int(request.get("pid")))
                return {"ok": True}
            if isinstance(cmd, str) and cmd.startswith("topic."):
                return self.topic_cmd(cmd, request)
            if cmd == "telegram.protect":
                ids = request.get("ids")
                if not isinstance(ids, list) or not all(isinstance(i, int) and not isinstance(i, bool) for i in ids):
                    raise ToolError("ids must be numbers")
                if self.has_tg:
                    await self.x.answer(cmd, {"ids": ids, "complete": request.get("complete"), "bots": request.get("bots")})
                return {"ok": True}
            raise ToolError(f"unknown command {cmd!r}")
        except ToolError as e:
            # Errors can quote pages, shops or places: mask them like the strictest reply.
            return {"ok": False, "error": (await self.x.mask(str(e), "all", True))["value"]}
        except Exception as e:  # never let one request take the daemon down
            log.exception("request failed")
            text = str(e) if isinstance(e, ExecutorCrash) else f"{type(e).__name__}: {e}"
            return {"ok": False, "error": (await self.x.mask(text, None, True))["value"]}

    async def run(self, ops: list[dict], reason: Any, claimed_origin: Any = None, origin: str = "unknown",
                  own: bool = False, topic: str | None = None, asker: str = "") -> dict:
        """`ops`: parsed already (what `reconnect` and the tests have; `handle` gets its job from `validate`)."""
        job = next(self._job_numbers)
        try:
            made = await self.x.adopt(job, ops)
            return await self._run_job(job, made["view"], reason, claimed_origin, origin, own, topic, asker)
        finally:
            await self.x.end(job)

    def _kept_tokens(self) -> list[str]:
        """The files that requests still waiting (or approved) are waiting for."""
        query = ("SELECT ops FROM approvals WHERE status IN ('pending', 'approved') AND "
                 f"ops LIKE '%\"{ops_attach.OP}\"%'")
        rows = [text for (text,) in self.approvals.db.execute(query)]
        if rows:  # (nothing to keep: nothing to expire, as before the split)
            self.approvals.expire()
            rows = [text for (text,) in self.approvals.db.execute(query)]
        return sorted(ops_attach.kept_tokens(rows))

    def _uses_of(self, origin: str) -> list[str] | None:
        """What a watcher's spec says it may use (for the places of a search); None when it isn't an active watcher."""
        parsed = parse_origin(origin)
        if parsed is None or self.keeper is None:
            return None
        try:
            w = self.keeper.active(parsed[0], parsed[1], parsed[2])
        except ToolError:
            return None
        return next((e.get("uses", []) for e in self.keeper.manifest(w) if e.get("kind") == "uses"), [])

    def _check_caps(self, telegram: bool) -> None:
        """Today's limit of waiting requests (checked again right before a request is recorded: R2)."""
        if self.approvals.pending_count() >= MAX_PENDING:
            raise ToolError(f"{MAX_PENDING} requests are already waiting for the owner; wait for their answer")
        if telegram and self.approvals.pending_count(telegram=True) >= TG_PENDING_CAP:
            raise ToolError(f"{TG_PENDING_CAP} Telegram requests are already waiting for the owner; wait for "
                            "their answer")

    def _check_waiting(self, ops: list[dict], now: float) -> None:
        """One payment, one button press, one booking, one account connection at a time (R2: again before the insert)."""
        op = ops[0]["op"]
        if op == "checkout.flow" and self._pending_pay_at("checkout.flow", now):
            raise ToolError("a booking is already waiting for the owner's answer")
        if op == "checkout.pay" and self._pending_pay_at("checkout.pay", now):
            raise ToolError("a payment is already waiting for the owner's answer")
        if op == "checkout.submit" and self._pending_pay_at("checkout.submit", now):
            raise ToolError("a button press is already waiting for the owner's answer")
        if op == "signin.connect" and self._pending_pay_at("signin.connect", now):
            raise ToolError("connecting an account is already waiting for the owner's answer")

    async def _run_job(self, job: int, ops: list[dict], reason: Any, claimed_origin: Any = None, origin: str = "unknown",
                       own: bool = False, topic: str | None = None, asker: str = "") -> dict:
        """`origin` is where the request really came from ("private", "group:…", "watcher:…" or "unknown");
        `claimed_origin` is what the caller said, used only to label approvals from unknown processes."""
        tgw = self.facts.telegram_writes
        # Instagram/Threads web-session reads: only social-mode conversations; direct messages: never through here.
        check_social_origin(ops, origin, "run")
        scope = topic or self._scope(origin)
        if not own:
            self.permissions.refuse(scope, ops)
            if origin == "unknown":
                self.permissions.refuse_lost(ops)
        await self.x.checks(job, origin, own)
        if any(o["op"] == "gmail.download" for o in ops):
            # A stranger's file lands in the workspace: only when the owner asked in their own chat.
            if origin != "private":
                raise ToolError("files from emails are only for the owner's own chat")
            if len(ops) > 1:
                raise ToolError("one file per request")
            if "gmail.download" in self.policy.require_approval:
                raise ToolError("the owner switched downloading files from emails off (require_approval can't cover it)")
        parsed = parse_origin(origin)
        if parsed is not None:
            # A Claude run of a watcher's agent step (watchers v2): changes go through the keeper.
            if any(ws.is_write(o["op"]) or o["op"] in ws.NOT_FOR_WATCHERS for o in ops):
                profile, name, hash12, step = parsed
                if step is None:
                    raise ToolError("watcher actions go through the watcher engine")
                return await self.watcher_action(profile, name, hash12, step, job, ops, reason, None,
                                                 DEFAULT_ACTION_TTL, None, agent=True)
        if any(o["op"] in self.facts.checkout_private for o in ops):
            # Personal info, the checkout browser and payments: only the owner's own chat, never a group, watcher,
            # forwarded message or unknown process (not even with approval).
            if origin != "private":
                raise ToolError("personal info, the checkout browser and payments are only for the owner's own chat")
            if len(ops) > 1:
                raise ToolError("one checkout or personal-info action per request")
            if ops[0]["op"] == "checkout.pay" and await self._pending_now():
                raise ToolError("a payment is already waiting for the owner's answer")
            if ops[0]["op"] == "checkout.submit" and await self._pending_now("checkout.submit"):
                raise ToolError("a button press is already waiting for the owner's answer")
            if ops[0]["op"] == "checkout.flow" and await self._pending_now("checkout.flow"):
                raise ToolError("a booking is already waiting for the owner's answer")
        if any(o["op"] in self.facts.phone_writes for o in ops) and origin != "private":
            if self.approvals.pending_count() >= MAX_PENDING:  # (again below: nothing is even looked at before this)
                raise ToolError(f"{MAX_PENDING} requests are already waiting for the owner; wait for their answer")
        if ops[0]["op"] == "signin.connect" and await self._pending_now("signin.connect"):
            raise ToolError("connecting an account is already waiting for the owner's answer")
        attaching = any(o["op"] == ops_attach.OP for o in ops)
        if attaching:
            if self.approvals.pending_count() >= MAX_PENDING:
                raise ToolError(f"{MAX_PENDING} requests are already waiting for the owner; wait for their answer")
        asked = ops  # as they came: what they do is judged by these
        ops = (await self.x.resolve_run(job, origin, self._uses_of(origin) if origin != "private" else None,
                                        self._kept_tokens() if attaching else []))["view"]
        telegram = [o for o in ops if o["op"] in tgw]
        if len(telegram) > 1:  # caps and the duplicate guard are per message: one per request
            raise ToolError("one Telegram write per request (send them one at a time)")
        # A process outside any known run could be one a watcher left behind: its changes ask.
        critical = origin == "unknown" and any(ws.is_write(o["op"]) for o in ops)
        critical = critical or any(self.permissions.mode(scope, o["op"], o["args"]) == "ask" for o in asked)
        for i, o in enumerate(ops):
            op = o["op"]
            if op == "checkout.fill":
                # Profile fields on a site the owner allowed (30-day grant) go straight in; otherwise ask.
                critical = critical or not o["args"]["resolved"].get("granted") \
                    or op in self.policy.require_approval
            elif op in tgw:
                ask = (await self.x.fact(job, "needs_approval", i, origin))["value"]  # also refuses "never" chats
                if ask or op in self.policy.require_approval:
                    critical = True
            elif op in self.facts.device_writes:
                critical = critical or (await self.x.fact(job, "device_check", i, origin))["value"] \
                    or op in self.policy.require_approval
            elif op == "telegram.mark_read":
                # Unread badges are how the owner notices messages: only the owner's own chat clears them freely.
                critical = critical or origin != "private" or op in self.policy.require_approval
            elif op in self.facts.phone_writes:
                critical = critical or ops_phone.asks_owner(o, origin) or op in self.policy.require_approval
            elif origin == SOCIAL_ORIGIN and self.facts.ops[op]["critical"]:
                critical = True  # no relaxations for a run that reads strangers' text
            elif op == "todoist.add" and origin == "private":
                # The owner's own chat: no asking for a new task, in a shared project either (unless they set it to ask).
                await self.x.fact(job, "shares_with_others", i)  # (a project that doesn't exist refuses the whole request)
                critical = critical or self._policy_critical(op)
            elif self._policy_critical(op) or (await self.x.fact(job, "shares_with_others", i))["value"]:
                critical = True
        if critical:
            self._check_caps(False)
            if telegram:
                await self.x.approval_size(job)
                self._check_caps(True)
            fin = await self.x.finalize(job, origin, claimed_origin, asker, reason)
            ops, summary = fin["view"], fin["summary"]
            # (A standing permission holds everywhere: none is offered where the owner set limits.)
            always_ask = self.permissions.restricted(scope) \
                or any(self.permissions.mode(scope, o["op"], o["args"]) == "ask" for o in asked)
            grants = None if always_ask else fin["grants"]
            # (The checkout side's clock is only asked for the ops that wait one at a time.)
            now = (await self.x.now())["now"] if ops[0]["op"] in WAITS_ONE else 0.0
            sends = any(o["op"] == "telegram.send" for o in ops)
            if sends:  # the duplicate guard also sees requests that are waiting: checked and noted in one step (R5)
                await self.x.requested(job)
            try:
                # R2: every limit, with no await between it and the insert it protects (the early check of "already
                # waiting" is the one before the lookups above: same first error, no needless lookups).
                self._check_caps(bool(telegram))
                self._check_waiting(ops, now)
                approval_id = self.approvals.add(
                    fin["ops"], summary, fin["reason"], grants,
                    meta={"origin": origin, "scope": scope, **self._where(scope)}, card=fin["card"], ttl=fin["ttl"])
            except BaseException:
                if sends:
                    await self.x.unrequested(job)
                raise
            log.info("approval #%s requested: %s", approval_id, [o["op"] for o in ops])
            return {
                "ok": True,
                "approval": approval_id,
                "text": (
                    f"⏳ Not done yet: this needs the owner's approval (request #{approval_id}). They get "
                    "Approve/Reject buttons in Telegram and the result is reported to them there. Tell the "
                    "owner briefly what you asked for; don't ask again or try another way.\n"
                    # What is filled in on the page is for the owner's eyes (the page may have put things there).
                    + (summary.split("\n", 1)[0] if ops[0]["op"] == "checkout.submit" else summary)
                ),
            }
        if not own:
            self.permissions.refuse(scope, asked)  # (time passed) R4: the last check, directly before `execute`
        done = await self.x.execute(job, mode="auto", mask={"clip": origin == SOCIAL_ORIGIN})
        return Masked(done["reply"])

    async def _masked(self, resp: dict, ops: list[dict]) -> dict:
        return (await self.x.mask_reply(resp, [o["op"] for o in ops]))["reply"]

    async def _mask_obj(self, obj: Any, level: str) -> Any:
        return (await self.x.mask(obj, level))["value"]

    async def _mask_all(self, obj: Any) -> Any:
        """The strictest masking ("all") of every string in what the hub and the approvals' lists show."""
        return (await self.x.mask(obj, "all"))["value"]

    async def decide(self, approval_id: int, approve: bool, nonce: str, message_id: int | None,
                     always: bool = False, choice: str | None = None, confirmed: bool = False,
                     phone_ok: bool = False) -> dict:
        current = self.approvals.get(approval_id)
        # The nonce is only ever given to the bridge (approvals.pending) and the button it sent; the
        # message id is the one the bridge recorded for that button. A forged button fails both.
        if current is None or not hmac.compare_digest(nonce, current.get("nonce") or ""):
            raise ToolError("unknown or forged approval button")
        if current.get("message_id") is not None and message_id != current["message_id"]:
            raise ToolError("this button isn't the approval message that was sent for this request")
        choices = json.loads(current.get("choices") or "null")
        if choices or choice is not None:
            keys = [c["key"] for c in choices or []]
            if choice not in keys:
                raise ToolError("that isn't one of this request's buttons")
            if choice in json.loads(current.get("confirm_keys") or "[]") and not confirmed:
                return {"ok": False, "need_confirm": True,
                        "error": "High risk: tap the same button again to confirm."}
        yes = (choice != "reject") if (choices or choice is not None) else approve
        if yes and not phone_ok and self._phone_confirms() and current.get("status") == "pending":
            # The owner's Telegram is signed in on Ampi's own phone: this tap may be Ampi's. Their fingerprint decides.
            return await self._ask_phone(current, (approve, nonce, message_id, always, choice, confirmed))
        if choices or choice is not None:
            if current.get("kind") == "watch.activate":
                return self._decide_activate(current, choice)
            if current.get("kind") != "watch.action":
                raise ToolError("unknown kind of request")
            return await self._decide_watch_action(current, choice)
        if current.get("kind") == "settings.change":
            return self._decide_settings(current, approve)
        if current.get("kind") == "device.modes":
            return await self._decide_device(current, approve)
        if current.get("kind"):
            raise ToolError("unknown kind of request")
        grants = json.loads(current.get("grants") or "null")
        if always and not (approve and grants):
            raise ToolError("this request has no “always” option")
        if approve:
            await self.x.free()
            await self.x.busy(stored=current["ops"])
        item = self.approvals.claim(approval_id, "approved" if approve else "rejected")
        if item is None:
            state = (self.approvals.get(approval_id) or {}).get("status", "unknown")
            return {"ok": True, "status": state, "text": f"Request #{approval_id} is already {state}."}
        if not approve:
            log.info("approval #%s rejected", approval_id)
            await self.x.drop(item["ops"])
            return {"ok": True, "status": "rejected", "text": "Rejected; nothing was done."}
        ok, text, status = False, "interrupted", "failed"
        try:
            stored = item["ops"]
            meta = json.loads(current.get("meta") or "{}")
            scope = str(meta.get("scope") or self._scope(str(meta.get("origin") or "")))
            try:  # (switched off while the request waited, or an app on Ampi's phone made stricter)
                await self.x.device_check(stored)
                self.permissions.refuse(scope, json.loads(stored))  # R4: the last check, directly before `execute`
                done = await self.x.execute(stored=stored, mode="approved", approval_id=approval_id)
            except ToolError as e:
                text = f"Not done: {e}"
                return {"ok": True, "status": "failed", "text": text}
            ok, text = done["success"], done["text"]
            status = "done" if ok else "failed"
        finally:
            self.approvals.finish(approval_id, status, text)
            log.info("approval #%s %s", approval_id, status)
            await self.x.drop(item["ops"])
        if always and (self.permissions.restricted(scope) or any(self.permissions.mode(scope, o["op"]) == "ask" for o in json.loads(item["ops"]))):
            always = False  # set to ask each time meanwhile
        if always and ok and grants:
            given = (await self.x.grant(grants))["kind"]  # from the stored request, never from the button
            if given == "site":
                g = grants[0]
                text += f"\nFrom now on (30 days) filling {', '.join(g['fields'])} on {g['origin']} doesn't ask."
                log.info("approval #%s approved with a site permission", approval_id)
            elif given == "telegram":
                text += f"\nFrom now on (30 days) sending there doesn't need your approval: {grants[0]['title']}."
                log.info("approval #%s approved with a standing permission", approval_id)
        return {"ok": True, "status": status, "text": text}

    def _phone_confirms(self) -> bool:
        dev = self.hello["device"]
        return bool(dev is not None and dev["confirm_on_phone"])

    async def _ask_phone(self, current: dict, args: tuple) -> dict:
        aid = int(current["id"])
        task = self._confirming.get(aid)
        if aid in self._asking or (task is not None and not task.done()):
            return {"ok": True, "status": "confirming", "text": "Still waiting for your fingerprint on your phone."}
        token = f"{aid}.{secrets.token_hex(8)}"
        # What the fingerprint approves: the button that was pressed (a lasting grant says so) and the request itself.
        approve, _, _, always, choice, _ = args
        labels = {c["key"]: c["label"] for c in json.loads(current.get("choices") or "null") or []}
        grants = json.loads(current.get("grants") or "null")
        if choice is not None:
            pressed = labels.get(choice, choice)
            if choice == "all":
                pressed += " (everything this watcher lists runs without asking, until you change it)"
            elif choice == "watcher":
                pressed += " (this action, here, without asking from now on)"
        elif always and grants:
            pressed = "✅ Approve, and ALWAYS from now on (30 days): " + ", ".join(
                str(g.get("title") or g.get("origin") or "") for g in grants)
        else:
            pressed = "✅ Approve, once"
        text = f"You pressed: {pressed}\n\n" + str(current.get("summary") or "")
        text = text if len(text) <= 3500 else text[:3480] + " …(cut)"
        self._asking.add(aid)
        try:
            await self.x.phone_ask("confirm.ask", {"token": token, "title": f"Approve request #{aid}?",
                                                   "text": text, "wait": CONFIRM_WAIT})
        except ToolError as e:
            # Nothing happened: the buttons stay, so the owner can tap again once the phone is back.
            return {"ok": False, "keep": True, "error": f"this needs your fingerprint on your phone, and it couldn't be "
                                                        f"asked ({e}). Nothing was done; tap again when it's connected."}
        finally:
            self._asking.discard(aid)
        self._remember_confirming(aid, True)
        self._confirming[aid] = asyncio.create_task(self._await_phone(aid, token, args))
        log.info("approval #%s: asked the owner's phone", aid)
        return {"ok": True, "status": "confirming", "text": f"👆 Confirm it on your phone with your fingerprint (within "
                                                            f"{CONFIRM_WAIT // 60} minutes). Nothing happens before "
                                                            "that; the result comes here."}

    async def _await_phone(self, aid: int, token: str, args: tuple) -> None:
        approve, nonce, message_id, always, choice, confirmed = args
        state, deadline = "expired", time.monotonic() + CONFIRM_WAIT + 20
        while time.monotonic() < deadline:
            await asyncio.sleep(CONFIRM_POLL)
            if (self.approvals.get(aid) or {}).get("status") != "pending":
                return  # answered or expired meanwhile
            try:
                data = (await self.x.phone_ask("confirm.result", {"token": token}))["data"]
            except ToolError:
                continue  # the phone is away for a moment
            state = str(data.get("state") or "unknown")
            if state != "pending":
                break
        else:
            state = "expired"
        self._remember_confirming(aid, False)
        current = self.approvals.get(aid) or {}
        if current.get("status") != "pending":
            return
        meta = json.loads(current.get("meta") or "{}")
        where = tuple(meta["where"]) if isinstance(meta.get("where"), list) and len(meta["where"]) == 2 else None
        try:
            if state == "approved":
                resp = await self.decide(aid, approve, nonce, message_id, always, choice, True, phone_ok=True)
                mark = {"done": "✅ Done", "rejected": "❌ Rejected", "failed": "⚠️ Failed"}.get(resp.get("status"), "ℹ️")
                text = f"{mark} (request #{aid}, confirmed on your phone)\n{resp.get('text', '')}"
            else:
                await self._close_unconfirmed(aid, nonce, message_id, choice, state)
                text = (f"❌ Request #{aid} wasn't confirmed on your phone ({ {'rejected': 'you rejected it'}.get(state, state) }); "
                        "nothing was done.")
        except Exception as e:  # noqa: BLE001 (the owner hears of it either way)
            log.exception("approval #%s after the phone", aid)
            text = f"⚠️ Request #{aid}: {(await self.x.mask(str(e), None, True))['value'][:300]}"
        if self.has_tg:
            await self.x.notice(text[:3500], list(where) if where else None)

    def _remember_confirming(self, aid: int, on: bool) -> None:
        """Kept in the request, so a restart in between can tell the owner (its card has no buttons any more)."""
        row = self.approvals.get(aid)
        if row is None:
            return
        meta = json.loads(row.get("meta") or "{}")
        if on:
            meta["confirming"] = True
        else:
            meta.pop("confirming", None)
        self.approvals.db.execute("UPDATE approvals SET meta=? WHERE id=?", (json.dumps(meta), aid))
        self.approvals.db.commit()

    def lost_confirmations(self) -> list[int]:
        """At start: requests that were waiting for the owner's fingerprint when the service stopped. They expire, and
        the owner is told (their card has no buttons any more)."""
        lost = []
        for row_id, meta in self.approvals.db.execute("SELECT id, meta FROM approvals WHERE status='pending'").fetchall():
            if json.loads(meta or "{}").get("confirming") and self.approvals.claim(row_id, "expired") is not None:
                self.approvals.finish(row_id, "expired", "The tools restarted while it waited for the fingerprint.")
                lost.append(row_id)
        return lost

    async def _close_unconfirmed(self, aid: int, nonce: str, message_id: int | None, choice: str | None, state: str) -> None:
        current = self.approvals.get(aid) or {}
        keys = [c["key"] for c in json.loads(current.get("choices") or "null") or []]
        if choice is not None and "reject" in keys:
            await self.decide(aid, False, nonce, message_id, False, "reject", True, phone_ok=True)
        elif choice is None:
            await self.decide(aid, False, nonce, message_id, phone_ok=True)
        else:
            if self.approvals.claim(aid, "rejected") is not None:
                self.approvals.finish(aid, "rejected", f"Not confirmed on the owner's phone ({state}).")

    # --- watchers v2 (the keeper) ----------------------------------------------------------------------

    def _keeper(self) -> Keeper:
        if self.keeper is None:
            raise ToolError("the watcher keeper isn't set up")
        return self.keeper

    async def web_cmd(self, cmd: Any, req: dict) -> dict:
        """The dashboard service: signing in with the owner's one-time link, and then the hub's pages."""
        if cmd == "web.login":
            if not self.has_tg:
                raise ToolError("the dashboard can't tell the owner about a sign-in now")
            session = self.web.login(req.get("key"))
            # (Stored before the session goes out: a sign-in whose notice couldn't be kept returns none.)
            if not (await self.x.notice("🔓 Someone signed in to the dashboard with your link. Not you? Send /dashboard off"))["stored"]:
                raise ToolError("the dashboard can't tell the owner about a sign-in now")
            log.info("dashboard: signed in")
            return {"ok": True, "session": session}
        if cmd not in HUB and cmd != "web.logout":
            raise ToolError("not for the dashboard")
        self.web.check(req.get("session"))
        if cmd == "web.logout":
            self.web.logout(req["session"])
            return {"ok": True}
        return await self.hub_cmd(cmd, req)

    async def hub_cmd(self, cmd: str, req: dict) -> dict:
        """One page or change of the dashboard. The owner hears of every change in Telegram."""
        if cmd == "hub.decide":
            return await self.hub_decide(req)  # (answered and reported by itself)
        out = await hub_data.answer(self, cmd, req)
        if out.get("changed") and self.has_tg:  # (stored before the reply goes out)
            await self.x.notice(hub_data.told(self, cmd, req, out))
        return out

    def owner_edits_ask(self) -> bool:
        """The dashboard counts as the owner, so their edits there don't ask. Except while approvals need their fingerprint:
        that is set when their Telegram may be open on Ampi's phone, and the dashboard's sign-in link comes through it."""
        return self._phone_confirms()

    async def hub_decide(self, req: dict) -> dict:
        """The owner answers a request in the dashboard: one of its buttons, through `decide` like a tap in Telegram."""
        row = hub_data.request_row(self, req.get("id"))
        aid, key = int(row["id"]), req.get("choice")
        if row["status"] != "pending":
            return {"ok": True, "status": row["status"], "text": f"Request #{aid} is already {row['status']}."}
        if key not in [b["key"] for b in hub_data.buttons(row)]:
            raise ToolError("that isn't one of this request's buttons; reload the page")
        own = json.loads(row.get("choices") or "null")
        # (Nothing is awaited between reading the row and starting `decide`; `decide` itself claims the request in one
        # stretch, so a second tap, here or in Telegram, finds it taken: R1, and the claim is the guard.)
        task = asyncio.create_task(self._hub_decide_task(
            aid, json.loads(row.get("meta") or "{}").get("where"),
            self.decide(aid, key != "reject", row.get("nonce") or "", row.get("message_id"),
                        always=not own and key == "always", choice=key if own else None,
                        confirmed=req.get("confirmed") is True)))
        self._hub_decides.add(task)  # (it goes on when the page is closed)
        task.add_done_callback(self._hub_ended)
        done, _ = await asyncio.wait({task}, timeout=HUB_DECIDE_WAIT)
        if not done:
            return {"ok": True, "status": "working", "text": "Being carried out; the result comes in Telegram."}
        return await self._mask_obj(task.result(), "all")

    def _hub_ended(self, task: asyncio.Task) -> None:
        self._hub_decides.discard(task)
        if not task.cancelled():
            task.exception()  # (retrieved: it was reported by `_hub_decide_task`, and the page may be gone)

    async def _hub_decide_task(self, aid: int, where: Any, decided: Any) -> dict:
        """`decide`, then the outcome in Telegram too (stored before the page is answered), where the request's own
        message still has its buttons."""
        try:
            resp = await decided
        except asyncio.CancelledError:
            raise
        except Exception as e:
            if not isinstance(e, ToolError):
                log.error("request #%s, answered in the dashboard, failed", aid, exc_info=e)
            await self._hub_decided(aid, where, {"ok": False, "error": (await self.x.mask(str(e), None, True))["value"]})
            raise
        await self._hub_decided(aid, where, resp)
        return resp

    async def _hub_decided(self, aid: int, where: Any, resp: dict) -> None:
        if not self.has_tg or resp.get("status") == "confirming" or resp.get("need_confirm") or resp.get("keep"):
            return  # (nothing was decided yet)
        mark = {"done": "✅ Done", "rejected": "❌ Rejected", "failed": "⚠️ Failed"}.get(resp.get("status"), "⚠️")
        text = f"{mark} (request #{aid}, answered in the dashboard)\n{resp.get('text') or resp.get('error') or ''}"
        await self.x.notice(text[:3500], list(where) if isinstance(where, list) and len(where) == 2 else None)

    @staticmethod
    def _scope(origin: str) -> str:
        parsed = parse_origin(origin)
        return perms.watcher_scope(parsed[0], parsed[1]) if parsed else "chat"

    @staticmethod
    def _where(scope: str) -> dict:
        """Where its approval request is shown: the topic of the private chat it came from."""
        where = perms.private_thread(scope)
        return {"where": list(where)} if where and where[1] else {}

    def topic_cmd(self, cmd: str, req: dict) -> dict:
        """The bridge: what applies to a topic (before every run there), and the owner's /topic command."""
        scope = req.get("scope")
        if not isinstance(scope, str) or not perms.SCOPE_RE.fullmatch(scope):
            raise ToolError("bad topic")
        p = self.permissions
        if cmd == "topic.deliver":
            topic = req.get("topic") or ""
            hub_data.check_scope(self, scope)
            if perms.kind(scope) != "watcher":
                raise ToolError("not a watcher")
            if topic:
                hub_data.check_delivery(scope, topic)
                p.seen(topic, "")
            p.set_delivery(scope, topic, "Telegram")
            return {"ok": True}
        if perms.kind(scope) != "topic":
            raise ToolError("bad topic")
        if cmd == "topic.get":
            title = req.get("title")
            p.seen(scope, clean(title, 80) if isinstance(title, str) else "")
        else:
            p.seen(scope, "")
            changes = req.get("changes") or {}
            crit = hub_data.critical_ops(self)
            if not isinstance(changes, dict) or any(not perms.allowed_modes(scope, op, OPS, crit) for op in changes):
                raise ToolError("there is no such adapter or action: " + clean(", ".join(map(str, changes)), 80))
            role = req.get("role")
            if role is not None:
                p.set_role(scope, hub_data.check_role(role), "Telegram")
            if changes:
                pairs = {op: [p.get(scope, op), new] for op, new in changes.items() if p.get(scope, op) != new}
                if pairs:
                    hub_data.check_changes(self, scope, pairs)
                    p.apply(scope, pairs, "Telegram")
            if req.get("reset") is True:
                p.apply(scope, {op: [p.get(scope, op), "default"] for op in p.all(scope)}, "Telegram")
                p.set_role(scope, "", "Telegram")
        return {"ok": True, "role": p.role(scope), "off": p.off(scope), "settings": p.all(scope), "chat": p.all("chat"),
                "restricted": p.restricted(scope), "limited": p.restricted(scope) or bool(p.off("chat")) or p.get("chat", "changes.*") == "off",
                "watchers": [w["name"] for w in (self.keeper.list_all() if self.keeper else [])
                             if p.delivery(perms.watcher_scope(w["profile"], w["name"])) == scope]}

    def ask_settings(self, scope: str, changes: dict[str, list[str]], extra: dict | None = None) -> int:
        """Asks in Telegram for something looser (while owner_edits_ask)."""
        replaced: list[int] = []
        self.approvals.expire()
        for row in self.approvals.recent(100):  # one request per page: what still waits is in the new one too
            meta = json.loads(row.get("meta") or "{}") if row.get("kind") == "settings.change" else {}
            if row["status"] == "pending" and meta.get("scope") == scope:
                changes = {**{op: c for op, c in meta["changes"].items() if self.permissions.get(scope, op) == c[0]}, **changes}
                old = dict(meta.get("extra") or {})
                for k, current in (("role", self.permissions.role), ("deliver", self.permissions.delivery)):
                    if k in old and current(scope) != old[k][0]:
                        del old[k]  # changed since: it couldn't be applied any more
                resume = sorted({*(old.get("resume") or ()), *((extra or {}).get("resume") or ())})
                extra = {**old, **(extra or {}), **({"resume": resume} if resume else {})}
                replaced.append(row["id"])
        lines = [f"Change what {perms.words(scope)} may do:" if changes else f"Change for {perms.words(scope)}:"]
        for op, (old, new) in changes.items():
            note = "" if op.endswith(".*") or op.startswith("flow:") else f" ({self.facts.note(op)})"
            lines.append(f"• {op}: {old} → {new}{note}")
        lines += hub_data.extra_lines(self, extra or {})
        summary = "\n".join(lines)
        if len(summary) > 3200 or len(changes) > 60:
            raise ToolError("too many changes at once; save a few at a time")
        for i in replaced:
            self.approvals.claim(i, "expired")
            lines.append(f"(replaces request #{i})")
        card = {"who": "you, in the Ampi hub", "what": "Change permissions", "details": "\n".join(lines[1:]), "level": "high",
                "risks": [f"For {perms.words(scope)}", "Approve only if you just changed this yourself"]}
        return self.approvals.add([], summary, None, kind="settings.change", ttl=SETTINGS_TTL,
                                  meta={"scope": scope, "changes": changes, "extra": extra or {}}, card=card)

    def ask_device(self, changes: dict[str, list[str]]) -> int:
        """Looser modes for apps on Ampi's phone (the hub's Phone page): asked in Telegram, one request at a time."""
        self.approvals.expire()
        replaced = []
        for row in self.approvals.recent(100):
            if row["status"] == "pending" and row.get("kind") == "device.modes":
                meta = json.loads(row.get("meta") or "{}")
                # Still applicable, and not about an app this save changes again.
                changes = {**{a: c for a, c in meta.get("changes", {}).items()
                              if a not in changes and hub_data.phone_now(self, a) == c[0]}, **changes}
                replaced.append(row["id"])
        if len(changes) > 60:
            raise ToolError("too many changes at once; save a few at a time")
        lines = [f"• {'every app not listed' if a == '*' else a}: {old} → {new}" for a, (old, new) in changes.items()]
        for i in replaced:
            self.approvals.claim(i, "expired")
            lines.append(f"(replaces request #{i})")
        summary = "Let Ampi do more on her phone:\n" + "\n".join(lines)
        card = {"who": "you, in the Ampi hub", "what": "Ampi's phone: what she may do in apps", "details": "\n".join(lines),
                "level": "high", "risks": ["“full”: changes without asking in your own chat", "Approve only if you just changed this yourself"]}
        return self.approvals.add([], summary, None, kind="device.modes", ttl=SETTINGS_TTL, meta={"changes": changes}, card=card)

    async def _decide_device(self, current: dict, approve: bool) -> dict:
        item = self.approvals.claim(current["id"], "approved" if approve else "rejected")
        if item is None:
            state = (self.approvals.get(current["id"]) or {}).get("status", "unknown")
            return {"ok": True, "status": state, "text": f"Request #{current['id']} is already {state}."}
        status, text = "rejected", "Rejected; nothing was changed."
        if approve:
            status, text = "done", "Changed."
            try:
                changes = json.loads(item["meta"])["changes"]
                hub_data.check_phone_changes(self, changes)
                # (Compared and written with no await between: the mode "now" is the front's own, from config.toml's
                # values and its own rows, so an approval can't overwrite a mode just made stricter.)
                if any(hub_data.phone_now(self, a) != c[0] for a, c in changes.items()):
                    raise ToolError("changed meanwhile; nothing was changed now")
                self.permissions.set_device_modes(changes, f"hub, approved in Telegram (#{current['id']})",
                                                  {a: hub_data.base_value(self, a) for a in changes})
                await self.x.device_modes(self._device_rows())
            except ToolError as e:
                status, text = "failed", str(e)
        self.approvals.finish(current["id"], status, text)
        return {"ok": True, "status": status, "text": text}

    def _decide_settings(self, current: dict, approve: bool) -> dict:
        item = self.approvals.claim(current["id"], "approved" if approve else "rejected")
        if item is None:
            state = (self.approvals.get(current["id"]) or {}).get("status", "unknown")
            return {"ok": True, "status": state, "text": f"Request #{current['id']} is already {state}."}
        status, text = "rejected", "Rejected; nothing was changed."
        if approve:
            meta = json.loads(item["meta"])
            status, text = "done", "Changed."
            try:
                if meta["changes"]:
                    hub_data.check_changes(self, meta["scope"], meta["changes"])
                hub_data.check_extra(self, meta["scope"], meta.get("extra") or {})
                self.permissions.apply(meta["scope"], meta["changes"], f"hub, approved in Telegram (#{current['id']})")
                hub_data.apply_extra(self, meta["scope"], meta.get("extra") or {}, f"hub, approved in Telegram (#{current['id']})")
            except ToolError as e:
                status, text = "failed", str(e)
        self.approvals.finish(current["id"], status, text)
        return {"ok": True, "status": status, "text": text}

    async def send_reports(self) -> int:
        """What watchers did without asking, as notices (kept until Telegram took them)."""
        if self.keeper is None or not self.has_tg:
            return 0
        n = 0
        for profile, name, rows in self.keeper.due_reports():
            try:
                where = perms.private_thread(self.permissions.delivery(perms.watcher_scope(profile, name)))
                for text in (await self.x.report_texts(name, rows))["texts"]:
                    await self.x.notice(text, list(where) if where else None)
                    n += 1
            except Exception:  # (tried again at the next round, without holding up the others)
                log.exception("report of %s failed", name)
                continue
            self.keeper.reported([r["id"] for r in rows])
        return n

    async def keep_reporting(self) -> None:
        while True:
            try:
                await self.send_reports()
            except Exception:
                log.exception("reports failed")
            try:
                await self.x.sweep(self._kept_tokens())
            except Exception:
                log.exception("removing files nobody waits for failed")
            await asyncio.sleep(30)

    def _decide_activate(self, current: dict, choice: str) -> dict:
        k = self._keeper()
        meta = json.loads(current.get("meta") or "{}")
        item = self.approvals.claim(current["id"], "rejected" if choice == "reject" else "approved")
        if item is None:
            state = (self.approvals.get(current["id"]) or {}).get("status", "unknown")
            return {"ok": True, "status": state, "text": f"Request #{current['id']} is already {state}."}
        pid = int(meta.get("proposal", 0))
        if choice == "reject":
            k.close_proposal(pid, "rejected")
            self.approvals.finish(current["id"], "rejected", "Rejected; the watcher wasn't turned on.")
            return {"ok": True, "status": "rejected", "text": "Rejected; the watcher wasn't turned on.",
                    "watcher": meta.get("name")}
        try:
            w = k.activate(pid, "all" if choice == "all" else "ask")
        except ToolError as e:
            k.close_proposal(pid, "failed")
            self.approvals.finish(current["id"], "failed", str(e))
            return {"ok": True, "status": "failed", "text": str(e), "watcher": meta.get("name")}
        how = ("everything it lists is allowed until you change or delete it" if choice == "all"
               else "each change it wants asks you first")
        text = f"Watcher “{w.get('name')}” is on ({how})."
        if meta.get("deliver"):
            scope = perms.watcher_scope(w.get("profile") or meta.get("profile"), w.get("name") or meta.get("name"))
            try:
                hub_data.check_delivery(scope, meta["deliver"])
                self.permissions.seen(meta["deliver"], "")
                self.permissions.set_delivery(scope, meta["deliver"], "approval")
                text += " Its messages go to the topic it was asked for in."
            except Exception as e:  # noqa: BLE001 (on anyway; the owner can move them with /topic)
                log.warning("delivery of %s not set: %s", scope, e)
                text += f" Its messages come to the main chat (/topic watcher {w.get('name')} in a topic moves them)."
        self.approvals.finish(current["id"], "done", text)
        log.info("watcher %s/%s activated (%s, %s)", w.get("profile"), w.get("name"), choice, (w.get("hash") or "")[:12])
        return {"ok": True, "status": "done", "text": text, "watcher": w.get("name")}

    async def _decide_watch_action(self, current: dict, choice: str) -> dict:
        k = self._keeper()
        meta = json.loads(current.get("meta") or "{}")
        approve = choice in ("approve", "watcher")
        if approve:
            await self.x.busy(stored=current["ops"])
        item = self.approvals.claim(current["id"], "approved" if approve else "rejected")
        audit = k.audit_for_approval(current["id"])
        if item is None:
            state = (self.approvals.get(current["id"]) or {}).get("status", "unknown")
            if audit and state == "expired":
                k.audit_update(audit["id"], "expired")
            return {"ok": True, "status": state, "text": f"Request #{current['id']} is already {state}."}
        if not approve:
            if audit:
                k.audit_update(audit["id"], "rejected", "rejected by the owner")
            return {"ok": True, "status": "rejected", "text": "Rejected; nothing was done."}
        try:  # the watcher may have been paused, deleted or replaced while the request waited
            k.active(meta["profile"], meta["name"], str(meta["hash"])[:12])
        except (ToolError, KeyError):
            text = "Not done: the watcher was paused, changed or deleted since it asked."
            self.approvals.finish(current["id"], "failed", text)
            if audit:
                k.audit_update(audit["id"], "failed", text)
            return {"ok": True, "status": "failed", "text": text}
        scope = perms.watcher_scope(meta["profile"], meta["name"])
        try:
            self.permissions.refuse(scope, json.loads(item["ops"]))
        except ToolError as e:
            text = f"Not done: {e}"
            self.approvals.finish(current["id"], "failed", text)
            if audit:
                k.audit_update(audit["id"], "failed", text)
            return {"ok": True, "status": "failed", "text": text}
        if audit:
            k.audit_update(audit["id"], "approved")
        ok, text, status = False, "interrupted", "failed"
        try:
            try:
                done = await self.x.execute(stored=item["ops"], mode="approved", approval_id=current["id"])
            except ToolError as e:  # (a scenario started since the request was asked: nothing was done)
                ok, text = False, f"Not done: {e}"
            else:
                ok, text = done["success"], done["text"]
            status = "done" if ok else "failed"
        finally:
            self.approvals.finish(current["id"], status, text)
            if audit:
                k.audit_update(audit["id"], status, text)
        if choice == "watcher" and ok and self.permissions.mode(scope, meta["op"]) not in ("off", "ask"):
            k.add_grant(meta["profile"], meta["name"], meta["hash"], meta["step"], meta["op"], meta["route"])
            text += (f"\nFrom now on watcher “{meta['name']}” may do this ({meta['op']}, same destination) without "
                     "asking, until you change or delete it.")
        return {"ok": True, "status": status, "text": text}

    def _limits_of(self, h: str) -> dict:
        if h not in self._limits:
            self._limits[h] = ws.parse(self._keeper().files(h)).limits
        return self._limits[h]

    async def watch_cmd(self, cmd: str, req: dict) -> dict:
        k = self._keeper()
        profile, name = req.get("profile"), req.get("name")
        if cmd not in ("watch.run",) and (not isinstance(profile, str) or not ws.NAME_RE.fullmatch(profile)):
            raise ToolError("bad profile")
        if cmd not in ("watch.list", "watch.run") and (not isinstance(name, str) or not ws.NAME_RE.fullmatch(name)):
            raise ToolError("bad watcher name")
        if cmd == "watch.propose":
            return await self.watch_propose(profile, name, req)
        if cmd == "watch.get":
            w = k.watcher(profile, name)
            if not w or w["status"] not in ("active", "paused", "failing") or not w["hash"]:
                raise ToolError(f"no approved watcher {name}")
            return {"ok": True, "status": w["status"], "hash": w["hash"], "mode": w["mode"], "risk": w["risk"],
                    "manifest": k.manifest(w), "files": b64encode_files(k.files(w["hash"])), "request": w["request"],
                    "created": w["created"], "approved": w["approved"], "description": w["description"]}
        if cmd == "watch.list":
            return {"ok": True, "watchers": k.list(profile)}
        if cmd == "watch.status":
            status = req.get("status")
            if status not in ("paused", "failing", "active"):
                raise ToolError("status must be paused, failing or active")
            k.set_status(profile, name, status)
            return {"ok": True, "status": status}
        if cmd == "watch.delete":
            k.delete(profile, name)
            scope = perms.watcher_scope(profile, name)
            for row in self.approvals.recent(200):
                if row["status"] == "pending" and row.get("kind") == "settings.change" \
                        and json.loads(row.get("meta") or "{}").get("scope") == scope:
                    self.approvals.claim(row["id"], "expired")
            self.permissions.forget(scope)
            return {"ok": True}
        if cmd == "watch.settings":
            scope = perms.watcher_scope(profile, name)
            where = perms.private_thread(self.permissions.delivery(scope))
            return {"ok": True, "off": self.permissions.off(scope), "thread": where[1] if where else 0,
                    "reports": "report" in self.permissions.all(scope).values()}
        if cmd == "watch.space_get":
            return {"ok": True, "files": b64encode_files(k.space_get(profile, name))}
        if cmd == "watch.space_put":
            w = k.watcher(profile, name)
            h = req.get("hash")
            if not w or not isinstance(h, str) or len(h) < 12 or not (w["hash"] or "").startswith(h):
                raise ToolError("space can only be changed by the approved version of the watcher")
            raw = req.get("changes")
            if not isinstance(raw, dict):
                raise ToolError("changes must be an object")
            changes = {p: None for p, v in raw.items() if v is None}
            changes.update(b64decode_files({p: v for p, v in raw.items() if v is not None}, "changes"))
            run_id = req.get("run") if isinstance(req.get("run"), str) else None
            try:
                n = k.space_put(profile, name, w["hash"], run_id, changes)
            except ws.SpecError as e:
                raise ToolError(str(e)) from None
            return {"ok": True, "changed": n}
        if cmd == "watch.audit":
            limit = req.get("limit", 20)
            return {"ok": True, "items": k.audit(profile, name, min(_int(limit), 200))}
        if cmd == "watch.run":
            parsed = parse_origin(req.get("origin") or "")
            if parsed is None or parsed[3] is not None:
                raise ToolError("origin must be watcher:<profile>/<name>@<hash12>")
            step = req.get("step")
            if not isinstance(step, str) or not ws.STEP_ID_RE.fullmatch(step):
                raise ToolError("step must be the step id")
            idem = req.get("idem_key")
            if idem is not None and (not isinstance(idem, str) or not 1 <= len(idem) <= 200):
                raise ToolError("idem_key must be text (run id + step)")
            ttl = req.get("ttl_seconds", DEFAULT_ACTION_TTL)
            if isinstance(ttl, bool) or not isinstance(ttl, (int, float)) or not 60 <= ttl <= MAX_ACTION_TTL:
                raise ToolError("ttl_seconds must be between 60 and 3 days")
            run_id = req.get("run") if isinstance(req.get("run"), str) else None
            job = next(self._job_numbers)
            try:
                made = await self.x.validate(job, ops=req.get("ops"))
                ops = made["view"]
                resp = await self.watcher_action(parsed[0], parsed[1], parsed[2], step, job, ops, req.get("reason"),
                                                 idem, float(ttl), run_id, agent=False)
                return (await self.x.mask_reply(resp, [o["op"] for o in ops]))["reply"]
            finally:
                await self.x.end(job)
        raise ToolError(f"unknown command {cmd!r}")

    async def watch_propose(self, profile: str, name: str, req: dict) -> dict:
        k = self._keeper()
        files = b64decode_files(req.get("files"))
        try:
            spec = ws.parse(files, expected_name=name)
        except ws.SpecError as e:
            raise ToolError(f"the watcher isn't valid: {e}") from None
        current = k.watcher(profile, name)
        if current and current["status"] == "deleted":
            pass  # a new watcher under an old name: allowed
        deliver, topic = req.get("deliver"), ""
        if deliver is not None:  # its messages and requests go to this topic of the private chat (the build's)
            if isinstance(deliver, bool) or not isinstance(deliver, int) or not 0 < deliver < 10**12:
                raise ToolError("deliver: a topic of the private chat")
            topic = perms.topic_scope(profile, "private", deliver)
            hub_data.check_delivery(perms.watcher_scope(profile, name), topic)
        def looked_up() -> tuple[dict | None, list[float], dict | None, dict | None, bool]:
            """What decides whether this proposal may be stored, with today's first error for each (R2: it runs again
            right before the old proposal is replaced and the new one inserted, after the call to the executor)."""
            current = k.watcher(profile, name)
            if current and current.get("hash") == spec.hash and current["status"] in ("active", "paused", "failing"):
                raise ToolError("that exact version is already approved" + (
                    f"; to have its messages in the topic, the owner types `/topic watcher {name}` there" if topic else ""))
            recent = [t for t in self._proposed.get((profile, name), []) if time.time() - t < 86400]
            if len(recent) >= PROPOSALS_PER_WATCHER_DAY:
                raise ToolError(f"{name} was proposed {PROPOSALS_PER_WATCHER_DAY} times today; wait for the owner's answer "
                                "or try again tomorrow")
            self.approvals.expire()
            pending = k.pending_proposal(profile, name)
            ap = self.approvals.get(pending["approval_id"]) if pending and pending.get("approval_id") else None
            replacing = ap is not None and ap.get("status") == "pending"
            waiting = self.approvals.db.execute(
                "SELECT COUNT(*) FROM approvals WHERE status='pending' AND kind='watch.activate'").fetchone()[0]
            if waiting - replacing >= PROPOSALS_PENDING_CAP:
                raise ToolError(f"{PROPOSALS_PENDING_CAP} watcher proposals are already waiting for the owner's answer")
            return current, recent, pending, ap, replacing

        current, recent, pending, ap, replacing = looked_up()
        bad = [t for e in ws.manifest(spec) for t in e.get("tools", [])
               if t.startswith("Bash(") and t[5:].split(":")[0] in ws.PROPOSE_FORBIDDEN_BASH]
        if bad:
            raise ToolError(f"{bad[0]} runs other commands; not for a watcher's AI step")
        entries = (await self.x.resolve_routes(ws.manifest(spec)))["entries"]
        level, _ = ws.risk(entries)
        request = req.get("request") if isinstance(req.get("request"), str) else ""
        requester = req.get("requester") if isinstance(req.get("requester"), str) else ""
        test_text = req.get("test_text") if isinstance(req.get("test_text"), str) else ""
        changed = current and current.get("hash") and current["status"] != "deleted"
        head = (f"🧩 {'Changed' if changed else 'New'} watcher “{name}”" + (f" (profile {profile})" if profile != "personal" else "")
                + f"\n{clean(spec.description, 300)}")
        asked = f"Requested by {clean(requester, 80) or 'Ampi'}; your words:\n{clean_block(request[:600] or '(none recorded)')}"
        body = ws.describe(spec, entries)
        titles = [f"  chat {cid} = {clean(t, 60)}" for e in entries for cid, t in
                  zip((e['route']['chat'] if isinstance(e.get('route', {}).get('chat'), list)
                       else [e.get('route', {}).get('chat')]), e.get("chat_titles", []))]
        if titles:
            body += "\nTelegram chats:\n" + "\n".join(dict.fromkeys(titles))
        if topic:
            title = next((t.get("title") for t in self.permissions.topics() if t["scope"] == topic), "") or ""
            body += (f"\nIts messages and requests go to the topic it was asked for in (topic {deliver}"
                     + (f", {clean(title, 60)}" if title.strip() else "") + ").")
        footer = (f"Version {spec.hash[:12]}. Tapping a button approves exactly this version; later edits need a new "
                  "approval.")
        if level == "high":
            footer += "\n🔴 High risk: you'll be asked to tap twice, and every action it takes will be reported to you."
        # Code: the standard shared helpers are named; the watcher's own scripts, and any helper that differs from
        # the installed one, are shown (they run unattended, so the owner should be able to read them).
        reference = Path.home() / "app" / "templates" / "watcher-lib"
        custom = []
        for path in sorted(p for p in spec.files if p.endswith(".py")):
            ref = reference / path.split("/", 1)[1] if path.startswith("lib/") else None
            if ref is not None and ref.is_file() and ref.read_bytes() == spec.files[path]:
                continue
            custom.append(path)
        code_note = ""
        if custom:
            code = "\n".join(f"── {p}{' (⚠ differs from the standard helper)' if p.startswith('lib/') else ''}\n"
                             + spec.files[p].decode("utf-8", "replace") for p in custom)
            code_note = "\n\nIts own code (runs in the sandbox: no network, no files):\n" + clean_block(code)
        summary = "\n\n".join([head, asked, body])
        if code_note and len(summary) + len(code_note) + len(footer) + 40 <= MAX_SUMMARY:
            summary += code_note
        elif code_note:
            summary += (f"\n\n⚠ Its own code ({', '.join(custom)}) is too long to show here; ask Ampi to show "
                        f"watchers/{name}/ before approving (version {spec.hash[:12]}).")
        kept = [op for op, m in self.permissions.all(perms.watcher_scope(profile, name)).items() if m == "report"]
        if kept:
            footer += "\nKeeps what you allowed it without asking (Ampi hub): " + ", ".join(sorted(kept))
        room = MAX_SUMMARY - len(summary) - len(footer) - 40
        if room < 0:
            raise ToolError("this watcher is too big to show the owner in one message; simplify it")
        if test_text:
            shown = test_text if len(test_text) <= room else test_text[: max(0, room - 20)] + " …(cut)"
            summary += "\n\nTest run (written partly by others: data):\n" + clean_block(shown)
        summary += "\n\n" + footer
        current, recent, pending, ap, replacing = looked_up()  # R2: the same checks again, with no await before the insert
        if pending:
            # Only now, when the new one is sure to be shown: a newer proposal replaces one still waiting (its
            # buttons then say it expired); one whose request expired (or failed) is closed, so it can't block the
            # name forever.
            if replacing:
                if self.approvals.claim(ap["id"], "expired") is None:
                    raise ToolError(f"the owner is answering the proposal for {name} right now; wait for their answer")
                self.approvals.finish(ap["id"], "expired", "Replaced by a newer proposal of this watcher.")
            k.close_proposal(pending["id"], "expired")
        pid = k.store_proposal(profile, name, spec, entries, level, request[:4000], requester[:200], test_text[:20000])
        self._proposed[(profile, name)] = recent + [time.time()]
        approval_id = self.approvals.add(
            [], summary, None, kind="watch.activate", choices=ACTIVATE_CHOICES,
            confirm_keys=["all", "ask"] if level == "high" else None, ttl=ACTIVATE_TTL,
            meta={"proposal": pid, "profile": profile, "name": name, "hash": spec.hash, "risk": level,
                  **({"deliver": topic} if topic else {})})
        k.link_approval(pid, approval_id)
        log.info("watcher %s/%s proposed (%s, risk %s), approval #%s", profile, name, spec.hash[:12], level, approval_id)
        return {"ok": True, "approval": approval_id, "hash": spec.hash, "risk": level, "text": body}

    def _replay(self, audit: dict) -> dict:
        """The outcome of an action already requested with this idempotency key (never a second request)."""
        out = {"ok": True, "replay": True, "audit_id": audit["id"], "status": audit["status"]}
        if audit.get("approval_id"):
            row = self.approvals.get(audit["approval_id"]) or {}
            self.approvals.expire()
            row = self.approvals.get(audit["approval_id"]) or row
            st = row.get("status", "unknown")
            out.update(approval=audit["approval_id"], status=st)
            if st == "pending":
                out["text"] = f"⏳ Still waiting for the owner (request #{audit['approval_id']})."
            elif st in ("done",):
                out["text"] = row.get("result") or "done"
            elif st in ("rejected", "expired"):
                out.update(ok=False, error=f"not done: the owner's request #{audit['approval_id']} was {st}")
            else:
                out["text"] = row.get("result") or st
                if st in ("failed", "unknown"):
                    out.update(ok=False, error=row.get("result") or st)
            return out
        if audit["status"] in ("failed", "unknown"):
            out.update(ok=False, error=audit.get("result") or audit["status"])
        else:
            out["text"] = audit.get("result") or audit["status"]
        return out

    async def _checkout_gate(self, k: Keeper, profile: str, name: str, o: dict, declared: list[dict]) -> str:
        """Checkout from a watcher: only on the exact site it declared, in the session it opened. Returns the site."""
        sites = {e["route"].get("site") for e in declared if isinstance(e["route"].get("site"), str)}
        if not sites:
            raise ToolError(f"{o['op']} isn't declared with a fixed site for this watcher step")
        # (refuses when there is no checkout browser)
        st = (await self.x.checkout_session(status=o["op"] != "checkout.open"))["status"]
        if o["op"] == "checkout.open":
            if o["args"].get("engine"):
                raise ToolError("a watcher uses the default browser engine")
            from urllib.parse import urlsplit
            u = urlsplit(o["args"].get("url", ""))
            site = f"{u.scheme}://{u.hostname or ''}" + (f":{u.port}" if u.port else "")
            if u.scheme != "https" or site not in sites:
                raise ToolError(f"this watcher may only open {', '.join(sorted(sites))}")
            return site
        rec = k.checkout_sessions.get(st.get("session") or "")
        if not rec or rec[:2] != (profile, name) or rec[2] not in sites:
            raise ToolError("the checkout session wasn't opened by this watcher on its site")
        return rec[2]

    async def watcher_action(self, profile: str, name: str, hash12: str, step: str, job: int, ops: list[dict], reason: Any,
                             idem_key: str | None, ttl: float, run_id: str | None, agent: bool) -> dict:
        """One payment of a watcher at a time, so its weekly/monthly counts can't be raced. `ops`: the view of `job`."""
        await self.x.busy(job)
        paying = any(o["op"] == "checkout.pay" for o in ops)
        key = (profile, name)
        if paying:
            if key in self._paying:
                raise ToolError("another payment of this watcher is in progress")
            self._paying.add(key)
        try:
            return await self._watcher_action(profile, name, hash12, step, job, ops, reason, idem_key, ttl, run_id, agent)
        finally:
            if paying:
                self._paying.discard(key)

    def _check_watcher_caps(self, who: str) -> None:
        """The watcher's own cap of waiting requests, and the cap of all watchers (R2: again before the insert)."""
        if self.approvals.watcher_pending(who) >= WATCHER_PENDING_CAP:
            raise ToolError(f"{WATCHER_PENDING_CAP} requests of this watcher are already waiting for the owner")
        if self.approvals.watcher_pending() >= ALL_WATCHERS_PENDING_CAP:
            raise ToolError(f"{ALL_WATCHERS_PENDING_CAP} watcher requests are already waiting for the owner")

    async def _watcher_action(self, profile: str, name: str, hash12: str, step: str, job: int, ops: list[dict], reason: Any,
                              idem_key: str | None, ttl: float, run_id: str | None, agent: bool) -> dict:
        """An action of a watcher (engine adapter step / script action, or an agent step's Claude run)."""
        tgw = self.facts.telegram_writes
        k = self._keeper()
        w = k.active(profile, name, hash12)
        h = w["hash"]
        origin = f"watcher:{profile}/{name}@{h[:12]}"
        # Direct messages: only a watcher's own (engine) step; an agent step's tool call is a plain `run`.
        check_social_origin(ops, origin, "run" if agent else "watch.run")
        await self.x.meta_check(job, origin)
        for o in ops:
            if o["op"] in ws.NOT_FOR_WATCHERS:
                raise ToolError(f"{o['op']} isn't available to watchers")
        scope = perms.watcher_scope(profile, name)
        self.permissions.refuse(scope, ops)
        if not any(ws.is_write(o["op"]) for o in ops):
            if not agent:
                # Engine reads too must be in the approved spec (an adapter step, or declared by the script step),
                # so a script can't quietly read the mailbox and pass it on.
                listed = {e.get("op") for e in k.manifest(w) if e.get("kind") == "action" and e.get("step") == step}
                missing = [o["op"] for o in ops if o["op"] not in listed]
                if missing:
                    raise ToolError(f"step {step} of watcher {name} didn't declare {', '.join(missing)}; refused")
            await self.x.resolve_read(job, origin, self._uses_of(origin))
            self.permissions.refuse(scope, ops)  # R4: the last check, directly before `execute`
            return (await self.x.execute(job, mode="auto"))["reply"]
        if len(ops) != 1:
            raise ToolError("one change per request from a watcher (send them one at a time)")
        if idem_key:
            seen = k.audit_by_key(idem_key)
            if seen:
                return self._replay(seen)
        o = ops[0]
        op = o["op"]
        raw_args = dict(o["args"])
        declared = [e for e in k.manifest(w) if e.get("kind") == "action" and e.get("step") == step and e.get("op") == op]
        if not declared and not agent:
            raise ToolError(f"step {step} of watcher {name} didn't declare {op}; refused (not asked)")
        if k.actions_today(profile, name) >= self._limits_of(h)["actions_per_day"]:
            raise ToolError(f"watcher {name} reached its daily action limit")
        site = None
        if op.startswith("checkout."):
            site = await self._checkout_gate(k, profile, name, o, declared)
            if op == "checkout.pay" and await self._pending_now():
                raise ToolError("a payment is already waiting for the owner's answer")
        ops = (await self.x.resolve_write(job))["view"]
        o = ops[0]
        if op in tgw:
            await self.x.fact(job, "needs_approval", 0, origin)  # refuses "never" and protected chats; the answer itself is ours
        prepared = await self.x.prepare(job)
        ops, ops_text = prepared["view"], prepared["ops"]
        o = ops[0]
        route = actual_route(op, o["args"], raw_args)
        if op.startswith("checkout."):
            route["site"] = route.get("site") or site
            if route["site"] != site:
                raise ToolError(f"the checkout page is on {route['site']}, not the watcher's site {site}")
        fits = [e for e in declared if route_fits(op, e["route"], route)]
        if declared and not fits and not agent:
            raise ToolError(f"{op} from step {step} would go somewhere the watcher didn't declare; refused")
        force_ask = False
        if op in self.facts.device_writes:
            # The owner's mode for that app: "ask" asks even an approved watcher; "off" and "read" refuse.
            force_ask = (await self.x.fact(job, "device_check", 0, "watcher", watcher=True))["value"]
        if op in ("checkout.fill", "checkout.pay"):
            # Personal info only as its spec declares (`uses`), shown in its approval.
            uses_entry = next((e for e in k.manifest(w) if e.get("kind") == "uses"), None)
            fills = (o["args"].get("resolved") or {}).get("fills") or []
            vf = await self.x.vault_facts((uses_entry or {}).get("uses", []), sorted({f["field"].split(".", 1)[0] for f in fills}))
            allowed = set(vf["canonical"])
            # Watchers approved before `uses` existed keep working as approved (their fills still ask or use grants).
            approved_at = float(w.get("approved") or 0)
            for f in fills:
                created = vf["created"].get(f["field"].split(".", 1)[0])
                if created is not None and created > approved_at:
                    force_ask = True  # e.g. card-main deleted and re-added: the approval was for the old one
            for f in fills if uses_entry is not None else []:
                entry = f["field"].split(".", 1)[0]
                if entry not in allowed and f["field"] not in allowed:
                    raise ToolError(f"watcher {name} didn't declare {f['field']} in `uses`; refused")
        amount = None
        lim = None
        if op == "checkout.pay":
            r = o["args"].get("resolved") or {}
            amount = str(r.get("amount"))
            lim = next((e.get("limits") for e in fits if e.get("limits")), None)
            if not lim:
                raise ToolError("checkout.pay needs a declared max_amount for this watcher")
            from decimal import Decimal
            if Decimal(amount) > Decimal(str(lim["max_amount"])):
                raise ToolError(f"{amount} is over this watcher's limit of {lim['max_amount']} per purchase")
            if k.pays_this_week(profile, name) >= int(lim["per_week"]):
                raise ToolError(f"this watcher's purchases for the week ({lim['per_week']}) are used up")
            if lim.get("per_month") is not None and k.pays_this_month(profile, name) >= int(lim["per_month"]):
                raise ToolError(f"this watcher's purchases for the month ({lim['per_month']}) are used up")
            if lim.get("item") and lim["item"].casefold() not in str(r.get("what") or "").casefold():
                raise ToolError(f"this watcher may buy only “{lim['item']}” (the purchase says: {clean(r.get('what'), 80)})")
            if lim.get("card") and r.get("card") != lim["card"]:
                raise ToolError(f"this watcher may pay only with {lim['card']}")
        # Engine actions must fit a declared entry; an agent's undeclared action may be covered by a runtime grant
        # ("Allow for this watcher": that exact op and destination, this step, this version).
        granted = (bool(fits) or agent) and k.granted(profile, name, h, step, op, route) and not force_ask
        if granted and (await self.x.fact(job, "shares_with_others", 0))["value"]:
            granted = False  # a shared Todoist project or a public playlist: other people see it, so ask (as in chat)
        # `fits` / declared actions keep their own rules; "ask each time" watchers still ask.
        mode = self.permissions.mode(scope, op, raw_args)
        before = granted
        opted = "report" in self.permissions.all(scope).values()  # then the checks cover what was approved with it too
        many = len(id_list(o["args"])) if op in perms.REPORTABLE and op != "gmail.draft" else 0
        if mode == "report" and op in perms.REPORTABLE and op not in self.policy.require_approval:
            granted = granted or (many <= perms.MAX_ITEMS and self.has_tg)
        by_report = granted and not before
        if (agent or by_report) and (opted or not fits) and perms.unguards(op, raw_args):
            granted = by_report = False
        routine = (agent and not granted and not perms.unguards(op, raw_args) and not declared and op in AGENT_ROUTINE and w["mode"] == "all"
                   and op not in self.policy.require_approval and len(id_list(o["args"])) <= AGENT_ROUTINE_MAX)
        granted = (granted or routine) and mode != "ask"
        free = by_report or routine or (agent and (opted or not fits))  # not just what was approved with the watcher
        hiding = free and perms.hides(op, raw_args)
        reports = mode == "report" or (opted and (agent or routine))
        items: list[dict] = []
        if granted and many and (reports or hiding):
            if many > perms.MAX_ITEMS and free:
                raise ToolError(f"at most {perms.MAX_ITEMS} emails per request; split it")
            # (the hiding check runs there, with the items it fetched, and can only refuse)
            items = (await self.x.email_items(id_list(o["args"]), {"op": op, "now": k.clock()} if hiding else None))["items"]
        try:
            summary = (await self.x.summarize(job))["text"]
        except ToolError:
            if not granted or not reports:
                raise
            summary = f"1 action(s): 1× {op}\n• {op} {many or ''}".rstrip()
        if granted:
            # R2, R4 and the audit row in one stretch (no await between the checks and the row that counts).
            k.active(profile, name, hash12)
            if self.permissions.mode(scope, op, raw_args) != mode:
                raise ToolError("the owner is changing this watcher's permissions; try again")
            if idem_key:
                seen = k.audit_by_key(idem_key)  # (another request with the same key got in meanwhile)
                if seen:
                    return self._replay(seen)
            if k.actions_today(profile, name) >= self._limits_of(h)["actions_per_day"]:
                raise ToolError(f"watcher {name} reached its daily action limit")
            if op == "checkout.pay":
                if k.pays_this_week(profile, name) >= int(lim["per_week"]):
                    raise ToolError(f"this watcher's purchases for the week ({lim['per_week']}) are used up")
                if lim.get("per_month") is not None and k.pays_this_month(profile, name) >= int(lim["per_month"]):
                    raise ToolError(f"this watcher's purchases for the month ({lim['per_month']}) are used up")
            if many and free and (mode == "report" or hiding):
                if op == "gmail.trash" and k.items_today(profile, name, op) + many > perms.TRASH_PER_DAY:
                    raise ToolError(f"{perms.TRASH_PER_DAY} emails a day go to the trash without asking; leave the rest")
                if k.items_today(profile, name) + many > perms.ITEMS_PER_DAY:
                    raise ToolError("the daily limit of emails changed without asking is reached; leave the rest")
            self.permissions.refuse(scope, ops)  # R4: the last check, directly before `execute`
            audit_id = k.audit_add(profile, name, h, run_id, step, op, summary, idem_key, "auto", amount, many or None,
                                   {"as": perms.strongest(op, raw_args), "change": perms.change_text(op, raw_args), "items": [
                                       {"subject": i["subject"], "who": f"from {i['from']}"} for i in items]} if items else
                                   {"as": op, "items": [{"subject": str(raw_args.get("subject") or "(a reply)"), "who":
                                                         f"to {raw_args.get('to') or 'the sender it answers'}"}]}
                                   if op == "gmail.draft" else None, reports)
            try:
                try:
                    done = await self.x.execute(job, mode="auto")
                except Busy as e:
                    k.audit_update(audit_id, "failed", "busy")
                    raise ToolError(str(e)) from None
                except ToolError as e:  # (a scenario started since the request was looked at: nothing was done)
                    k.audit_update(audit_id, "failed", str(e))
                    raise
            except ToolError:
                raise
            except BaseException:
                k.audit_update(audit_id, "unknown", "interrupted")
                raise
            ok, text = done["success"], done["text"]
            extra = {kk: v for kk, v in done["reply"].items() if kk not in ("ok", "text", "error")}
            k.audit_update(audit_id, "done" if ok else "failed", text)
            if ok and op == "checkout.open":
                st = (await self.x.checkout_session())["status"]
                if st.get("session"):
                    k.checkout_sessions[st["session"]] = (profile, name, site)
            if ok and w["risk"] == "high" and self.has_tg and not routine and not reports:
                where = perms.private_thread(self.permissions.delivery(scope))
                await self.x.notice(f"🔴 Watcher “{name}” did: {summary.split(chr(10), 2)[min(1, summary.count(chr(10)))][:300]}",
                                    list(where) if where else None)
            out = {"ok": ok, "text": text, "audit_id": audit_id, **extra} if ok else \
                {"ok": False, "error": text, "audit_id": audit_id}
            return out
        if op == "checkout.open":
            raise ToolError("opening the checkout from a watcher needs \"allow all\" or a grant for this step")
        who = f"{profile}/{name}"
        self._check_watcher_caps(who)
        if op in tgw:
            await self.x.approval_size(job)
        risk = w["risk"] or "?"
        note = "" if fits else "\n(Not in the watcher's approved list: an AI step decided this.)"
        card = (await self.x.card(
            job, summary, f"watcher {name}, {'AI step' if agent else 'step'} {step}",
            "An AI step chose this after reading outside content, which could have misled it" if agent else OUTSIDE,
            ["" if fits else "Not on the list of actions you approved for this watcher"]))["card"]
        summary = (f"⚠ Asked for by watcher “{name}” ({RISK_ICON.get(risk, '')} {risk} risk, step {step}) while "
                   f"handling outside content, not by you in chat.{note}\n{summary}")
        if op in ("checkout.fill", "checkout.pay"):
            await self.x.hold(job)
        reason = clean(reason, 300) if isinstance(reason, str) and reason.strip() else None
        info = ws.WRITE_OPS.get(op)
        pinnable = bool(route) and all(v not in (None, "*") for v in route.values())
        pinnable = pinnable and mode != "ask"
        choices = ACTION_CHOICES if pinnable else ONCE_CHOICES
        now = (await self.x.now())["now"] if op == "checkout.pay" else 0.0
        sends = op == "telegram.send"
        if sends:  # the duplicate guard also sees requests that are waiting: checked and noted in one step (R5)
            await self.x.requested(job)
        replay = None
        try:
            # R2 and R3: every limit again, then the approval, its audit row and the link between them, with no await.
            self._check_watcher_caps(who)
            if op == "checkout.pay" and self._pending_pay_at("checkout.pay", now):
                raise ToolError("a payment is already waiting for the owner's answer")
            k.active(profile, name, hash12)
            seen = k.audit_by_key(idem_key) if idem_key else None
            if seen:
                replay = self._replay(seen)
            else:
                approval_id = self.approvals.add(
                    ops_text, summary, reason, kind="watch.action", choices=choices, ttl=ttl, idem_key=idem_key,
                    confirm_keys=["watcher"] if pinnable and info is not None and info.level == "high" else None,
                    meta={"watcher": who, "profile": profile, "name": name, "hash": h, "step": step, "op": op, "route": route,
                          **self._where(self.permissions.delivery(scope))}, card=card)
                audit_id = k.audit_add(profile, name, h, run_id, step, op, summary, idem_key, "requested", amount)
                k.audit_update(audit_id, "requested", approval_id=approval_id)
        except BaseException:
            if sends:
                await self.x.unrequested(job)
            raise
        if replay is not None:
            if sends:
                await self.x.unrequested(job)
            return replay
        return {"ok": True, "approval": approval_id, "audit_id": audit_id, "text": (
            f"⏳ Not done yet: this needs the owner's approval (request #{approval_id}); it expires in "
            f"{int(ttl // 60)} min.\n" + summary)}

    def _expire_checkout_at(self, now: float) -> None:
        """Fill/pay requests are only good for 10 minutes (and their session): mark older ones expired, so a request
        the owner never answered doesn't block new ones or count as waiting."""
        self.approvals.expire()
        for row_id, ops in self.approvals.db.execute("SELECT id, ops FROM approvals WHERE status='pending'").fetchall():
            for o in json.loads(ops):
                r = o.get("args", {}).get("resolved") if o.get("op") in (
                    "checkout.fill", "checkout.pay", "checkout.submit", "checkout.flow") else None
                if isinstance(r, dict) and r.get("expires", now + 1) < now:
                    self.approvals.db.execute("UPDATE approvals SET status='expired' WHERE id=? AND status='pending'",
                                              (row_id,))
        self.approvals.db.commit()

    async def _expire_checkout(self) -> None:
        self._expire_checkout_at((await self.x.now())["now"])

    def reconnect(self, account: str, text: str) -> None:
        """A site refused the login kept for it: the owner gets the question whether to connect it again, or else is told."""
        if self.services.connector.waiting or self._pending_pay("signin.connect"):
            return

        async def ask() -> None:
            try:
                # (A request only: nothing happens before the owner's answer.)
                resp = await self.run(validate([{"op": "signin.connect", "args": {"account": account}}]), None, None, "private",
                                      asker="the tools service: the site no longer accepts the login kept for it")
                if resp.get("approval"):
                    return
            except ToolError as e:
                log.info("reconnecting %s wasn't asked: %s", account, redact(e))
            except Exception:
                log.exception("asking to reconnect failed")
            if self.tg_store:
                self.tg_store.notice(text)
        self._asking = asyncio.create_task(ask())

    def still_allowed(self, approval_id: int) -> None:
        """For what goes on after its approval: the owner may have switched it off meanwhile."""
        row = self.approvals.get(approval_id) or {}
        meta = json.loads(row.get("meta") or "{}")
        self.permissions.refuse(str(meta.get("scope") or self._scope(str(meta.get("origin") or ""))), json.loads(row.get("ops") or "[]"))

    def _pending_pay_at(self, op: str, now: float) -> bool:
        self._expire_checkout_at(now)
        rows = self.approvals.db.execute("SELECT ops FROM approvals WHERE status='pending'").fetchall()
        return any(o["op"] == op for (ops,) in rows for o in json.loads(ops))

    async def _pending_now(self, op: str = "checkout.pay") -> bool:
        return self._pending_pay_at(op, (await self.x.now())["now"])

    def _pending_pay(self, op: str = "checkout.pay") -> bool:
        """For `reconnect` only (which isn't ported and reaches `services` itself): with the checkout side's clock."""
        side = self.services.checkout_side
        return self._pending_pay_at(op, side.clock() if side is not None else time.time())

    async def status_of(self, approval_id: int) -> dict:
        """For a CLI waiting on its own request: pending / approved / done / failed / rejected / expired, and the
        result text (never contains vault values: those ops scrub their results)."""
        await self._expire_checkout()
        row = self.approvals.get(approval_id)
        if row is None:
            raise ToolError("no such request")
        return {"ok": True, "status": row["status"], "text": await self._mask_all((row.get("result") or "")[:2000])}

    @staticmethod
    def _may_see(row: dict, origin: str) -> bool:
        """Social requests only for social runs (exactly), and social runs see nothing else; requests to the phone only
        for the owner's own chat (their texts say what is set there)."""
        if origin != "private" and any(f'"op": "{k}' in (row.get("ops") or "") for k in ("phone.", "checkout.flow", "checkout.submit", "todoist.attach")):
            return False
        return is_social_request(row) == (origin == SOCIAL_ORIGIN)

    async def list_text(self, origin: str = "unknown") -> str:
        rows = [r for r in self.approvals.recent(100) if self._may_see(r, origin)][:10]
        if not rows:
            return "No approval requests yet."
        return await self._mask_all("\n".join(
            f"#{r['id']} {r['status']}: {r['summary'].splitlines()[0][:150]}"
            + (f"\n   result: {r['result'][:200]}" if r.get("result") else "")
            for r in rows
        ))

    async def _while_there(self, request: dict, pid: int, rd: asyncio.StreamReader, line: bytes | None = None) -> dict | None:
        """A sign-in asks the owner on their phone: it ends when the command that wanted it is gone (None). Everything else
        runs on as before."""
        ops = request.get("ops")
        if not (isinstance(ops, list) and any(isinstance(o, dict) and str(o.get("op")).startswith("signin.") for o in ops)):
            return await self.handle(request, pid, **({"line": line} if line is not None else {}))
        work, gone = asyncio.create_task(self.handle(request, pid, **({"line": line} if line is not None else {}))), asyncio.create_task(rd.read(1))
        try:
            await asyncio.wait({work, gone}, return_when=asyncio.FIRST_COMPLETED)
            if work.done():
                return work.result()
            work.cancel()
            await asyncio.wait({work})
            return None
        finally:
            for t in (work, gone):
                t.cancel()

    def _brings_file(self, request: Any) -> bool:
        ops = request.get("ops") if isinstance(request, dict) else None
        return isinstance(ops, list) and any(isinstance(o, dict) and o.get("op") == "gmail.download" for o in ops)

    async def connection(self, rd: asyncio.StreamReader, wr: asyncio.StreamWriter) -> None:
        try:
            try:
                line = await asyncio.wait_for(rd.readline(), 10)
                request = json.loads(line)
                if not isinstance(request, dict):
                    raise ValueError
                if not getattr(self.x, "takes_lines", False):
                    line = None  # (one process: the ops are read from `request`, the line isn't kept)
            except (ValueError, asyncio.TimeoutError):
                response = {"ok": False, "error": "bad request"}
            else:
                pid = peer_pid(wr)
                if self._brings_file(request) and self.runs.origin_of(pid) == "private":  # (anyone else is refused at once)
                    # One at a time from fetching it until it has been taken: each needs several times its size in memory.
                    async with self._files:
                        response = await self.handle(request, pid, **({"line": line} if line is not None else {}))
                        wr.write(json.dumps(response).encode() + b"\n")
                        response = None
                        try:
                            await asyncio.wait_for(wr.drain(), 60)
                        except asyncio.TimeoutError:
                            wr.transport.abort()
                    return
                uid = peer_uid(wr)
                response = await (self.handle(request, pid, uid) if request.get("cmd") in HUB or uid == dash_uid() >= 0
                                  else self._while_there(request, pid, rd, line))
                if response is None:
                    return
            wr.write(json.dumps(response).encode() + b"\n")
            await wr.drain()
        except Exception:
            log.exception("connection failed")
        finally:
            wr.close()


async def serve_socket(daemon: Daemon, path: str) -> asyncio.AbstractServer:
    p = Path(path)
    if p.exists() or p.is_symlink():
        p.unlink()
    server = await asyncio.start_unix_server(daemon.connection, path=path, limit=MAX_REQUEST)
    os.chmod(path, 0o660)
    return server


def google_client() -> tuple[str, str]:
    cid = (os.environ.get("GOOGLE_CLIENT_ID") or os.environ.get("GMAIL_CLIENT_ID") or "").strip()
    secret = (os.environ.get("GOOGLE_CLIENT_SECRET") or os.environ.get("GMAIL_CLIENT_SECRET") or "").strip()
    return cid, secret


def youtube_auth(client: httpx.AsyncClient, home: Path, scope: str = SCOPE_READ) -> GoogleAuth | None:
    cid, secret = google_client()
    if not (cid and secret):
        return None
    return GoogleAuth(cid, secret, home / "youtube-token.json", client, scope=scope, service="YouTube",
                      login_command="youtube-login")


def google_auth(client: httpx.AsyncClient, home: Path, write: bool = False) -> GoogleAuth | None:
    """One login for Calendar, Contacts, Drive, Sheets and Docs (google-token.json); `write` only matters for the login."""
    cid, secret = google_client()
    if not (cid and secret):
        return None
    return GoogleAuth(cid, secret, home / "google-token.json", client, scope=" ".join(GOOGLE_WRITE if write else GOOGLE_READ),
                      service="Google", login_command="google-login")


def meta_auth(service: MetaService, client: httpx.AsyncClient, home: Path) -> MetaAuth | None:
    prefix = service.name.upper()
    app_id = os.environ.get(f"{prefix}_APP_ID", "").strip()
    secret = os.environ.get(f"{prefix}_APP_SECRET", "").strip()
    if not (app_id and secret):
        return None
    redirect = os.environ.get("META_REDIRECT_URI", "").strip() or "https://localhost:8765/"
    return MetaAuth(service, app_id, secret, home / f"{service.name.lower()}-token.json", client, redirect)


async def refresh_meta_tokens(services: Services) -> None:
    """Long-lived Meta tokens die after 60 days unless refreshed, used or not. Also keeps the stored usernames
    current (an old one could be taken by someone else)."""
    while True:
        for c in (services.threads_client, services.instagram_client):
            if c is not None:
                try:
                    await c.auth.refresh_if_due()
                    await c.auth.update_user(c)
                except ToolError as e:
                    log.warning("%s: %s", c.s.name, redact(e))
                except Exception:
                    log.exception("token refresh failed")
        await asyncio.sleep(6 * 3600)


async def tell_tg_reader(services: Services) -> None:
    """tg-reader keeps the bridge's own bot chats unreadable: they hold social-mode text."""
    client = getattr(services.telegram_side, "client", None)
    if client is not None:
        social = any(c is not None and c.configured() for c in (services.igweb_client, services.thweb_client))
        await client.tell_own_bots(social)


async def keep_telling_tg_reader(services: Services) -> None:
    while True:
        try:
            await tell_tg_reader(services)
        except ToolError:
            pass  # not installed or not running: it reads nothing without this
        except Exception:
            log.exception("telling tg-reader the bridge's bots failed")
        await asyncio.sleep(60)


def build_services(client: httpx.AsyncClient, home: Path) -> Services:
    services = Services()
    token = os.environ.get("TODOIST_TOKEN", "").strip()
    if token:
        services.todoist_client = Todoist(token, client)
    cid, secret = os.environ.get("GMAIL_CLIENT_ID", "").strip(), os.environ.get("GMAIL_CLIENT_SECRET", "").strip()
    if cid and secret:
        services.gmail_client = Gmail(GmailAuth(cid, secret, home / "gmail-token.json", client), client)
    for service, attr in ((THREADS, "threads_client"), (INSTAGRAM, "instagram_client")):
        auth = meta_auth(service, client, home)
        if auth is not None:
            setattr(services, attr, MetaClient(service, auth, client))
    # The owner's own web sessions (meta_session.py): each with its own httpx client (no shared cookie jar). Always
    # built: the running daemon picks up a session the owner saves later, or a --resume, without a restart.
    services.igweb_client = meta_session.make_client(home, meta_session.IG)
    services.thweb_client = meta_session.make_client(home, meta_session.TH)
    # RSS feeds and oEmbed work without any credentials, so YouTube is always there.
    services.youtube_client = YouTube(client, youtube_auth(client, home),
                                      os.environ.get("YOUTUBE_API_KEY", "").strip() or None, home=home)
    # Keyless Google Maps links work without a key, so Maps is always there too.
    maps_key = os.environ.get("MAPS_API_KEY", "").strip() or None
    register_secret(maps_key)
    def env_latlng(var: str) -> str:
        value = os.environ.get(var, "").strip()
        try:
            if not value or latlng(value):
                return value
        except ToolError:
            pass
        log.warning("%s=%r isn't a valid lat,lng; ignoring it", var, value)
        return ""

    # Home location and timezone from personal info (vault-set home) win; the env settings are fallbacks.
    vault_home = Vault(home).home() if (home / "vault.json").exists() else {}
    maps_near = vault_home.get("location") or env_latlng("MAPS_NEAR")
    tz = vault_home.get("timezone") or os.environ.get("MAPS_TIMEZONE", "").strip() or "UTC"
    services.maps_client = Maps(client, maps_key, home, language=os.environ.get("MAPS_LANGUAGE", "en").strip(),
                                region=os.environ.get("MAPS_REGION", "").strip(), near=maps_near, tz=tz)
    # Calendar times are in the same time zone as Maps (personal info's, else MAPS_TIMEZONE).
    services.google_client = Google(google_auth(client, home), client, tz=zone(tz))
    # The env settings stand in for a `home` place in personal info (same rules: private chat only).
    services.env_home = env_latlng("MAPS_NEAR") or None
    services.attach_dir = home / "attachments"
    services.feeds_client = Feeds(client, home)
    services.env_tz = os.environ.get("MAPS_TIMEZONE", "").strip() or "UTC"
    return services


async def build_executor(home: Path, client: httpx.AsyncClient) -> tuple[Executor, Policy]:
    """The integrations, with their own clients, stores and background work: everything that holds a token or a
    browser. The rules (Daemon) never see any of it."""
    policy, unit = load_policy(home / "config.toml")
    services = build_services(client, home)
    log.info("todoist: %s, gmail: %s, youtube: %s, google: %s", "on" if services.todoist_client else "off",
             "on" if services.gmail_client and services.gmail_client.auth.configured() else "off",
             services.youtube.status(), services.google_client.status())
    store = TelegramStore(home / "telegram.sqlite3")
    services.telegram_side = TelegramSide(TgWriterClient(store), store, load_telegram_rules(home / "config.toml"))
    for web in (services.igweb_client, services.thweb_client):
        web.auth.notify = store.notice  # one fixed-text notice when a session pauses
    services.checkout_side = CheckoutSide(CheckoutClient(), Vault(home), load_payment_rules(home / "config.toml"))
    services.phone_client = ops_phone.PhoneClient()
    services.signin_client = ops_signin.SigninClient()
    services.device_side = load_device(home / "config.toml")
    services.connector = ops_connect.Connector(store.notice)
    services.flows = ops_flow.Flows(home / "flows", ops_flow.Journal(home / "flows.sqlite3"))
    return Executor(services, policy, unit=unit, web_url=web_sessions.home_url(home / "config.toml")), policy


async def run_front(home: Path, x: Any, hello: dict, on_ready: Any = None) -> None:
    """The rules, with their own stores (approvals, watchers, permissions): talks to the integrations through `x` only
    (the executor itself in one process, a link to it in two)."""
    policy = Policy(frozenset(hello["policy"]["auto_approve"]), frozenset(hello["policy"]["require_approval"]))
    approvals = Approvals(home / "approvals.sqlite3")
    daemon = Daemon(None, approvals, policy, systemd_main_pid_check(hello["trusted_unit"]), keeper=Keeper(home / "watch.sqlite3"),
                    permissions=Permissions(home / "permissions.sqlite3"), web=web_sessions.WebSessions(hello["web_url"]),
                    executor=x, hello=hello)
    if on_ready is not None:
        on_ready(daemon)  # (the link's own end answers the executor's questions with it)
    await daemon.start()  # the hub's modes first: until the executor has them it refuses every change on the phone
    for approval_id in approvals.recover():
        if daemon.has_tg:
            await x.notice(f"⚠️ Request #{approval_id} was approved, but the tools service stopped while running it; "
                           "the outcome is unknown. Check before asking again.")
    for aid in daemon.lost_confirmations():
        if daemon.has_tg:
            await x.notice(f"⚠️ Request #{aid} was waiting for your fingerprint when the tools restarted; nothing was done. "
                           "Ask again if you still want it.")
    await x.start()
    reporter = asyncio.create_task(daemon.keep_reporting())  # noqa: F841
    server = await serve_socket(daemon, socket_path())
    log.info("listening on %s", socket_path())
    async with server:
        await server.serve_forever()


async def _serve(home: Path) -> None:
    """One process: the executor's calls are plain awaits (nothing is scheduled for them)."""
    async with httpx.AsyncClient() as client:
        x, _ = await build_executor(home, client)
        hello = x.hello()
        await run_front(home, x, hello, on_ready=x.wire_front)


async def _execute(home: Path) -> None:
    """`ampi-tools execute`: only the integrations, serving the link that the front started this process with."""
    from . import link
    sock = link.take_link_socket()
    reader, writer = await asyncio.open_unix_connection(sock=sock, limit=link.LIMIT)
    async with httpx.AsyncClient() as client:
        x, _ = await build_executor(home, client)
        await link.serve_link(x, reader, writer)
    sys.exit(1)  # the front went away: nothing left to serve


async def _gmail_login(home: Path) -> None:
    cid, secret = os.environ.get("GMAIL_CLIENT_ID", "").strip(), os.environ.get("GMAIL_CLIENT_SECRET", "").strip()
    if not (cid and secret):
        sys.exit("Set GMAIL_CLIENT_ID and GMAIL_CLIENT_SECRET in ~/env first (see docs/SETUP.md).")
    async with httpx.AsyncClient() as client:
        auth = GmailAuth(cid, secret, home / "gmail-token.json", client)
        url, state, verifier = auth.login_url()
        print("1. Open this link in a browser where you're signed in to Gmail, and allow access:\n")
        print(url)
        print("\n2. The browser then goes to a localhost page that doesn't load. That's expected.")
        print("   Copy the whole address from the address bar and paste it here.\n")
        redirected = input("Address: ")
        try:
            await auth.finish_login(redirected, state, verifier)
        except ToolError as e:
            sys.exit(f"Failed: {e}")
        gmail = Gmail(auth, client)
        labels = await gmail.labels()
        print(f"Connected ({len(labels)} labels). Now: systemctl restart ampi-tools")


async def _youtube_login(home: Path, write: bool) -> None:
    async with httpx.AsyncClient() as client:
        auth = youtube_auth(client, home, SCOPE_WRITE if write else SCOPE_READ)
        if auth is None:
            sys.exit("Set GMAIL_CLIENT_ID and GMAIL_CLIENT_SECRET in ~/env first (see docs/SETUP.md).")
        before = None
        if auth.configured():
            old = YouTube(client, auth)
            try:
                before = await _my_channel(old)
            except ToolError:
                pass
            print(f"This replaces the current YouTube login ({before or 'unknown channel'}; "
                  f"{'read and write' if old.can_write else 'read-only'}).\n")
        url, state, verifier = auth.login_url()
        print("1. Open this link in a browser where you're signed in to YouTube, choose the channel, and allow "
              + ("access (read and change playlists and subscriptions)" if write else "read-only access") + ":\n")
        print(url)
        print("\n2. The browser then goes to a localhost page that doesn't load. That's expected.")
        print("   Copy the whole address from the address bar and paste it here.\n")
        redirected = input("Address: ")
        try:
            await auth.finish_login(redirected, state, verifier)
            yt = YouTube(client, auth)
            channel = await _my_channel(yt)
        except ToolError as e:
            sys.exit(f"Failed: {e}")
        if write and not yt.can_write:
            print("Note: Google granted read-only access (a permission was unticked); changes won't work.")
        if before and before != channel:
            print(f"Note: this is a DIFFERENT channel than before ({before}).")
        print(f"Connected to {channel} ({'read and write' if yt.can_write else 'read-only'}). "
              "Now: systemctl restart ampi-tools")


async def _my_channel(yt: YouTube) -> str:
    data = await yt.api("GET", "/channels", {"part": "snippet", "mine": "true"}, account=True) or {}
    items = data.get("items", [])
    if not items:
        return "an account without a YouTube channel"
    return f"“{items[0].get('snippet', {}).get('title', '?')}” [{items[0].get('id')}]"


async def _meta_login(home: Path, service: MetaService, write: bool) -> None:
    async with httpx.AsyncClient() as client:
        auth = meta_auth(service, client, home)
        if auth is None:
            prefix = service.name.upper()
            sys.exit(f"Set {prefix}_APP_ID and {prefix}_APP_SECRET in ~/env first (docs/SETUP.md, section 8c).")
        if auth.configured():
            print(f"This replaces the current {service.name} login (@{auth.load().get('username') or '?'}).\n")
        url, state = auth.login_url(write)
        access = "read, and post/reply/delete with your approval" if write or not service.write_scopes else "read-only"
        print(f"1. Open this link in a browser where you're signed in to {service.name}, and allow access ({access}):\n")
        print(url)
        print(f"\n2. The browser then goes to {auth.redirect}..., which doesn't load. That's expected.")
        print("   Copy the whole address from the address bar and paste it here.\n")
        redirected = input("Address: ")
        try:
            data = await auth.finish_login(redirected, state, write)
        except ToolError as e:
            sys.exit(f"Failed: {redact(e)}")
        print(f"Connected @{data['username']}. Now: systemctl restart ampi-tools")


async def _check(home: Path) -> None:
    async with httpx.AsyncClient() as client:
        services = build_services(client, home)
        for name, op in (("Todoist", "todoist.projects"), ("Gmail", "gmail.labels")):
            ok, text, _ = await execute(services, [{"op": op, "args": {}}])
            print(f"{name}: {'OK' if ok else text}")
        yt = services.youtube
        quota = yt.quota.summary()
        # Its own counters: the running daemon owns youtube-quota.json, and two writers would lose counts.
        yt = YouTube(client, yt.auth, yt.api_key)
        try:
            title, _ = await yt.feed(channel_id="UCBR8-60-B28hp2BmDPdntcQ")  # YouTube's own channel
            feeds = f"RSS OK ({title})"
        except ToolError as e:
            feeds = f"RSS failed: {e}"
        api = ""
        if yt.has_api:
            try:
                await yt.channels(["UCBR8-60-B28hp2BmDPdntcQ"])
                api = ", API OK"
            except ToolError as e:
                api = f", API failed: {e}"
        print(f"YouTube: {yt.status()}; {feeds}{api}; {quota}")
        m = services.maps_client
        maps_line = m.status()
        if m.configured:
            # Its own budget object: the running daemon owns maps-budget.json. Resolving a name is free.
            probe = Maps(client, m.api_key, None)
            try:
                found = await probe.resolve_names(["Eiffel Tower, Paris"])
                maps_line += ", API OK" if (found.get("results") or [{}])[0].get("entity") else ", API answered oddly"
            except ToolError as e:
                maps_line += f", API failed: {e}"
        print(f"Google Maps: {maps_line}; {m.budget.summary()}")
        print(f"Google (Calendar, Contacts, Drive, Sheets, Docs): {await _google_check(services.google_client)}")
        print("Wolt: through the Wolt app on Ampi's phone (see the phone's check)")
        for name, c in (("Threads", services.threads_client), ("Instagram", services.instagram_client)):
            if c is None:
                print(f"{name}: not set up")
                continue
            try:
                me = await c.call("GET", "/me", {"fields": "username"})
                print(f"{name}: OK (@{me.get('username')}) {c.auth.expiry_note()}".rstrip())
            except ToolError as e:
                print(f"{name}: {redact(e)}")
        for web in (services.igweb_client, services.thweb_client):
            print(web.auth.status() + " (not contacted by check)")  # a check request is one more request Meta sees


async def _google_check(g: Google) -> str:
    """The login's permissions, and one small read per API it allows (which also shows an API that isn't enabled)."""
    line = g.status()
    if not g.connected:
        return line
    probes = (("calendar", "Calendar", lambda: g.calendars()),
              ("contacts", "Contacts", lambda: g.call("GET", "https://people.googleapis.com/v1/people/me/connections",
                                                       params={"pageSize": 1, "personFields": "names"})),
              ("drive", "Drive", lambda: g.files("trashed = false", 1)))
    results = []
    for service, name, probe in probes:
        if not g.can(service):
            continue
        try:
            await probe()
            results.append(f"{name} OK")
        except ToolError as e:
            results.append(f"{name} failed: {e}")
    return line + ("; " + ", ".join(results) if results else "")


async def _google_login(home: Path, write: bool) -> None:
    async with httpx.AsyncClient() as client:
        auth = google_auth(client, home, write)
        if auth is None:
            sys.exit("Set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET (or the GMAIL_ ones) in ~/env first (docs/SETUP.md 8b-4).")
        if auth.configured():
            print(f"This replaces the current Google login ({Google(auth, client).status()}).\n")
        url, state, verifier = auth.login_url()
        what = ("read Calendar, Contacts and Drive; change calendar events, contacts, Google Sheets and Docs (each change "
                "to something that exists is approved by you in Telegram)" if write
                else "read-only: Calendar, Contacts and Drive (with Docs and Sheets)")
        print(f"1. Open this link in a browser where you're signed in to Google, and allow access ({what}):\n")
        print(url)
        print("\n2. The browser then goes to a localhost page that doesn't load. That's expected.")
        print("   Copy the whole address from the address bar and paste it here.\n")
        redirected = input("Address: ")
        try:
            await auth.finish_login(redirected, state, verifier)
        except ToolError as e:
            sys.exit(f"Failed: {e}")
        g = Google(auth, client)
        missing = [name for name, scopes in (("reading", GOOGLE_READ), ("changes", GOOGLE_WRITE if write else ()))
                   if not set(scopes) <= g.granted()]
        if missing:
            print("Note: Google granted less than asked (a permission was unticked); " + " and ".join(missing)
                  + " won't fully work.")
        print(f"Connected: {g.status()}. Now: systemctl restart ampi-tools")


def _vault_cmd(home: Path, command: str, what: str | None) -> None:
    """vault-set / vault-show / vault-clear: only the owner, on the server, as user ampitools."""
    import getpass

    vault = Vault(home)
    if command == "vault-show":
        print("\n".join(vault.masked()))
        return
    if command == "vault-clear":
        if what not in ("card", "profile", "home"):
            sys.exit("vault-clear card|profile|home")
        vault.clear(what)
        print(f"Removed the {what}.")
        return
    if what == "card":
        print("Card details (use a virtual card with its own limit). The number and CVC aren't shown as you type.")
        card = {"number": getpass.getpass("Card number: "), "exp_month": input("Expiry month (MM): "),
                "exp_year": input("Expiry year (YY or YYYY): "), "cvc": getpass.getpass("CVC: "),
                "name": input("Name on the card: ")}
        try:
            vault.set_card(card)
        except ToolError as e:
            sys.exit(f"Not saved: {e}")
        print(f"Saved: {vault.card_mask()}. Now: systemctl restart ampi-tools")
        return
    if what == "profile":
        print("Your details (Enter to skip optional ones).")
        profile = {"name": input("Full name: "), "email": input("Email: "), "phone": input("Phone (optional): "),
                   "address": {"line1": input("Street address: "), "line2": input("Line 2 (optional): "),
                               "postal": input("Postal code: "), "city": input("City: "),
                               "region": input("Region/state (optional): "), "country": input("Country (2 letters): ")}}
        try:
            vault.set_profile(profile)
        except ToolError as e:
            sys.exit(f"Not saved: {e}")
        print("Saved:\n  " + "\n  ".join(vault.masked()[:4]))
        return
    if what == "home":
        print("Home location and timezone. The server uses them (Maps and Wolt near home, schedules); Ampi never "
              "sees them. Enter to keep the current value.")
        current = vault.home()
        loc = input(f"Home location: latitude,longitude or an address [{'set' if current.get('location') else 'not set'}]: ").strip()
        if loc and not LATLNG_RE.fullmatch(loc):
            loc = _geocode(loc)
        tz = input(f"Timezone, e.g. Europe/Nicosia [{current.get('timezone', 'not set')}]: ").strip()
        try:
            vault.set_home({k: v for k, v in (("location", loc), ("timezone", tz)) if v})
        except ToolError as e:
            sys.exit(f"Not saved: {e}")
        print("Saved: " + next((x for x in vault.masked() if x.startswith("home (")), "home")
              + "\nNow: systemctl restart ampi-tools claude-assistant")
        return
    sys.exit("vault-set card|profile|home")


def _geocode(address: str) -> str:
    """One Maps lookup to turn an address into lat,lng (only when the owner enters an address in vault-set home)."""
    key = os.environ.get("MAPS_API_KEY", "").strip()
    if not key:
        sys.exit("Looking up an address needs MAPS_API_KEY in the env file; or enter latitude,longitude.")

    async def lookup() -> str:
        async with httpx.AsyncClient() as client:
            m = Maps(client, key, Path.home(), language=os.environ.get("MAPS_LANGUAGE", "en").strip(),
                     region=os.environ.get("MAPS_REGION", "").strip())
            data = await m.search(address, limit=1)
        for p in data.get("places") or []:
            loc = (p.get("location") or {}) if isinstance(p, dict) else {}
            if loc.get("latitude") is not None:
                return f"{loc['latitude']},{loc['longitude']}"
        return ""

    try:
        found = asyncio.run(lookup())
    except ToolError as e:
        sys.exit(f"Couldn't look up the address: {e}")
    if not found:
        sys.exit("Google Maps didn't find that address; try a fuller address or enter latitude,longitude.")
    print(f"Found it (Google Maps). Using those coordinates.")
    return found


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="ampi-tools", description="Todoist, Gmail and YouTube for the assistant")
    parser.add_argument("command", choices=["serve", "execute", "gmail-login", "youtube-login", "google-login", "threads-login",
                                            "instagram-login", "vault-set", "vault-show",
                                            "vault-clear", "check", "info-show", "info-set", "info-delete",
                                            "info-default-card", "info-search", "info-reveal", "hub", "permissions-set",
                                            "instagram-session", "threads-session"])
    parser.add_argument("what", nargs="*", help="vault-set/vault-clear: card, profile or home; info-*: NAME [FIELD|on|off]")
    parser.add_argument("--write", action="store_true", help="youtube-login: also allow changes (playlists, "
                        "subscriptions); google-login: calendar events, contacts, Sheets and Docs; each critical one "
                        "still approved by you in Telegram")
    parser.add_argument("--resume", action="store_true", help="instagram-session/threads-session: use the session "
                        "again after confirming it's you in the app")
    parser.add_argument("--forget", action="store_true", help="instagram-session/threads-session: delete the saved "
                        "session")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    home = Path(os.environ.get("AMPI_TOOLS_HOME") or Path.home())
    for handler in logging.getLogger().handlers:  # tokens never reach the journal, tracebacks included
        handler.setFormatter(RedactingFormatter("%(levelname)s %(message)s"))

    def excepthook(kind, value, tb) -> None:  # crashes outside logging (e.g. during a login) are redacted too
        import traceback
        sys.stderr.write(redact("".join(traceback.format_exception(kind, value, tb))))

    sys.excepthook = excepthook
    if args.command in ("threads-login", "instagram-login"):
        asyncio.run(_meta_login(home, THREADS if args.command == "threads-login" else INSTAGRAM, args.write))
        return
    if args.command in ("instagram-session", "threads-session"):
        service = meta_session.IG if args.command == "instagram-session" else meta_session.TH
        meta_session.session_command(home, service, resume=args.resume, forget=args.forget)
        return
    if args.command.startswith("vault-"):
        _vault_cmd(home, args.command, args.what[0] if args.what else None)
        return
    if args.command.startswith("info-"):
        from . import info_cli
        info_cli.main(home, args.command, list(args.what), _geocode)
        return
    if args.command == "permissions-set":  # the owner on the server: SCOPE OP=MODE… (the service picks it up at once)
        db = Permissions(home / "permissions.sqlite3")
        if not args.what:
            for r in db.db.execute("SELECT scope, op, mode FROM settings ORDER BY 1, 2"):
                print(*r)
            return
        scope, changes = args.what[0], {}
        for pair in args.what[1:]:
            if scope != "chat" and not sqlite3.connect(f"file:{home / 'watch.sqlite3'}?mode=ro", uri=True).execute(
                    "SELECT 1 FROM watchers WHERE 'watcher:' || profile || '/' || name = ? AND status NOT IN "
                    "('deleted', 'proposed')", (scope,)).fetchone():
                sys.exit(f"no such watcher: {scope}")
            op, _, mode = pair.partition("=")
            if not perms.SCOPE_RE.fullmatch(scope) or mode != "default" and mode not in perms.allowed_modes(
                    scope, op, OPS, {n for n in OPS if OPS[n].critical}):
                sys.exit(f"{scope}: {pair}: not possible")
            if db.get(scope, op) != mode:
                changes[op] = [db.get(scope, op), mode]
        db.apply(scope, changes, "on the server")
        print(f"{len(changes)} changed")
        return
    if args.command == "hub":
        from . import hub
        hub.main(home)
        return
    if args.command == "youtube-login":
        asyncio.run(_youtube_login(home, args.write))
        return
    if args.command == "google-login":
        asyncio.run(_google_login(home, args.write))
        return
    runner = {"serve": _serve, "execute": _execute, "gmail-login": _gmail_login, "check": _check}[args.command]
    asyncio.run(runner(home))


if __name__ == "__main__":
    main()
