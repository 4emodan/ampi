# Stage 3: the tools daemon's front in Rust

Design for stage 3 of the Rust rewrite (`Trends-watch/docs/plan-ampi-rust.md`, §3 "The tools daemon" and §5).
Status: draft 2; the skeptic review (17 findings, 2 blockers) is applied. Branch `stage3`, from `main` at a8acdd6. Line numbers are of
`src/ampi_tools/server.py` at that commit unless a file is named.

## 1. What changes and what doesn't

Today one Python process (`ampi-tools serve`) holds the tokens, works out who is asking, decides, keeps the
approvals and runs the operations. After stage 3 there are two processes in the same unit:

- **the front** (Rust, the unit's main process): the public socket, who is asking, every generic rule (modes,
  caps, approvals, the keeper, the hub's and dashboard's commands), and the three databases those rules use;
- **the executor** (Python, the front's child): the tokens, all integrations, the vault, checkout, devices,
  the Telegram store; everything that talks to the outside or knows one integration.

Nothing changes outside: same socket, request and reply bytes, error texts, database files and schemas, config
file, unit name. No op is ported to Rust in this stage (that is stage 6), so "split batches" cannot arise.

Not ported, because they hold no decision and Python stays: approval cards and their texts (`cards.py`), report
texts (`report.py`), masking and redaction, the certificate check, all `ampi-tools` subcommands except `serve`.

Not ported because nothing calls it: `Daemon.reconnect` (1642) and the `asker` argument. Only
`tests/test_connect.py` uses them. They stay in Python untouched.

## 2. Three decisions that differ from the plan

The plan's goals are kept; these reach them with less machinery. The Vigla session owns the plan and is told.

**D1. The executor is the front's child, joined by a socketpair; there is no private socket.** The plan has a
second socket that accepts only the front's MainPID, with a cache keyed by pid and start time. An inherited
socketpair cannot be connected to by anyone, so there is nothing to check or cache. Also:
- one unit, one restart, one memory and task limit; the switch is one drop-in, as for the bridge;
- shared fate is today's behaviour: if either half dies the unit restarts and `Approvals.recover` marks what was
  running as unknown. **A closed link is not an error value.** The front first handles every complete answer already
  received, then exits with status 1 at once: no database write, no reply. Otherwise the ported `finally` blocks (721,
  1143, 1574) would record "failed" for something that may have happened;
- `device.quiet` with a dead executor gets no answer, so the bridge holds the owner's input (plan §3). With a
  hung one, the front answers not ok after 2.5 s, counted from the request's arrival and including the `systemctl`
  check, because the bridge gives up after 3 s.

How the socket gets there: the workspace forbids `unsafe`, so the front hands it over as the child's stdin and drops its
own copy of that end (else it never sees the link close). Before anything else, `ampi-tools execute` moves it to a
close-on-exec descriptor and puts `/dev/null` on 0, so no child of the executor inherits it. It refuses to run
if 0 isn't a socketpair. Each side reads and writes in separate tasks, or two large bodies would block each other.

The hub and the admin subcommands run as the same user. They could already read the token files and write the
databases today, so a same-user attacker gains nothing new.

**D2. The per-op facts come from the executor at start, not from a data file.** The plan has a file both halves
read and a test that it matches Python's tables. The tables are assembled while the modules load (six modules
extend `ALWAYS_CRITICAL`), so the file would be a second copy that can be forgotten. Instead the executor's first
message carries the final tables. A new integration is then Python only, with no row to add. A snapshot
(`tests/vectors/op_facts.json`) makes every change of the facts visible in review. The front refuses to start on
an unknown protocol number or a malformed table, and refuses an op that isn't in the table.

`watch-spec`'s `WRITE_OPS` stay compiled into Rust, as the bridge already has them, and the front compares them
with the executor's at start: a difference is a start-up error naming the op. Consequence, already true since
stage 2: a new op that *watchers* may use as a write needs a Rust row and a rebuild.

**D3. The bridge's MainPID is looked up every time, as today.** The plan's cache would still match a live
process that is no longer the unit's main process.
`test_the_mapping_is_read_afresh_when_it_changes` pins today's behaviour. One `systemctl show` per admin
command stays.

## 3. The main risk: new waiting points

Python runs one request at a time until something really suspends. An `await` in the text doesn't count: awaiting a
coroutine that never suspends is atomic. A call to the executor always suspends, so it splits stretches that are atomic
today, including some that look as if they already wait.

Rules for the front:
- **R1. One lock per stretch.** All decision state (the three databases, the run registry, web sessions, proposals,
  the sets of running payments and confirmations) is in one `State` behind one mutex, never held across an
  await (`clippy::await_holding_lock = deny`).
- **R2. Check again where it counts.** Every limit is checked at today's place (same first error, no needless
  lookups) and **again in the same lock as the insert it protects**, with the same error text:
  - with `approvals.add` in `run`: `MAX_PENDING`, the Telegram cap, and "already waiting" for `checkout.pay`,
    `checkout.submit`, `checkout.flow` and `signin.connect`;
  - with `approvals.add` for a watcher: its cap, the cap of all watchers, a pending payment, the watcher still active in
    this version, the idempotency key;
  - with the audit row of an automatic action: the daily action limit, the idempotency key, and today's checks of
    1544-1551, plus the weekly and monthly payment counts.
- **R3. Rows that belong together go in one lock:** the watcher's approval, its audit row and the link between them
  (1614-1622), before any further call.
- **R4. The last check is the latest.** `refuse` runs after every other call and directly before `execute` is sent.
- **R5. The duplicate guard moves into one executor step.** `requested` checks for a duplicate and writes its note
  without suspending, and is called **before** `approvals.add`. If the add is then refused under R2, `unrequested`
  removes the note. A crash in between leaves a note that blocks the same text for 10 minutes; nothing is sent.

In a few races this is stricter than Python (the daily limit, when the action needs a lookup in between). That is wanted,
and never looser. The Python of 3a gets the same re-checks, so both halves agree.

Where a call splits something that is atomic today:

| Where | What could go wrong | Handled by |
|---|---|---|
| 366→391 mode check, then the module checks | a mode gets stricter meanwhile | R4 (527 does this today too) |
| 417→509 connect; 460→509 caps | two requests pass the same cap | R2 |
| ops_telegram 422→513 duplicate text | two identical messages wait | R5 |
| 420→422 attach cap, then the sweep | a file is deleted before its row exists | the sweep spares files younger than 600 s; saving a file and adding its row must take less. `finalize` for attachments therefore gets a limit of 300 s **in the Rust front (3b)**; the Python front of 3a has no such limit and nothing in 3a depends on one |
| 435-458 "does it ask" | a permission mode changes | the loop changes nothing; R4 |
| 435-458→530 `fact` says an app is on full, a Telegram write needs no asking, or a site may be filled; then the owner makes it stricter (app off or on ask, a grant revoked, a site grant taken away) | on main the check and the run were one stretch, so the stricter setting won | `execute` judges again in the same synchronous stretch as the run (for an automatic Telegram write: after the lock is taken; for an operation on Ampi's phone: after its turn has come, `ops_device.turn`). `auto`: it repeats the `fact` calls this job was asked (what, index, origin, watcher), refuses with their error if one raises, and refuses ("the owner's settings changed just now") if an answer that was False is now True; a True that stays True (a watcher's, granted by the keeper) goes on working. For `checkout.fill` that ran on `resolved.granted` the site grant must still exist. `approved`: `ops_device.check(..., "private")` on the stored ops again. Nothing is recorded as done and nothing sent. The Telegram writer's own caps re-check counts and duplicates only, **not a grant**: the re-judging is what covers a revoked grant |
| the caller of a request leaves between `validate` and its answer (a sign-in's command) | the job is left behind in the executor | the front chooses the job number and sends it with `validate` and `adopt`, so `finally: end(job)` covers every case; a cancelled call waits until the other side says it has stopped (4.6), so `end` can't overtake its `validate` |
| 695→696, 1105→1106 busy, then claim | a scenario starts in between | `execute` checks busy again and refuses; the request is then finished as failed with today's text |
| 696→719 claim, device check, execute | "stop everything" lands after `refuse`; an app on the phone is made stricter after the device check | R4: order is claim, device check, `refuse`, `execute`; `execute` (mode `approved`) checks the device mode of the stored ops again |
| 1439/1448→1552, 1591→1614 key and limits of a watcher | limit exceeded, same key twice | R2 |
| 1614→1622 approval, note, audit row | a second approval for one key; an audit row stuck at "requested" | R3, with R5 first |
| 1247, 1259-1340 proposal | proposal replaced twice | lookups first; caps, claim of the old and insert of the new in one lock |
| phone modes: `phone_set`, `ask_device`, `_decide_device` | an approval overwrites a mode just made stricter (`set_device_modes` doesn't compare) | the front computes "now" itself from config.toml's values (in `hello`) and its own rows, and compares and writes in one lock |
| phone modes, then `apply_modes` | a stricter mode takes effect late | one change at a time; the hub is answered only after the executor has confirmed the new modes |
| hub `set_`, `stop`, `resume`, `ask_settings` | page is out of date | flows and labels are fetched first; everything else is one lock |
| `hub.decide` (the dashboard answers a request): two taps on it, from the dashboard or one from Telegram | the request runs twice | nothing is awaited between reading the row and starting `decide`, and `decide` claims the request in one lock (R1, R2): the second tap finds it taken and says "already ...". Tests hold the first tap at `busy` (a watcher's request) before its claim and let the other one finish, in both orders |
| `hub.decide`: the outcome in Telegram | the page is closed, or answered before the notice is kept | `decide` runs in a task of its own (it goes on when the page is closed); the task stores the notice before it finishes, and the page is answered when the task is done or after 10 s ("working"; the notice then comes later) |
| `hub.infosave` waits for Google Maps for a new address (at most 8 s), inside the executor | the entry is changed, renamed or deleted meanwhile; the page is closed meanwhile | the executor reads the entry and its revision before the wait and the write (`replace_entry`, with that revision) compares it again in the same stretch as the write: the one that waited fails with "was changed meanwhile; reload" and writes nothing. Whether pages are closed (`confirm_on_phone`) is read from the config when the process starts and can't change during the wait, so the front's check before the call can't be overtaken. The front makes one call and holds no lock during it |
| `hub.info*` while pages are closed | a call reaches the vault although the page is closed | the front checks `info_gate` before the call, in the order of today's `vault_of` (not set up first, then closed); the executor repeats only "not set up" |

A split that isn't in this table is a review finding.

Two re-checks are kept because the design lists them, but nothing can get between them and what they repeat, so they have
no test of their own: the weekly and monthly payment counts before an automatic payment's audit row (a watcher pays one
purchase at a time, `_paying`, and the counts change only with a payment of that very watcher; a test shows the guard), and
`refuse` directly before a watcher's automatic action (the comparison of the mode with the mode it was judged by, one line
earlier in the same stretch, catches every change `refuse` could). The Rust front keeps both; each costs a line.

## 4. The call points

The front drives. `J` is the request's job: `validate` leaves the parsed ops in the executor under a number **that the
front chose** (and sends with `validate`/`adopt`; a number in use is refused), the front gets a **view** (the ops
without `data`), and later calls name the job. So a 25 MB attachment crosses once, and what is executed is the very
object that was judged. The front always ends the job, in a `finally` that starts before `validate` is called.

### 4.1 `run` (247-260, then 361-543)

| # | Lines | Who | What |
|---|---|---|---|
| 1 | 253-254 | front | topic, then origin, from `/proc`, before any call (today right after `validate`; earlier is stricter) |
| 2 | 247 | **call `validate`** | the job number and the raw request line (as a body, never parsed twice) → view, or today's error |
| 3 | 249, 256 | front | watcher-only ops; `own` |
| 4 | 366-371 | front | social origin; `refuse`; `refuse_lost` |
| 5 | 372-382 | **call `checks`** | phone, device, wolt, meta app, feeds, firefox, signin, attach; then `free` if needed; then busy. One call: nothing of the front's is between them |
| 6 | 383-399 | front | email download rules; a watcher's agent step goes to 4.2 |
| 7 | 400-421 | front | private-only ops, pending payment/press/booking, phone cap, connect, attach cap |
| 8 | 416-428 | **call `resolve_run`** | in this order: `defer`, the attachment sweep with the kept tokens, `_add_places` (with the manifest's `uses` for an agent step's reads), `pre_resolve`, `origin_checked` → new view |
| 9 | 429-458 | front | `asked`, one Telegram write, the "does it ask" loop, op by op; **call `fact`** only where Python looks something up today, with the same short-circuits |
| 10 | 460-467 | front | caps; **call `approval_size`** for Telegram writes, before the Telegram cap |
| 11 | 468-505 | **call `finalize`** | `prepare`, `summarize`, the origin line, grant offer, checkout hold, card → the ops' JSON text, summary, grants, card |
| 12 | 513 | **call `requested`** | Telegram sends only (R5) |
| 13 | 497-510 | front | R2 and `approvals.add`, one lock |
| 14 | 527 | front | `refuse` again |
| 15 | 528-543 | **call `execute`**, mode `auto` | the executor keeps the Telegram lock with its 10 s wait |

- Step 8 moves `defer` after the checks of 417-421. It only sets a flag in the args, and those checks don't read it.
  Phone writes from a group are still deferred before `pre_resolve`.
- Step 9's short-circuits matter: `critical or ops_device.check(...)` doesn't call the check when the request
  already asks, so an app that is off is refused only on approval. This is copied, not corrected.
- The front judges only the executor's view, never its own parse of `ops`.
- The ops' JSON text is stored exactly as the executor made it (`json.dumps`); the queries with
  `LIKE '%"op": "telegram.%'` depend on its spacing.

### 4.2 A watcher's action (1393-1625), from `watch.run` and from an agent step

`watch.run` first checks origin, step, key and ttl (front, 1218-1230), then **calls `validate`** (1231).

| # | Lines | Who | What |
|---|---|---|---|
| 1 | 1396 | **call `busy`** | |
| 2 | 1397-1402 | front | one payment per watcher at a time |
| 3 | 1412-1417 | front | keeper lookup, social origin |
| 4 | 1418 | **call `meta_check`** | |
| 5 | 1419-1423 | front | never for watchers; `refuse` |
| 6 | 1424-1435 | front, **calls `resolve_read`, `execute`** | reads: declared ops, then places from `uses` and `pre_resolve`. Today the places come before the "didn't declare" refusal; their only effect is refreshing the shared time zone, which every later request does again |
| 7 | 1436-1454 | front | one change; replay by key; declared; daily limit; checkout gate (**call `checkout_session`**); pending payment |
| 8 | 1455-1459 | **calls `resolve_write`** (only `pre_resolve`: no places, no time zone refresh), **`fact`, `prepare`** | |
| 9 | 1460-1468 | front | `actual_route` and `route_fits` on the **finalized** args |
| 10 | 1469-1489 | front, **calls `fact`, `vault_facts`** | device mode; `uses` against the vault's canonical names |
| 11 | 1490-1507 | front | payment limits |
| 12 | 1508-1528 | front | grants, modes, reports, routine labels; **call `fact`** for shared projects |
| 13 | 1529-1541 | **calls `email_items`, `summarize`** | the hiding check runs in the executor with the items it fetched (it can only refuse) |
| 14 | 1542-1557 | front | automatic: R2, R4 and the audit row in one lock |
| 15 | 1558-1587 | **call `execute`**, mode `auto` | then the audit row, the opened checkout session, a notice |
| 16 | 1588-1609 | front, **calls `approval_size`, `card`, `hold`, `requested`** | it asks: caps first, in today's order |
| 17 | 1610-1622 | front | R2, then approval, audit row and link in one lock (R3) |

When the Telegram lock isn't free within 10 s, `execute` answers with `kind: "busy"`: the front marks the audit row
failed/"busy" and returns today's error, without an `audit_id` (1563-1565).

`Decimal` and `casefold` comparisons get vectors from Python. Amounts are compared as decimal text, never floats.

### 4.3 Answers to approvals (656-852, 993-1151)

The front owns all of it: nonce, message id, buttons, double confirmation, claim, finish. Calls for an ordinary request:
`free` and `busy` before the claim, the stored ops' device check after it, then R4 and `execute`. For a watcher's:
`busy` only. Both use mode `approved` with the stored text and `approval_id`. Then `drop` for attachments and
`grant` (site or chat, from the stored request). The fingerprint flow keeps its timing (5 s polls, 180 s + 20 s) and
calls `phone_ask` and `notice`.

### 4.4 `execute`, and what is masked

`execute` takes a job or the stored ops' text, and `mode`: `auto` sets `resolved.auto` on Telegram writes (530,
1560), which the daily caps, the duplicate re-check and the "sent without asking" notice depend on; `approved` doesn't.
Any other or missing mode is refused, and a job can be executed once.

Its answer has `ok`, a `text` for what the front stores (the approval's result, the audit row), and for `run` and
reads the finished reply as a body the front passes on unread. Watcher replies are built by the front, which adds
`audit_id`, and then masked.

| Reply | Masked |
|---|---|
| `run`, `watch.run` | by the level of the ops (549-565); a social run's text is clipped **after** masking, in the executor |
| every `ToolError` text | redacted, then "all" (356) |
| any other error | redacted only (359) |
| `approvals.list`, `approvals.status` | the texts, "all" (1680, 1694) |
| hub: pending requests, activity (arguments, result, details), chat requests | "all", cut to length **first** (hub_data 304, 421-423, 558) |
| `hub.request` (summary, reason, result of one request), the reply of `hub.decide` | "all"; the three texts are masked in one call after the row is read. The notice of the outcome in Telegram is the owner's own chat: not masked |
| `hub.info`, `hub.infosave`, `hub.infodelete` | not masked: the owner's own page. A card's number and CVC are in no reply: the executor builds the view, with the last four digits |
| `approvals.pending`, `approvals.decide`, everything else | not masked, on purpose: the owner's own chat |

What is stored in the databases is never masked. One test checks each row of this table with a stored personal value.

### 4.5 The rest

- Front alone: `approvals.notified`, `runs.*`, `topic.*`, `web.logout`, `watch.get/list/status/delete/settings/
  space_*/audit`.
- Front with calls: `approvals.list/status` (`mask`), `approvals.pending` (unsent notices), `watch.propose`
  (`resolve_routes` for Telegram chats), `hub.*` (accounts and rules for the overview, flows, grants, the phone's apps,
  `mask`), and every `notice`. A notice is stored before the reply it belongs to goes out; a dashboard sign-in returns
  no session if its notice couldn't be stored.
- The dashboard as the owner (ADR [0001](../adr/0001-dashboard-is-the-owner.md), [0002](../adr/0002-personal-info-in-the-dashboard.md)),
  new commands: `hub.request` (front, one `mask`), `hub.decide` (front: `decide` in a task of its own, then `notice`),
  `hub.info`, `hub.infosave` and `hub.infodelete`, which are three executor calls, `info_show`, `info_save` and `info_delete`
  (in `CALLS`): the vault, the Maps lookup and `register_secret` are the executor's. The front decides whether pages
  may have personal info at all (closed while `confirm_on_phone` is on) before the call. Edits that applied only after
  an approval now apply at once unless `owner_edits_ask()` (the same flag, from `hello`); each change is told in Telegram
  by `told` and one `notice`, kept before the reply goes out. Personal values are logged on neither side and are in no
  link error text: an unexpected error in `info_*` crosses as `RuntimeError: the personal info call failed`, without its
  cause. A `ToolError` text that names what the owner typed (an entry name, an unknown time zone) is today's, unchanged.
- Texts that live in Python: `cards.note_of` for permission requests (957) comes with the op facts; `report.texts`
  is a call.
- Passed through: `home.timezone`, `info.*`, `social.sessions`, `notices.ack`, `telegram.protect`,
  `device.quiet`. The front still checks who asks.
- Background work in the front: reports and the sweep every 30 s. In the executor, unchanged: token refresh,
  connections, tg-reader, the certificate check, closing a stuck session.
- From the executor to the front, two questions: is approval N still allowed, and when was it asked for
  (`Connector.allowed/asked`). Both become awaits in Python.
- `info.revoke_grant` and revoking a site or chat permission are done by the executor: the vault and the Telegram
  store have one writer, Python.

### 4.6 Cancelling

A client that leaves cancels its request only if an op starts with `signin.` (1700). The front runs every other
request in its own task, so a dropped connection doesn't stop it. A cancelled one sends `cancel` for the open
call and **waits until the other side says it has stopped it** (`{"re": n, "ok": false, "kind": "stopped"}`), or the link
closes: only then does the front go on (it ends the job), so an `end` can't overtake the `validate` it gave up. The
other side sends that answer from the end of the cancelled task, also when the task never got to start. The single-file
lock for email downloads, with its 60 s limit for taking the reply, stays in the front.

## 5. The link

One socketpair, many calls at once, both directions. A message is one JSON header line (at most 1 MiB) and, if the
header has `"body": N`, N bytes after it (at most 64 MiB). **Large content is always a body, never part of the
header:**
- the request line of `validate` and the stored ops of `execute`, `busy`, `device_check` and `drop` are the body as it is,
  UTF-8, with `"raw": "<argument name>"` in the header (no second encoding: a Cyrillic request would otherwise grow
  six-fold as `\uXXXX` text);
- any other `args`, `result` or `hello` whose JSON is over 256 KiB is the body (UTF-8 JSON) with `"in_body": "args" |
  "result" | "hello"` in the header: finished replies, the ops' JSON text from `finalize` and `prepare`.

**Size rule.** A frame whose body is over 64 MiB is not sent: the call fails with a `ToolError`, and an answer that is too
big is sent as an error answer instead (`kind: "tool"`). One oversized request or reply never ends the link for the
others. A request line of the daemon's largest size (32 MB, of any characters) must get through.

**A write that fails** (the other side stopped listening) stops the writing only. The reading goes on to the end of what the
other side sent, every complete frame is handled (an answer that has arrived is not lost), and only then do the calls
still waiting fail with a closed link. A call made after the failed write gets a closed link at once. A closed link is
the front's exit(1), never an error value a rule reads.

**A malformed frame** (header too long, not JSON, not an object, a wrong id, an unknown kind, a bad body length, a body
that isn't JSON where it should be): the reason is logged (fixed text, never the content) and the link is closed.

The executor's end (`ampi-tools execute`) takes the link from fd 0 and accepts only a **connected `AF_UNIX` stream socket
with no name at either end** (a socketpair); a named, datagram, TCP, unconnected or listening socket, a pipe or a
terminal is refused. It moves it to a close-on-exec descriptor and puts /dev/null on fd 0.

```
→ {"id": 7, "call": "resolve_run", "args": {"job": 3, "origin": "private", "uses": null, "keep": []}}
← {"re": 7, "ok": true, "result": {"view": [...]}}
← {"re": 7, "ok": false, "error": "…", "kind": "tool"}
→ {"cancel": 7}
← {"re": 7, "ok": false, "kind": "stopped"}
→ {"id": 8, "call": "validate", "args": {"job": 4}, "raw": "line", "body": 31044213}   (then the request line)
← {"id": 2, "call": "allowed", "args": {"approval": 41}}
```

`kind` is `tool` for a `ToolError`, `busy` for the Telegram lock and `crash` for anything else, because today's replies
differ (354-359). Request lines are parsed with `pyjson`, as `serde_json` refuses lone surrogates and loses big
integers that Python accepts. The first message is the executor's `hello`: protocol number, op facts, policy, trusted unit, web address, whether
the Telegram store, phone and vault are set up, and config.toml's phone modes. The config file is read and checked by Python only; a bad one ends
both with today's message.

Start: spawn → `hello` → open the databases (Python's migrations, same SQL) → `device_modes`, the modes set in the hub
→ `recover` and lost confirmations, with their notices → `start` (background work) → the public socket. So nobody can
connect before the state is sane. **The executor refuses every `device.*` change until it has the hub's modes:** without
them an app made stricter in the hub would fall back to config.toml. "Every change" is one named set,
`ops_device.CHANGES`: the writes and `device.adopt` (`device.stop` is left out on purpose: it only takes Ampi's hands off
the phone). A restart test covers it.

## 6. Where the code goes

| Python today | Lines | To |
|---|---|---|
| `server.py`: sockets, identity, request, approvals, watchers | ~1,650 | `ampi-front` |
| `keeper.py` | 472 | `ampi-front`, on `watch-spec` |
| `hub_data.py` | 563 | `ampi-front` |
| `permissions.py` | ~300 of 357 | `ampi-front` (the bridge's copy of the constants is shared) |
| `ops.py`: `Approvals`, `Policy`, `expire` | ~170 | `ampi-front` |
| `web_sessions.py` | ~70 of 115 | `ampi-front`; the shared `web-session` crate if its store matches exactly, else a direct port |
| `ops_telegram.RunRegistry`, `check_origin`, `is_social_request`, `clip` | ~120 | `ampi-front` |

About 3,350 Python lines move, not the plan's 5,000-6,000: texts, cards and masking stay. One new binary,
`ampi-front`, in `rust/crates/ampi-front`. `rusqlite`, `pyjson`, `pytext` and `watch-spec` are reused. One
tokio thread; SQLite runs on it, as in Python.

`ampi-tools permissions-set` writes the permissions database from outside while the service runs, so the front
reads modes from the database each time and caches nothing.

Memory: the unit's `MemoryMax=300M` now covers both, and requests aren't serialised (only email downloads are). The
front parses each line to route it, and Python parses it again. Attachments are at most 10 MB a file and 12 MB a
request, but a line may be 32 MB. 3e measures several large `todoist attach` and `watch.space_put` requests at once, before
and after; the limit is raised only if that shows it is needed.

## 7. The sub-stages

**3a. Python preparation** (ships and can run on the server on its own, no Rust). `server.py`'s rules call the
executor through one object with exactly the methods of section 4. Two ways to run it:
- in the same process, which is what `serve` does, so behaviour stays as it is;
- over the link: `ampi-tools execute` on one end and, for tests only, the Python rules on the other.

The second proves, before any Rust exists, that the call points are complete and that everything crossing them is plain
JSON. In the first, the calls must not suspend where today's code doesn't: no tasks, timeouts or threads in the wrapper.
Rules R2 to R5 are applied here, in Python, because Rust will copy this order. `hub_data.answer` and
`Connector.allowed` become async. Also in 3a: the facts snapshot; the contract cases stage 0 left
open (below); a test that fails when one of the generic rule functions changes, with a note to change both.

**3b. The front: socket, identity, link, approvals, modes, `run`, answers.**
**3c. The keeper and the watcher path.**
**3d. Hub, dashboard, topics, reports, the fingerprint flow.**
**3e. Review, install script with switch and return, memory and load check.** Then the owner decides on the switch.

From the start of 3b until the switch, changes to the generic rules wait. Integrations go on, in Python.

## 8. Tests

- **The stage 0 contract tests** with `AMPI_CT_TOOLS` pointing at the front, unchanged.
- **The cases stage 0 left open**, written against Python in 3a: refused requests on the watcher path; approval
  text of a `gmail.send` reply and of a `todoist.move`; a Reply-To recipient in the route check; a request over a
  cap reaches no lookup; `signin` cancelled when the caller leaves; executor gone → no answer to `device.quiet`.
  Gmail and Todoist are faked by a small wrapper that points the modules' address constants at a local server and
  then runs the real program. Production code gets no setting that could redirect a token.
- **The existing daemon tests against the front.** `test_ampi_tools`, `test_keeper`, `test_permissions` and the
  hub tests drive `Daemon.handle` with fake services. A fixture starts the Rust front with its link connected to the
  test process, which serves the executor with those same fakes. These tests choose the caller's pid, which a
  real socket can't do, so this needs a build with the cargo feature `test-identity`. Such a binary would let a caller
  choose who it is, so there are three barriers: the release script builds without it, the install script tests the very
  binary it installs, and a build with it refuses to start on the default socket path.
- **Vectors** from Python 3.12.3: routes, effects and modes, decimal comparisons, scope words,
  `allowed_modes` for every op and scope.
- **Differential run**: the same random sequence of requests and answers to Python and to Rust, with fake services,
  comparing replies, the rows of all three databases **and the ordered log of every call the fakes received**. Without the
  log, a lookup or cleanup in the wrong place would go unseen. Seeds are printed.
- **Pause tests, for section 3**: the test holds one named call open, sends a conflicting request or answer, then lets go.
  One test per row of the table, against the Python of 3a over the link and against Rust. One sequence after another can't
  show these.
- **Death tests**: the executor is killed during `execute`, and the front during it: the request ends as "unknown" and the
  owner gets today's notice.

## 9. The switch and the way back

`deploy/install-tools-front.sh`, modelled on `install-bridge.sh`: checks the binary's hash, refuses during a run,
copies the three databases, writes a drop-in for `ampi-tools.service` with the front's `ExecStart` and the path of
the Python program, watches for 30 s, returns to Python by itself on failure. `--python` goes back at any time:
the files and their schemas are the same, and a test switches both ways with a waiting approval, an active watcher
and a paused one.

As with any restart today: signed-in dashboard sessions end, a waiting fingerprint request expires with a notice, and
running chats must not be interrupted (the bridge registers runs only at their start).

The ordinary `install-tools.sh` goes on updating the Python code. If its protocol number no longer fits the
front, the front doesn't start and says so; the script checks this before it restarts anything.

## 10. Open questions for the owner

None that block 3a. At the end of 3a: whether to put the Python preparation on the server by itself first, or only
together with the front. Recommended: first by itself, because it makes the later switch smaller.
