# Stage 2: the bridge in Rust

Design for stage 2 of the Rust rewrite (`Trends-watch/docs/plan-ampi-rust.md`, draft 6, §5 stage 2 and D-RW-8).
The plan is the authority; this document makes the decisions the plan leaves to the stage and lists what the
owner must settle. It writes no code. Same shape as `stage0-contract-harness.md` and `stage1b-dashboard.md`.

Status: design, not started (draft 2, applies skeptic review 1). Branch `stage2`, from `main` at 1149ab3.
**Section 18 ("Changes after skeptic review 1") at the end overrides earlier sections.** Plain factual errors
are also fixed in place; where a decision changed, the earlier text stays and the S-item says so.

Line references are to `src/assistant_bridge/` at that commit unless a path says otherwise.

## 1. What stage 2 is, and what it is not

The bridge (`claude-assistant`, the `assistant` unit) is replaced by one Rust binary. Outside, nothing changes
(plan §3 rules 1 to 3): same config file, same SQLite file, same sockets, same Telegram traffic, same argv and
environment for `claude`, same files under `RUNTIME_DIRECTORY`. The acceptance bar is the stage 0 harness run
with `AMPI_CT_BRIDGE` pointing at the Rust binary, plus the new vectors and tests of section 9 (rule 4: tests
first).

In scope (about 7,100 Python lines in `assistant_bridge`, 6,144 not counting blanks and comments, plus the
outside pieces the bridge uses):

| Piece | Python | Rust home |
|---|---|---|
| Telegram client | `telegram.py` 183 | `tg-api` |
| Text, markdown to HTML, chunking | `text.py` 132 | `tg-text` |
| Config, store, persona, topics, chat log, reactions, abilities, info UI | ~1,300 | `ampi-bridge` |
| Claude runner | `claude_runner.py` 303 | `ampi-bridge` |
| Bot (commands, batching, social mode, attachments) | `bot.py` 1,330 | `ampi-bridge` |
| Approvals relay, permission broker | `approvals.py` 384, `permissions.py` 342 | `ampi-bridge` |
| Watchers: control socket, engine, pipeline, triggers, db, migrate, tgui | ~2,300 | `ampi-bridge` + `watch-spec` |
| `ampi_tools/watch_spec.py` (parse, render, condition, manifest, risk, hashes) | 1,023 | `watch-spec` |
| `ampi_tools/permissions.py` constants | 357 | mirrored in `ampi-bridge`, vector-tested |
| `permission_mcp.py`, `social_mcp.py` | 158 + 100 | two small binaries (D-RW-8) |
| `browser_request`, `tg_reader.client`, `social_dm` | ~2,000 touched | reimplemented as clients, narrowly |

Not in scope, deliberately:

- `watchers.py` (the v1 `Watch`, 277 lines). Nothing in `src/` imports it (grep: only tests do). It is dead in
  the bridge. It is not ported; deleting it from Python is a separate, later cleanup (rule 5: no features in
  the process being ported).
- `watch/cli.py`, the `watchers` command that `claude` runs. It is a stdlib Python client of the watchers
  socket and stays Python (it is part of `ampi_tools`, not of the bridge process).
- The tg-reader daemon (D-RW-3). The bridge keeps talking to it through the Rust client of its socket.
- The tools daemon itself (stage 3). The bridge is a client of it throughout stage 2.
- Fixing known oddities (section 15, exit code). Behaviour is copied first, then changed in both languages.

Stage 2 is the largest stage of the plan and the one with the most semantic traps. It is therefore split
(section 3) so that most of the work merges and is gated before the one switch.

## 2. The reference: what the Python bridge does that matters here

Facts the design depends on, each with a source line, so the porter does not rediscover them.

Process and start-up:

- `main.py:71-97`: `--check` runs `claude --version` (60 s timeout) and `getMe` per profile; exit 2 for bad
  config (nothing on stdout), 1 for a failed check, 0 and `OK` otherwise.
- `main.py:134-146`: `make_undumpable` calls `prctl(PR_SET_DUMPABLE, 0)` through ctypes. That is what makes
  `/proc/<bridge pid>/environ` unreadable to the claude children (pinned by `tests/contract/test_bridge_lifecycle.py:106`; line 105 is its `skipif` decorator).
  Python sets no `setsid`, no process group and no `NO_NEW_PRIVS`; the unit sets `NoNewPrivileges`.
- `main.py:149-268`: `serve`. `AMPI_WATCHERS_SOCKET` is put into the environment at `main.py:159`.
- `main.py:257-268`: `main` returns 0 even when a poller crashed. With `Restart=on-failure` this means a
  start-up failure such as a `getMe` network error leaves the unit stopped and not restarted. Latent bug;
  section 15.

Claude runner (`claude_runner.py`):

- `clean_env` (38-39) removes `BILLING_ENV_VARS` (line 19: only `ANTHROPIC_API_KEY` and
  `ANTHROPIC_AUTH_TOKEN`) and, separately, the bot token variables passed in as `secret_names`. Everything else
  passes through (pinned by the harness).
- `DENIED_TOOLS` (49-72), `WATCHERS_DENY` (77), `scope_tools` (80-89), `build_args` (92-130), `parse_output`
  (133-158). The argv is a derived value: byte for byte (rule 2).
- `_exec` (184-227): `create_subprocess_exec` with cwd, env, three pipes, no `setsid`. `AMPI_ORIGIN` is set
  when an origin is given. `on_spawn` runs before the prompt is written to stdin. The prompt goes on stdin;
  `wait_for(communicate, timeout)`.
- `_stop` (293-303): SIGTERM, wait 10 s, then SIGKILL; only the claude process is signalled. It is called
  on timeout (215-217) and on cancellation (218-220, `/cancel` and shutdown), and `on_exit`
  (`runs.unregister`, 221-224) runs afterwards in `finally` on every path.
- `run_turn` (229-290): one retry on "no conversation found" or "already in use".

Telegram (`telegram.py`):

- `call` (36-74): up to 5 attempts, 30 s default timeout; transport error or non-JSON reply waits
  `min(2**attempt, 30)`; 429 sleeps `retry_after` (uncapped); 5xx backs off like transport errors.
- `get_updates` attempts=1, timeout+15; `answer_callback_query`, `send_chat_action`,
  `set_message_reaction` attempts=1; `delete_message` attempts=2; `send_file` timeout 300, attempts=1;
  downloads timeout 120 into a `.part` file.
- The HTML-400 fallback (resend as plain text) is not here; it is `bot._send_text` (`bot.py:969-983`).

Text (`text.py`): regexes with lookarounds (`(?<=\S)`, `(?<!\w)`), `CHUNK_LIMIT` 3800, Python `\w`, `\s`,
`str.strip`, `split`, `splitlines` semantics (section 10).

Store (`store.py:13-69`): tables `conversations`, `runs`, `watch_state`, `social_messages`, `owner_messages`,
`social_texts`, `settings`, `offsets`; `ALTER TABLE` additions of `social` and `skills`; timestamps ISO UTC
seconds with `+00:00`; `json.dumps` defaults for `skills` and `watch_state`. Watchers (`watch/db.py`): tables
`wt_triggers`, `wt_items` (AUTOINCREMENT), `wt_runs`, `wt_parked`, `wt_builders`; `wt_triggers.state` is
`json.dumps` default (ensure_ascii on), `wt_items.item` and `wt_parked.ctx` use `ensure_ascii=False`; run ids
are `%Y%m%d-%H%M%S-` plus 6 hex digits. Nothing but the bridge reads `bridge.sqlite3` (it holds two
connections to it: `store.py:106` and `watch/db.py:59`). `runs` is `AUTOINCREMENT` too (`store.py:27`).

Sockets: the watchers socket (`watch/control.py`): umask 0o077 so mode 0700; the caller is identified by
`SO_PEERCRED` pid, then a `/proc/<pid>/stat` parent walk (at most 64 hops) to a registered run. Order
(`control.py:115-135`): the line is read first (10 s; oversize or bad JSON closes silently), then the pid is
resolved, then a caller that maps to no run gets the REFUSED JSON reply (pinned: `test_bridge_watchers.py:50`
and `:53`); replies `ensure_ascii=False`. There is no "refuse before reading". The permission socket
(`permissions.py`): umask 0o077, 1 MiB limit, 10 s read timeout; while a request waits, "gone" means EOF only
(`permissions.py:167`, `reader.read()`), see S4. Both sets of rules are pinned in part by
`test_bridge_watchers.py:47` and `test_bridge_permissions.py`.

MCP servers: `permission_mcp.py` is stdlib stdio JSON-RPC (protocol 2025-06-18; tools `approve` and
`install_system_packages`; wait 1800 s). `social_mcp.py` calls `ampi_tools.client.instagram_main` and
`threads_main` in process (`ampi_tools/client.py:1435-1440`) with stdout and stderr captured; the result text
is `(out + (err if failed else "")).strip() or ("failed" if failed else "Done.")`, and an exception gives
`"{name} failed (ExcName)"`. `AMPI_SOCIAL_TOOLS` selects which tools exist. `permissions.mcp_setup` builds the
`--mcp-config` JSON with `command=sys.executable`, args `["-I","-m","assistant_bridge.permission_mcp"]`, env
`AMPI_PERMISSION_SOCKET`, `AMPI_RUN`, and sets `MCP_TOOL_TIMEOUT`.

## 3. Decision 1: sub-stages

One binary, six sub-stages. Each merges to `main` behind its own gate. Nothing is deployed until 2f; the Python
bridge keeps running the whole time. The point of the split is that a reviewer and a night worker can take
one piece, and that a failure in sub-stage N does not hold back N-1.

| Sub-stage | Content | Gate (all must pass) | Size |
|---|---|---|---|
| 2a | `watch-spec` crate; Python-generated parity vectors; `ampi_tools.permissions` mirror | vector files byte-identical in Rust and Python (section 7, 11) | L |
| 2b | `tg-api`, `tg-text`; harness cert fix; Telegram faults of the contract | `test_bridge_telegram`, `text_render` vectors, `text_hashes`, new text vectors | L |
| 2c | Config, store (rusqlite), claude runner, sessions, permission socket, MCP binaries, `--check` | `lifecycle`, `permissions`, `messages` (runner part), new MCP and argv tests | XL |
| 2d | Bot: commands, batching, social, attachments; approvals relay; tools-socket client | `messages`, `approvals`, new command/attachment/batching tests | XL |
| 2e | Watchers: control socket, engine, pipeline, triggers, migrate, tgui | `watchers`, engine vectors, DST vectors | XL |
| 2f | Lifecycle, memory, release script, install script, switch | full harness + soak (section 13) | M |

Sizes are working effort for one competent person who knows both languages, counting tests and vectors, not
only the port. XL is roughly 2 to 3 weeks of focused work, L about 1.5 to 2 weeks, M about 3 to 5 days
(section 14 has the numbers and the split between worker and owner).

The order is dependency order, with one wrinkle: 2a comes first because it is pure (no sockets, no tokio),
has the strongest oracle (the Python module itself), and everything in 2e depends on it. 2b second because its
harness seam fix (section 6) must land before any other Rust test can talk to the fake Telegram. 2c before
2d because the bot needs the runner. 2e last because the engine is the biggest and most time-semantic piece,
and the owner may want to look at the deployed watchers (section 7) before it is built.

Each sub-stage is a library that is also exercised by the binary: from 2c on, the `ampi-bridge` binary exists
and runs the parts already ported, with the rest stubbed to refuse (`not ported yet`). The harness can then
run subsets by marker. The binary is not deployable until 2f (a feature gate `--switchable` refuses to start
without all parts, so a half binary cannot be installed by mistake).

What merges incrementally: everything in 2a to 2e merges to `main` as library code and tests. Only 2f changes
`deploy/`. The switch happens once.

## 4. Decision 2: crates

All in the Ampi workspace `rust/` (resolver 3, edition 2024, rust-version 1.89, `unsafe_code = forbid`,
clippy `unwrap_used` and `expect_used` denied, release profile as today: `opt-level "s"`, lto, one codegen
unit, panic abort, strip). Ampi-only unless stated.

| Crate | Kind | Purpose | Shared? |
|---|---|---|---|
| `watch-spec` | lib | parse, render, condition, manifest, risk, `snapshot_hash`, `trigger_identity`, output and path checks, agent-tool rules | Ampi only (plan §5) |
| `pyjson` | lib | serde_json `Formatter` that writes what Python `json.dumps` writes (separators, `ensure_ascii`, float repr) | Ampi only; tiny |
| `tg-api` | lib | Telegram Bot API client: retry, back-off, multipart, downloads | Ampi only (Vigla has no Telegram) |
| `tg-text` | lib | markdown to Telegram HTML, chunking, UTF-16 length helpers | Ampi only |
| `ampi-bridge` | bin + lib | everything else in the bridge process | Ampi only |
| `permission-mcp` | bin | the approve MCP server | Ampi only |
| `social-mcp` | bin | the Instagram/Threads MCP server | Ampi only |
| unix-rpc `Server` | module in Shared-crates | see section 5 | Shared (second consumer plausible) |

Why this split. `watch-spec` is separate because its oracle is a different Python module
(`ampi_tools/watch_spec.py`, 1,023 lines) and because stage 3 (the tools daemon) reads the same specs: the
daemon verifies approved snapshots with the same hash. Two consumers in Ampi, so a crate. `pyjson` is separate
because it is a pure formatter with its own vectors (`json_text`, 46 cases already exist) and is used by
`ampi-bridge` (DB text columns) and `watch-spec` (hashes). `tg-api` and `tg-text` are separate so the
fault-handling and the rendering have their own test suites and no dependency on the store; `tg-text` is
pure. `ampi-bridge` stays one crate: splitting the bot, the engine and the store into crates adds
version-pinning cost and no second consumer. If it exceeds about 25k lines of Rust it can be split later
without changing the binary.

Shared only if Vigla plausibly uses it. Of the above, only the unix-rpc server qualifies: Vigla's control
socket on Linux has the same shape (bind with umask, bounded connections, a peer check, a one-line request).
Telegram, text, specs and the engine are Ampi.

Dependencies (rule 8). The rule allows: std, serde, serde_json, blocking sockets, plus rustix for peer
credentials; processes that use tokio, an HTTP client or mimalloc may. The bridge is such a process (it polls
Telegram and waits on children). Proposed list, versions to be checked against `Shared-crates/Cargo.lock`
where the crate already appears there:

| Dependency | Version (lock) | Needed for | Rule 8 status |
|---|---|---|---|
| serde, serde_json (`preserve_order`) | per lock (serde_json 1.0.154) | everything | allowed |
| rustix 1.1.6 (`process`, `fs`, `net`, `event`) | per Shared lock | peer creds, umask, dumpable, signals | allowed |
| tokio 1.54.1 (`rt-multi-thread`, `net`, `time`, `sync`, `process`, `signal`, `io-util`, `macros`) | per Shared lock | runtime, child processes | allowed (tokio) |
| hyper 1.13, hyper-util (`client-legacy`, `tokio`) | as dash | HTTP client | allowed (HTTP client) |
| hyper-rustls 0.27 (`default-features=false`, `ring`, `native-tokio`, `http1`, `tls12`) + rustls 0.23 | new | TLS | allowed (HTTP client) |
| mimalloc | new | allocator (musl malloc is slow) | allowed |
| log | 0.4.35 (lock) | logging, as dash | allowed |
| rusqlite (`bundled`) | new | SQLite | NOT listed: owner sign-off (D-RW-5) |
| fancy-regex | new | Python-compatible regex | NOT listed: owner sign-off |
| jiff | new | time zones | NOT listed: owner sign-off |
| toml (parse only) | new | config and watcher specs | NOT listed: owner sign-off |

The four unlisted crates are the real dependency cost of stage 2. Each is justified in its section (8, 10, 7,
7). They are asked for together as one owner decision (section 15, Q2) with the fallback for each:

- rusqlite: no fallback worth having (hand-written SQLite is not an option).
- fancy-regex: fallback is hand-written scanners for `text.py` (about 300 lines, riskier) and no support for
  user `ignore` patterns with lookaround.
- jiff: fallback chrono plus chrono-tz (two crates, older semantics, no system zoneinfo).
- toml: fallback is none; watcher specs and config are TOML.

Every one is audited by cargo-deny under D-RW-5. Pure-Rust crates where one exists (`toml`, `fancy-regex`,
`jiff`); `rusqlite` with `bundled` and `ring` are the only C code, which drives the build question in 13.2.

`reqwest` is rejected: its error `Display` includes the URL, and the URL contains the bot token; it also pulls
more crates. A hand-rolled client on hyper keeps full control of what goes into an error string (section 6.4).

## 5. Decision 3: the unix-rpc Server side

`Shared-crates` main holds `unix-rpc` and `web-session` at 631f34c, pinned by the dashboard (D-RW-1). Its
`docs/unix-rpc.md` §3 designs the Server: `Server::bind(path, mode, limits)` with a umask guard; `serve(handler)`
with `max_connections`, `on_full: Wait | Close`, `pre_read`, `on_refusal`; a handler
`Fn(Request{value, peer}, &Disconnect) -> Reply{Json | Close}`; `Disconnect::is_gone()` is true if the
`BufReader` already holds buffered bytes, or a socket peek (`poll` plus `recv(PEEK | DONTWAIT)`) is readable or
at EOF; after a reply, `shutdown(Both)`. rustix needs the `event` feature for `poll`.

The Python behaviour the Rust bridge needs from it: two listeners (permission socket, watchers socket), both
with umask 0o077; per-connection read timeout 10 s and a size limit (1 MiB on permissions); a handler that reads the line
first and only then resolves the caller (peer pid to registered run; the refusal is a JSON reply, not a close;
oversize closes silently), so `pre_read` is not used for the watchers socket (corrected, see S4); and, for the permission socket, a handler that waits up to 600 s for the owner's tap while
noticing that the MCP child has gone (`Disconnect`). BufReader semantics matter: a client that sends its line
and closes is "gone" by EOF but its line must still be served. That is why `is_gone` checks the buffer first.
Caveat: that designed `is_gone` counts any readable byte as gone; Python's permission socket counts EOF only
(`permissions.py:167`), so a half-close also withdraws in Python. Fixed by S4 (two explicit modes).

The constraint: Shared-crates main is frozen until Vigla's `graph-doc` branch (checked out in
`.worktrees/graph-doc`, Vigla's stage 4 consumer) merges. Three ways to sequence:

| Option | How | For | Against |
|---|---|---|---|
| A. Build in Ampi first | `ampi-bridge::rpc_server` module with the final API of `docs/unix-rpc.md` §3; upstream after graph-doc merges; bump the pin; delete the module | no wait; no pin churn; Shared main stays frozen | the code exists twice for a while; the API may drift before upstreaming |
| B. Shared-crates branch | `unix-rpc-server` branch off 631f34c; Ampi pins that rev | code already lives in the right place; no copy | Ampi pins a non-main rev (D-RW-1 pins by rev, so legal); rebases after graph-doc; a Shared branch while main is frozen needs Vigla's session to agree |
| C. Wait | do 2a, 2b first and start 2c only after the merge | cleanest | blocks the critical path on another project's schedule |

Recommendation: A. The module sits behind the exact public API of the design doc (types `Server`, `Limits`,
`Handler`, `Request`, `Reply`, `Disconnect`) in a file with no dependency on anything else in `ampi-bridge`,
and its tests are the ones the design doc lists, written so they move to `unix-rpc` unchanged. When graph-doc
merges and the owner unfreezes Shared main, the move is `git mv` plus the Cargo pin bump plus deleting the
module: one commit. Option B is the fallback if the Server is wanted by Vigla before stage 2 finishes. Option
C is rejected: sub-stages 2a and 2b do not need the Server, but 2c does, and 2c is on the critical path.

This does not touch Shared-crates at all, so it needs no coordination now. The owner confirms (Q5).

Two limits to be explicit about. `peer::of` returns pid 0 across PID namespaces; the bridge runs in one pid
namespace with its children, so the watchers parent walk is unaffected, and the harness runs everything in one
namespace. The Python walk (64 hops via `/proc/<pid>/stat`) is reproduced with `std::fs` reads; no new crate.

## 6. Decision 4: the Telegram client

### 6.1 HTTP stack

hyper 1.13 plus hyper-util `client::legacy` plus hyper-rustls with the `ring` provider (not `aws-lc-rs`, which
hyper-rustls pulls by default; set `default-features = false`). The dashboard already depends on hyper 1.13 and
hyper-util, so this adds only the TLS layer. rustls over native-tls: native-tls would link OpenSSL, which
fights the musl static build (D-RW-6) and the sandbox, and gives no behavioural benefit.

HTTP/1.1 only, one connection pool, keep-alive on. Telegram is `https://api.telegram.org/bot<token>/<method>`
(config's `telegram_api` is https-only, validated at load, as Python does).

### 6.2 Certificates and the harness seam

The server trusts the platform store; the harness injects the fake server's certificate with `SSL_CERT_FILE`.
`rustls-native-certs` 0.8.5 honours `SSL_CERT_FILE` and `SSL_CERT_DIR` and, when set, uses them instead of the
platform store. So the seam works for the Rust client with no code of ours, which is the point of using that
crate rather than bundling webpki roots (which would make the seam impossible; this is a hard requirement, not
a preference).

The trap, found while reading `tests/contract/fakes/telegram_api.py`: `make_cert` creates one self-signed
certificate with `basicConstraints = critical, CA:TRUE`, SAN `IP:127.0.0.1, DNS:localhost`, and uses the same
file both as the server's certificate and as the trust anchor in `SSL_CERT_FILE`. Python's `ssl` accepts that.
rustls-webpki rejects a CA certificate used as the end entity (`CaUsedAsEndEntity`, `verify_cert.rs:462`), so
every Rust connection to the fake would fail the TLS handshake and look like a bridge bug.

Fix, first work item of 2b, before any Rust code: change `make_cert` to a two-level chain: a CA (CA:TRUE) that
goes into `SSL_CERT_FILE`, and a leaf (CA:FALSE, EKU serverAuth, same SANs) signed by it that the server
presents. The Python bridge must still pass unchanged (it trusts the CA through `SSL_CERT_FILE` and gets a
valid chain). This is a harness change, so it lands as its own commit with the Python target run before and
after (gate: `scripts/contract.sh` green on Python both times). The same change is needed by any later Rust
client (stage 3), so it is not wasted.

Proxy environment: the harness sets `HTTP(S)_PROXY` to a closed port with `NO_PROXY=127.0.0.1,localhost` (R12),
to prove the bridge does not leak to a real network. Python's `urllib` honours proxy variables. The Rust
client ignores them (no proxy support is compiled in). On the server there is no proxy. Documented, not
copied; if a proxy is ever needed it is a follow-up and a config key.

### 6.3 Long polling, retry and back-off

The contract tests pin these; the Rust client reproduces Python's schedule exactly rather than "a better one":

| Case | Behaviour | Pinned by |
|---|---|---|
| `getUpdates` | 1 attempt; timeout = poll timeout + 15 s; on any error the poller waits 5 s then polls again | `test_getupdates_error_is_waited_out_for_five_seconds` (`>= 4.5 s`) |
| 5xx or dropped connection on send | attempt `n` waits `min(2**n, 30)` seconds; first wait 2 s; up to 5 attempts | `test_server_errors_...` (`>= 1.9 s`) |
| 429 | sleep `retry_after` (uncapped, as Python), same request, same parse mode | `test_429_is_retried_...` (`>= 0.95 s`, params equal) |
| 400 on HTML send | not retried in the client; the caller resends as plain text | `test_html_refused_with_400_...` |
| `answer_callback_query`, `send_chat_action`, `set_message_reaction` | 1 attempt | none (added, 9) |
| `delete_message` | 2 attempts | none |
| `send_file` | timeout 300 s, 1 attempt | none |
| downloads | timeout 120 s, written to `<name>.part` then renamed | none |

**What a timeout means (httpx semantics, not a deadline).** `timeout=T` in httpx is per operation: `T` to connect,
`T` for each write, `T` for each read. The Rust client reproduces that, not one deadline for the whole request: a
POST may take `T` to connect, `T` for each chunk of the body to be taken by the socket (the body goes out in 64 KiB
frames and hyper asks for the next when the previous is written), `T` from the last chunk to the first byte of
the reply, and `T` for each chunk of the reply. So a 300 s upload that keeps moving is never cut off and one that
stalls for 300 s is (tested against a throttled server). Long polling is the same rule with `T` = 65 s: the 50 s
the server holds the request is inside the wait for the first byte. Two approximations, both harmless: hyper may
poll a frame ahead of the socket by its write buffer (about 400 KiB), and the connect wait and the write waits share
one clock that restarts at each chunk. A download's `T` is per chunk (idle) as before.

**Offset handling** is in the channel (`TelegramChannel::run`, S16 19.6). It keeps the offset itself, `update_id + 1`
(`bot.py:238`), and saves it to the `OffsetStore` **before** the update is handled (at-most-once), pinned by three
tests in `test_bridge_telegram.py` (`:83`, `:96`, `:114`). An update that decodes to nothing (a channel post, a chat
that is not ours) still advances it. Python's `update["update_id"]` and `store.set_offset` raise when they fail,
which ends the poller and so the bridge (`main.py:253-257`); `run` does the same, returning an error, instead of
carrying on without advancing (that would ask Telegram for the same updates again at once, a hot loop). The
`getUpdates` reply is read as `json.loads` reads it (`pyjson`): a lone surrogate, `NaN`, `1e400` and integers of
any size are accepted, as Python accepts them, so such an update never makes a whole batch "not JSON". The other
Bot API replies (`getMe`, `sendMessage`, `getFile` ...) are read for the envelope with `pyjson` as well and then
handed on as `serde_json` values: they hold ids, ASCII and text we sent ourselves, so none of those four can arise
there (and where one did, it would become U+FFFD or `null` in a field nobody reads).

**Differences from httpx, accepted and documented.** No `User-Agent`, `Accept` or `Accept-Encoding` header is sent
(httpx sends `python-httpx/<version>`, `*/*` and `gzip, deflate`); the Bot API does not look at them and does not
compress replies. Trust roots are the operating system's store when `SSL_CERT_FILE` is not set (httpx uses
`certifi`'s bundle), so a root that one has and the other has not is a difference; `SSL_CERT_FILE` and
`SSL_CERT_DIR` are honoured as in 6.2. Proxy variables are ignored (6.2).

Timing is injectable. The client takes a `Clock` (sleep function) so unit tests check the schedule in virtual
time (no slow tests), while the contract tests still check real time. Two schedules are therefore tested twice
on purpose.

### 6.4 Secrets in errors

The bot token is in the URL path. Rule: no `Display` of a URL or a hyper error that includes the URL ever
reaches a log line, a Telegram message or `--check` output. The client maps every failure to a small enum
(`Transport`, `Timeout`, `Api{code, description}`, `BadReply`) with its own `Display`; the URL is never part of
an error value. Test (new): feed a transport failure and a 400 whose description contains the token string and
assert the formatted error and the log capture contain neither (Python's `--check` already prints
`Telegram error: getMe: Unauthorized`, pinned at `test_bridge_lifecycle.py:53`).

### 6.5 Multipart

`sendDocument` and `sendPhoto` (there is no `sendVoice` anywhere in the bridge) are `multipart/form-data`. About 60 lines of
hand-rolled body building (boundary, field parts, a file part with the original name), tested with the fake's
parser. No multipart crate. The part order and field names are copied from `telegram.py` and pinned by the
new attachment tests (section 9).

Byte parity with httpx 0.28.1 in the part headers: `name` and `filename` go through `_format_form_param`
(`"` becomes `%22`, `\` becomes `\\`, and the control characters U+0000 to U+001F except ESC become `%XX`, upper
case); a file part has `Content-Type` from Python's `mimetypes.guess_type(filename)`, else
`application/octet-stream`. The guess is reproduced from Python 3.12.3's built-in table plus the files of
`mimetypes.knownfiles` read at run time in Python's order (`/etc/mime.types` first), so **the server's
`/etc/mime.types` decides**, as it does for the Python bridge: `.md` is `text/markdown` where that file says so and
`application/octet-stream` where it does not. The tests carry values taken from Python on the WSL host and are
skipped where `/etc/mime.types` is missing.

## 7. Decisions 7 and 8 (watchers): the Rust `watch-spec`, the engine, and what parity needs

This section covers decision 7 and sets up 2a and 2e.

### 7.1 The v2 watchers read unchanged

Deployed watchers are specs in the tools daemon's store (approved snapshots with a hash), read by the bridge
through `watch.list` and `watch.get` over the tools socket. The Rust bridge reads exactly the same snapshots
and must compute exactly the same hash (`snapshot_hash`, 12 vectors) and trigger identities
(`trigger_identity`, 28 vectors). If any hash differs, an approved watcher looks changed and is refused until
re-approved by the owner. That makes hash parity a stop-ship property, so 2a's gate is vector parity before
anything else is built on it.

### 7.2 What `watch-spec` contains

Port of `ampi_tools/watch_spec.py`: `parse` (TOML with the file set, expected name), `render` (template
expansion), `condition`, `lookup`, `check_output`, manifest, risk, `snapshot_hash`, `trigger_identity`,
`schema_prompt`, `describe`, `trigger_text`, `is_write`, path checks, and the agent-tool rules that stop a
failed acting run from being retried. Also the `ampi_tools.permissions` constants the bridge uses
(`OUTSIDE_TOOLS` at `:42`, `MAX_ROLE` at `:52`, `watcher_scope` at `:80`, `topic_scope` at `:84`), mirrored as
Rust constants with a vector test that dumps them from Python (the plan's requirement).

### 7.3 Traps, each with a vector requirement

1. TOML parsing: Python `tomllib` against the `toml` crate. Integer and float distinctions, key order, bare
   keys, inline tables, datetimes. Vector: the 51 `spec_starter` specs plus new specs for every accepted and
   every rejected construct.
2. `_as_text`: floats are formatted with `:g`. Rust has no `:g`; implement it with vectors covering `1e16`,
   `1e-5`, `0.1+0.2`, `-0.0`, `nan`, integers-as-floats.
3. Hash input (corrected): `snapshot_hash` (`watch_spec.py:303-307`) is not JSON. It sorts the file paths and
   feeds sha256 with `path + NUL + sha256-hex(raw file bytes) + "\n"` per file. No formatter is on that
   path. `pyjson` is on the `trigger_identity` path only (`:573`: `json.dumps(ident, sort_keys=True)`, default
   separators, `ensure_ascii` on) and on the DB text columns.
4. Regex: `web.change` `ignore` patterns are user text, compiled and searched with `re.I`. Rust `regex` is
   not equivalent (no lookaround, different `\w`, `\s`, case folding). `fancy-regex` is closer but still not
   identical on Unicode classes. Two mitigations: (a) a Python-side pre-flight that runs every pattern of every
   deployed watcher through both engines on a test corpus and fails on a difference; (b) parity vectors on the
   corpus. The owner should see the pre-flight result before 2e (Q4). Watchers with a pattern the Rust side
   cannot compile are refused at load, never silently skipped.
5. Time, the largest trap. Python compares and subtracts aware datetimes with the same `tzinfo` as naive wall
   clock, not instants. `_at` uses `slot <= now` and `now - due > LATE_LIMIT`; across a DST gap or overlap that
   differs from instant arithmetic by an hour. The Rust version must use civil (local wall-clock) arithmetic
   for these, not `Timestamp` differences. jiff's `compatible` disambiguation matches Python's `fold=0` for
   gaps (skips forward) and overlaps (first occurrence); jiff reads the system zoneinfo like `ZoneInfo`.
   `_every` divides `timedelta` by `timedelta` as float and truncates with `int()`. Vectors (new): one
   file of `(trigger, last_state, now) -> (fire?, new_state)` triples around both DST transitions of
   `Europe/Berlin`, `America/New_York`, and a zone with a half-hour offset, plus leap day, plus midnight
   boundaries; generated by Python, asserted in both languages.
6. JSON text columns: `read_back` still compares the raw JSON text of `wt_triggers.state`, `wt_items.item`,
   `wt_parked.ctx` (rule R1). Rust's formatter must emit `, ` and `: ` separators, `\uXXXX` escapes with
   surrogate pairs for `ensure_ascii`, insertion order (`preserve_order`), and Python float repr (`repr`
   shortest round trip, `1e16` as `1e+16`, integers-as-floats as `1.0`). `json_text` has 46 cases; add floats,
   large ints, nested empties, and lone surrogates (which Python rejects at encode).
7. `web.change` line filtering and the `pipeline` helpers (`_defang`, `_unlink`, `_json_from_text`,
   `json_schema_for`): string transforms with Python Unicode semantics (section 10).

### 7.4 The engine

`watch/engine.py` (901 lines) is a scheduler plus step interpreter: triggers poll (`triggers.py`, 228), items
queue in `wt_items`, runs execute steps (`adapter` via `watch.run` on the tools socket; `llm` via the claude
runner in mode `agent` or `text`; `notify` via Telegram), caps and retries apply, failures park items
(`wt_parked`), `recover` runs at start, `test`, `propose` and builder flows go through the control socket,
status files are written for the dashboard. All state is in SQLite and files, so a Rust engine started on a
Python-written database continues, and the reverse (switch-back). The order of side effects (write the item
row, then the run row, then the call) is copied, because the `wt_runs.status` and `wt_items.status` values
are pinned by the harness (`test_bridge_watchers.py:151-154`).

Engine semantics that need new vectors or tests before porting are listed in section 9 (E-group). The engine
starts 3 s after the bridge (the contract test waits for it), a constant to copy.

## 8. Decisions 5 and 6: processes and SQLite

### 8.1 Spawning claude

Without `unsafe`:

- `tokio::process::Command` with `args`, `env_clear` then the cleaned environment, `current_dir`, stdin,
  stdout, stderr piped. No shell, ever. (`kill_on_drop(true)` and drop-based cancellation were wrong here:
  they SIGKILL at once. Replaced by S2.)
- Prompt: written to stdin after spawn, then stdin closed. `on_spawn` (registers the pid with the runs
  registry and with `runs.register` on the tools daemon) runs before the write, as Python does (`:184-227`),
  because the watchers and permission sockets resolve the caller by pid and the child may connect at once.
- Cleaning: `clean_env` drops `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN` and the bot-token variables;
  everything else passes through (pinned). `AMPI_ORIGIN` set when an origin is given.
- Timeout: `tokio::time::timeout` around `wait_with_output`-style collection, then `_stop`.
- `_stop` (`:293-303`): SIGTERM, wait 10 s, SIGKILL, via `rustix::process::kill_process` (safe). Only the
  claude pid is signalled, as in Python (pinned: `test_a_claude_that_ignores_sigterm_is_killed_after_ten_seconds`,
  reply at `>= 10.5 s`, and `children_of(bridge.pid) == []`).
- Process groups: Python uses neither `setsid` nor a group, so the Rust bridge uses neither. A group
  (`process_group(0)`) is tempting because it would also reap grandchildren, but it changes behaviour
  (signals from the terminal, `kill` of the group) and rule 5 forbids new behaviour. Follow-up (section 16):
  the cgroup already contains grandchildren; `KillMode=control-group` on the unit already reaps them at stop.
  Unchanged.
- `/proc/<pid>/environ`: the Rust bridge calls `rustix::process::set_dumpable_behavior(NotDumpable)` first
  thing in `main` (rustix 1.1.6, `prctl.rs:140`; safe). This is the same prctl as `make_undumpable`. Test:
  `test_a_run_cannot_read_the_bridges_environment` unchanged, and a new unit test that reads the dumpable
  flag from `/proc/self/status` equivalents is not possible, so the contract test is the check (corrected: a
  unit test of the dumpable flag is possible, through rustix `dumpable_behavior()`). The token
  must also never be in `cmdline`: it is read from the environment and not passed in argv (copy of Python).
- Stdout/stderr size: Python buffers whole output in memory. The Rust version does the same (the same cap,
  none; a run that prints gigabytes is a claude bug and the unit has `MemoryMax=2G`).
- Retry: one retry on "no conversation found" or "already in use", comparing stderr/result text exactly as
  `run_turn` does.

`pre_exec` is `unsafe` in tokio and is avoided. Nothing in the bridge needs it: no `setsid`, no resource
limits (the unit sets them), no fd juggling (tokio closes fds above 2 via CLOEXEC).

### 8.2 SQLite

Crate: `rusqlite` with `bundled`, because the server's system SQLite version is not under our control and a
dynamic link breaks the static musl build. Requires owner sign-off (rule 8 does not list it, Q2) and brings C
code into the build (13.2).

Compatibility rules:

- The same file `bridge.sqlite3`, the same tables, columns, types, defaults, indexes. Python's `store.py`
  `executescript` defines the schema; the Rust side contains the same DDL text verbatim and the same
  ALTER-ordering (`ALTER TABLE ADD COLUMN social`, then `skills`, each guarded by a column check).
  `schemas/*.json` (stage 0) pins the schema; Rust must pass `read_back.py` on a database it created and on a
  database made by `make_sample_dbs.py`.
- Pragmas set explicitly, not left to defaults: `foreign_keys` off (Python's default, and the schema has no
  FKs the porter should switch on), `journal_mode` default (DELETE; do not turn on WAL, because the file is
  shared with a possible switch-back to Python; corrected: the dashboard does not read this file), `busy_timeout`
  5000 ms (Python `sqlite3.connect` default is 5 s; it matters because the bridge itself opens two connections,
  the store's and the watchers' `WatchDB`, so they can block each other).
- Autocommit semantics: Python's `sqlite3` module opens implicit transactions before DML. Rust code uses
  explicit transactions where Python did `commit()`; the places are listed from `store.py` and `db.py` in the
  porting checklist, because a missed commit loses data after a crash and an extra one changes isolation.
- Connection model: one `Mutex<Connection>` per Python connection (two, as in Python), never held across
  `.await`; DB work runs in `spawn_blocking` or a dedicated thread. (Corrected: Python has two connections,
  not one.)
- Time: ISO UTC seconds with `+00:00` (`2026-12-07T10:00:00+00:00`), produced by `jiff` or plain integer math.
  Vector test: 20 timestamps including leap seconds boundaries and year ends.
- JSON columns: through `pyjson`. `skills` and `watch_state` use default `json.dumps` text; the watcher
  tables per 2 above. `json_columns` vectors extended (section 9).
- AUTOINCREMENT: `wt_items` ids continue across Python and Rust; verified by a new test that inserts in
  Python, in Rust, then in Python.
- Migrations: none new in stage 2 (rule 3: a schema change is done in both languages at once). If the owner
  wants any, it is a separate change after the switch.
- Switch-back: because the file format, pragmas and journal mode are unchanged, the Python bridge opens a file
  written by Rust. The test is explicit (13.4): start Python, drive some traffic, stop; start Rust, drive some
  traffic, stop; start Python, drive some traffic; `read_back.py` at each stop.

## 9. What the stage 0 harness does not cover yet, and what is added first (rule 4)

Stage 0 covers the main paths and the faults. The following bridge behaviours have no contract test and no
vector. Each group below becomes tests (marked) that run against the Python bridge first, so that Python is
shown to pass them before Rust is allowed to be judged by them. Names are proposals; they go in
`tests/contract/` as new files or additions.

Group A (text and rendering, gate for 2b; vectors, no process):

- A1. Command parsing and `@bot` targeting (`/cmd@name args`, case, trailing spaces, group vs private).
- A2. `reactions.parse` and `clean`: the REACT line, `NO_REPLY`, edge cases (multiple lines, trailing text).
- A3. `_tagged` UTF-16 offsets (entities and mentions around astral characters), `_for_ampi`, `_forward_note`,
  `_hidden_links`, `_safe_name`, `_join_items`, `DASH_KEY` scrub (`([#?&])k=[A-Za-z0-9_-]{43}`), `_build_prompt`.
- A4. `persona.clean` and `persona.prompt`, `abilities.note`, chat log line format and `conversation_dir`.
- A5. Approvals pure functions: `card_text`, `fit` (UTF-16 aware), `shown_len`, `choices_of`;
  `permissions.describe` and `visible()` (unicodedata categories).
- A6. Unicode behaviour of `text.py`: whitespace (U+001C to U+001F count as whitespace in Python), `\w` on
  non-ASCII, `str.strip`, `split`, `splitlines` (U+2028, U+0085), combining characters, astral characters,
  RTL marks, zero width joiners. Today 64 `markdown_to_html` and 25 `split_markdown` vectors exist and none
  tests these; add at least 60.

Group B (claude invocation, gate for 2c; argv/env vectors):

- B1. A full `build_args` matrix: tools, `setting_sources`, `system_prompt`, `json_schema`, `watchers_edit`,
  `extra_denied`, model, resume vs new session. Today 4 scenarios (private, private_permissions, group,
  watcher_agent); target at least 20.
- B2. Social mode argv and env: `social_setup`, `SOCIAL_DENIED`, `AMPI_SOCIAL_TOOLS`.
- B3. `is_browse_rule`, `without_browse`, `watcher_tools`, `scope_tools`, `COMMAND_RUNNERS`,
  `watcher_thread_id` (crc32).
- B4. The golden normalisation of the MCP command: today it normalises Python's command to `<python>` and the
  args to the Python module. Add a `<rust-bin>` variant (command is the Rust binary, args `[]`) so the same
  golden passes both. The env of the MCP config (`AMPI_PERMISSION_SOCKET`, `AMPI_RUN`) is unchanged.

Group C (the bot as a process; contract tests with the fake Telegram, gate for 2d):

- C1. Owner commands: `/new`, `/reset`, `/model`, `/persona`, `/protect`, `/status`, `/react`, `/info`,
  `/dashboard`, `/watchers`, `/watcher`, `/social`, `/topic` (each: reply text, state change in the DB,
  restriction to the owner's private chat).
- C2. Attachments: download (`.part` rename, size limits, the `inbox/mail` rules), voice transcripts through
  tg-reader, `SEND_FILE` upload, multipart field names.
- C3. Protected-chat batching and album batching, group batching and mentions.
- C4. Topics, `info_ui` pages, `device_quiet` (20 s) and reactions.
- C5. Token never in logs or errors (6.4), the `--check` output for a profile without a CLAUDE.md note, config
  validation per key (each rejected key: exit 2, empty stdout).

Group D (MCP servers; contract tests, gate for 2c):

- D1. No test spawns the MCP servers today: `fake_claude` adds their environment but does not launch them.
  New `test_mcp_permission.py` and `test_mcp_social.py`: read the command from the observed `--mcp-config`,
  spawn it, speak JSON-RPC over stdio (`initialize`, `tools/list`, `tools/call`), with a fake permission socket
  and fake `instagram` and `threads` executables. Exercise: protocol version `2025-06-18`, tool names and
  schemas, the `approve` call blocking until the fake socket replies, the 1800 s wait (checked with an
  overridable env, not real time), `install_system_packages`, result text rules of the social server, the
  exception result text `"{name} failed (ExcName)"`, `AMPI_SOCIAL_TOOLS` filtering. These run against the
  Python modules now and must pass unchanged against the Rust binaries.

Group E (engine; vectors and tests, gate for 2e):

- E1. Trigger `poll` functions: `_every` truncation, `_at` with DST vectors (7.3, item 5), `web.change` line
  filtering, `LATE_LIMIT`.
- E2. `pipeline` helpers and `json_schema_for`.
- E3. `_failure`, `TRANSIENT`, `REFUSED` classification.
- E4. Engine paths: caps, retry, parked and resume, recover at start, `test`, `propose`, builder flow,
  `sync`, status files. Today the harness runs exactly one engine run (`test_one_watcher_engine_run_...`);
  Python unit tests `test_watch_engine.py` (469 lines) describe the rest and are used as a source of cases,
  then re-expressed against the socket and the fake tools daemon so they are language-independent.
- E5. Control socket matrix: every command in `READ_CMDS`, `PRIVATE_CMDS`, `LIMITED_CMDS`, `BUILDER_CMDS` from
  each caller class (private run, group run, forwarded run, builder run, social run, outsider, child of a run,
  grandchild at 64 and 65 hops); social mode gets only `run instagram-dms`, once per 600 s.

The Python unit tests that have no process aspect (`test_bot` 264 lines, `groups` 225, `protect` 327,
`reactions` 115, `persona` 100, `runner` 104, `chatlog` 67, `text` 50, `topics` 464, `cards` 151,
`watch_engine` 469, `config_store` 110, `dashboard_command` 48, `attach` 237, `social` 338, `permissions`
397) are the case source for the Rust unit tests, ported by hand. They are not the acceptance bar (the
harness is). They are the reason the effort estimate has a test line for every sub-stage.

Estimate of new test material before the port: about 2,000 lines of Python tests and generators and about 600
vectors (raised to 4,000-5,000 lines by S11), which is roughly a quarter of the stage's work and the part with
the best value per hour. Group lists are extended by S10 (more behaviours) and the Python unit tests to read
as case sources also include `test_watch_spec`, `test_relay`, `test_origin` and `test_watchers`.

## 10. Text: lookaround, Unicode and Python string semantics

`text.py` uses lookbehind and lookahead. Rust's `regex` has neither. Options:

1. `fancy-regex` (supports lookaround and backreferences; backtracking, so a step limit is mandatory against
   catastrophic patterns).
2. Hand-written scanners: faster, no dependency, riskier; every regex becomes 20 to 60 lines.

Decision (superseded by S5; it contradicted section 4, which lists `fancy-regex` for Python-compatible
regex generally): hand-written scanners for the fixed `text.py` rules, and `fancy-regex` only for user data.
If the owner declines `fancy-regex` (Q2) the `ignore` feature loses lookaround and non-ASCII case folding and the
pre-flight (7.3.4) says which deployed watchers are affected.

Python semantics the Rust port must define explicitly in `tg-text` helpers, each tested by the A6 vectors:
`is_space(c)` as `str.isspace` (includes U+001C..U+001F, U+0085, U+00A0, U+1680, U+2000..U+200A, U+2028,
U+2029, U+202F, U+205F, U+3000), `is_word(c)` as Python `\w` (Unicode alphanumeric plus `_`, per
`str.isalnum`: letters and all numeric categories including No and Nl, but not combining marks), `strip`,
`split()` with no argument (splits on the space class, drops empties), `splitlines` (boundaries: `\n`, `\r`,
`\r\n`, `\x0b`, `\x0c`, `\x1c`-`\x1e`, `\x85`, U+2028, U+2029; used at `triggers.py:178`), and UTF-16 length
for Telegram offsets (`utf16_len`). Rust's `char::is_whitespace` already includes U+0085 and differs from Python
only at U+001C..U+001F; the regex crate's `\w` and `\s` differ more (marks in, No out). The helpers are explicit
instead of using the std names.

The chunk limit `CHUNK_LIMIT = 3800` is counted in code points in Python; the Telegram limit is UTF-16 units
4096. Keep code points (the derived value must match); a vector with astral characters near the limit
covers it.

## 11. Decision 8: the MCP servers (D-RW-8)

Two binaries shipped with the bridge: `permission-mcp` and `social-mcp`. Both are stdio JSON-RPC servers
speaking protocol 2025-06-18 and are spawned by claude from the `--mcp-config` the bridge writes.

### 11.1 permission-mcp

A port of `permission_mcp.py` (158 lines): tools `approve` and `install_system_packages`; connects to
`AMPI_PERMISSION_SOCKET` with `AMPI_RUN` identifying the run; one request per connection (JSON line); waits up
to 1800 s for the reply (env override for tests, not documented to users). std only: blocking `UnixStream`,
serde_json. No tokio (rule 8, a small program). Output format of `tools/list` and `tools/call` byte for byte
(compared to Python in D1).

### 11.2 social-mcp

A port of `social_mcp.py` (100 lines) with one real change in mechanism, none in behaviour: Python calls
`instagram_main` and `threads_main` in process; D-RW-8 says the Rust server spawns the existing Python
`instagram` and `threads` commands as children, no shell, with `AMPI_ORIGIN=forwarded:social`, and returns
stdout and stderr as today:

- Result text `(out + (err if failed else "")).strip() or ("failed" if failed else "Done.")`, with
  Python's `strip` (A6 semantics); spawn failure or crash gives `"{name} failed (ExcName)"` with the same
  name shape (the exception class name is not available, so the Rust side maps spawn errors to a fixed set of
  names: `OSError`, `TimeoutError`, `SystemExit`; documented, vector-tested).
- `AMPI_SOCIAL_TOOLS` selects the tools.
- Finding the commands: they are in the venv, `/home/assistant/app/.venv/bin`, which is not in the unit's
  PATH. (Superseded: no new config key, and social-mcp itself is in question; see S7 and S9.)
- Same stdio capture and exit semantics: `failed` is a non-zero exit code.
- `AMPI_ORIGIN=forwarded:social` is set for the child; the rest of the environment passes through as today.

### 11.3 Wiring

`permissions.mcp_setup` writes `command=<rust bin>`, `args=[]` (the Rust server needs no `-I -m`), env as
before. `bridge_claude_args.json` goldens accept a `<rust-bin>` normalisation (B4). The Python modules stay
installed for switch-back; the config the Python bridge writes still points to them, so switch-back needs no
edit.

## 12. The rest of the process: runtime, sockets, shutdown

Runtime: tokio multi-thread with 2 worker threads (the unit allows 150% CPU). dash uses `current_thread`
because it is a trivial server; the bridge has a blocking SQLite thread, long polls and child processes, and
`current_thread` would make a long SQLite call stall the pollers. mimalloc as global allocator (musl's
default is slow under the thread pattern; D-RW-6 produces musl). Memory is checked by `scripts/rust-memory.py`
in 2f against a budget set from the Python bridge's measured RSS.

Shutdown: SIGTERM (tokio `signal`) sets a token; pollers stop at the next iteration; running claude children
get `_stop`; the bridge waits for them (the contract test requires `process_gone(run["pid"])` before the
bridge exits, and exit code 0), with `TimeoutStopSec=30` as the outer bound. SIGINT the same.

**The shutdown order 2v must use (2c-fixc; the permission broker with a question open).** (1) Stop the pollers (cancel
and await them: no new messages, no new runs). (2) Cancel the runs' tokens and **await every run**: each child gets
`stop` (SIGTERM, 10 s, SIGKILL, reap; its pipes stay open meanwhile), then `on_exit`, then its `RunGuard` drops, which
withdraws the run's open questions (chat-log line, edit of the message) and answers a caller that is still connected
with "No answer from the owner (they didn't reply in time, or the task ended)...". (3) Complete the broker's stop future
and **await `PermissionBroker::serve`**: it closes whatever is still open without a reply, writes the same withdrawal
for it, and returns only when that clean-up is done (at most 5 s). (4) Only then close the channels (the Telegram HTTP
client) and the store: the withdrawal edits the owner's message and appends to the chat log. What Python does: `close()`
is never called; the pollers and the bots' tasks are cancelled in `serve`, and the broker's connection handlers are
cancelled by `asyncio.run`'s teardown, after the `httpx` client is closed. A cancelled `_ask_owner` writes the
`Approvals` chat-log line `... ⏹ Withdrawn (the task ended).` first (synchronous), then tries to edit the message,
which races the closing client (so the edit may be lost); the MCP side sees end of stream, or the "No answer ..." reply
when the run ended first. Rust makes the log line and the edit deterministic and keeps the rest.

**Deliberate deviation: the order of the child's environment.** The runner's `Env` keeps Python's `dict` order and
precedence (`os.environ`, then `extra_env`, then `AMPI_ORIGIN`, which keeps its place if already set), so the set of
variables and their values are exactly Python's. But `std::process::Command` holds the environment in a sorted map, so
the child's `environ` (`/proc/<pid>/environ`) is in sorted order. Nothing reads that order (claude does not). Spawning
through `env -i NAME=VALUE... prog` would keep it, but adds a second program to the launch path, a moment when the
registered pid is `env`, and failure modes of its own; it is not done.

Sockets: permission socket and watchers socket bound under `RUNTIME_DIRECTORY` with umask 0o077 (mode 0700,
pinned at `test_bridge_watchers.py:47`), removed at start if stale, removed at stop. Umask is set with
`rustix::process::umask` inside a guard held only across `bind`, in a single-threaded moment at start (the
umask is process-wide; a bind race with another thread creating files would be a bug, hence at start only).

Config: `config.py` (367 lines) is ported with the same keys, defaults and errors; `FORBIDDEN_FLAGS` refused,
`telegram_api` https only, `zone()` through jiff, `[tools]` paths. The reader accepts everything Python's
`tomllib` does for these keys (A6 vectors for config, C5). Unknown keys are ignored as in Python (confirmed by
reading `config.py`; verified by a test).

`--check`: same output lines, same exit codes (2 config, 1 failure, 0 OK), `claude --version` with a 60 s
timeout.

## 13. Decision 9: deploy and switch back

### 13.1 Mirror of stage 1b

`deploy/install-bridge.sh` (new, modelled on `install-dash.sh`): `--rust PATH` or `--python`; for `--rust`:
verify the binary against `rust/dist/manifest.txt` (sha256), copy it to `/usr/local/lib/ampi-bridge/` (root-owned, 0755; not `/home/assistant/app`, see S8), write a
drop-in `claude-assistant.service.d/rust.conf` with an empty `ExecStart=` then the new `ExecStart=`,
`daemon-reload`, restart. `--python` removes the drop-in, reloads, restarts. The unit file itself is not
edited: the sandbox lines (`ProtectSystem=strict`, `ReadWritePaths=/home/assistant`, `ProtectProc=invisible`,
`IPAddressDeny=localhost` with `127.0.0.53/32` allowed, empty `CapabilityBoundingSet=`, `RestrictNamespaces`,
`LockPersonality`, `SystemCallArchitectures=native`, `NoNewPrivileges`, `MemoryMax=2G`, `CPUQuota=150%`,
`TasksMax=256`, `RuntimeDirectory=claude-assistant` mode 0700, `TimeoutStopSec=30`) stay (rule 6). Two
things need an explicit check (not a change): the tokio runtime and rusqlite's bundled SQLite make no syscalls
the `SystemCallArchitectures=native` unit forbids (it filters architecture only), and `TasksMax=256` is enough
for 2 workers plus a blocking pool of default 512 threads, so the blocking pool is capped (`max_blocking_threads`
32) in the binary.

The binary args: `--config /home/assistant/config.toml` as Python (same CLI, including `--check`). The unit's
`EnvironmentFile=/etc/claude-assistant/env` is untouched; it is a secrets file and is not opened by this
design.

### 13.2 Build

`scripts/rust-release.sh` gets a second artifact, `ampi-bridge`, `permission-mcp`, `social-mcp`, all listed in
`rust/dist/manifest.txt` as `SHA256  <name>`. Target `x86_64-unknown-linux-musl`, static, per D-RW-6.

The build machine finding (WSL Ubuntu 20.04.6, rustc/cargo 1.89.0): only `wasm32-unknown-unknown` and
`x86_64-unknown-linux-gnu` targets are installed; the musl target is not installed and `musl-gcc` is not
present. Dash is pure Rust, so adding the target was enough. The bridge brings C code (bundled SQLite through
rusqlite, `ring`, mimalloc), which needs a C compiler targeting musl: `apt install musl-tools` (owner step, Q1).

Order: a build spike (a hello-world crate with rusqlite bundled, ring and mimalloc, built for musl and run on
the server) before any other 2c work. Fallback if musl proves painful: a glibc binary built on 20.04
(glibc 2.31) runs on the server's 24.04, dynamically linked against libc only; this amends D-RW-6 and needs
the owner's say. The decision is made on the spike's result.

`rust-check.sh` runs the same checks as for dash (fmt, clippy `-D warnings`, tests, Leptos greps that do not
apply to the new crates, cargo-deny if installed) over the whole workspace; the `GIT_CONFIG_PARAMETERS`
mapping of the shared URL stays. New: a grep that fails if `unsafe` appears or if `.unwrap()` appears outside
tests, as a belt over clippy.

### 13.3 Order of the switch

1. Pre-flight (owner present or a worker with read-only server access is not assumed): `claude-assistant
   --check` on the Python bridge (baseline), the regex pre-flight (7.3.4), a database backup copy
   (`bridge.sqlite3` copied with `sqlite3 .backup`, not `cp`, by the install script; the backup path is
   printed).
2. Build and verify the manifest on the build host; copy to the server; the script verifies sha256.
3. `install-bridge.sh --rust` while no run is active (the script refuses if a claude child of the unit exists,
   `--force` overrides, because a switch kills the run; Python's own restart has the same effect).
4. `--check` with the Rust binary (the script runs it before the restart and aborts on a non-zero exit).
5. Restart; watch the first hour: Telegram answers, a test message round trip, a permission card, a watcher
   run, `journalctl -u claude-assistant`.
6. Soak (section 13.5).

### 13.4 Compatible state and switch-back

Everything the two bridges share is unchanged: `config.toml`, `bridge.sqlite3` (13 tables, pragmas and format
as 8.2), `RUNTIME_DIRECTORY/*.sock`, the workspace directories, the chat logs, `inbox/`, the status files read
by the dashboard, the `claude` session ids in `conversations`. The Rust bridge writes nothing new. Switch-back
is `install-bridge.sh --python`: remove the drop-in, reload, restart; the Python bridge starts from the same
database. The Python code is kept (D-RW-6), including `watchers.py`, until the owner removes it after the
retention period.

Test: the three-way run of 8.2 (Python, Rust, Python) on a copy of a sample database, run by script in the
harness (`test_switch_back.py`, new), plus the mixed-version case where the dashboard (Rust) and bridge (Rust)
and the tools daemon (Python) run together.

Rollback triggers (decided now, applied by the owner): a Telegram message unanswered for more than 2 minutes
without a claude child; an unhandled panic in the journal (panic is abort, so the unit restarts: any
restart loop of 3 in 10 minutes); `read_back.py` failing on the live database copy; a hash mismatch for any
approved watcher in `watch.list`.

### 13.5 Soak

Seven days on the server with the Python bridge as the immediate rollback. Daily: the journal scan for
`ERROR`/`panic`, RSS against budget, a count of unanswered updates (offsets versus Telegram), and a diff of the
set of `wt_runs.status` values against the preceding week. Exit criterion: seven days without a rollback
trigger and one deliberate switch-back drill done on the live system (owner awake).

## 14. Effort, and what can be built overnight

Honest numbers. They assume the harness works as described and the oracles (Python) are available. They
include new tests and vectors (section 9) but not review time. "Worker" means an autonomous agent session with
no network beyond the repo and the local registry; "owner" means decisions or a physical step.

| Sub-stage | Rust lines (est.) | Test/vector lines (est.) | Elapsed, one focused person | Worker overnight? | Needs the owner |
|---|---|---|---|---|---|
| 2a `watch-spec`, `pyjson` | 3,000 | 2,500 (incl. vector generators) | 1.5-2 weeks | Yes, with the vector generators written first; high verification value | Q2 (toml, jiff, fancy-regex), Q4 (regex pre-flight run on the live watcher specs) |
| 2b `tg-api`, `tg-text`, cert fix | 2,200 | 1,800 | 1.5 weeks | Yes: the cert fix must be reviewed (harness change) | none after Q2 |
| 2c config, store, runner, permission socket, MCP bins, `--check` | 4,500 | 2,800 | 2-3 weeks | Mostly: the build spike (musl) cannot run until `musl-tools` is installed | Q1 (musl-tools), Q2 (rusqlite), Q3 (exit code) |
| 2d bot, approvals, attachments, tools-socket client | 5,500 | 3,000 | 2-3 weeks | Yes in pieces (commands, batching, attachments, approvals as separate tasks) | review of the visible text of owner commands |
| 2e watchers engine, control socket, pipeline | 4,500 | 3,500 | 2-3 weeks | Yes; DST and regex parts need a reviewer | Q4, review of E-group vectors |
| 2f deploy, soak | 600 | 400 | 3-5 days plus 7 days soak | Scripts yes; switch no | the switch, the drill, the soak |
| Group A-E tests (Python side, before porting) | n/a | 2,000 (counted above) | 1-1.5 weeks | Yes: independent of the Rust work, and can start tonight | review |
| Total | ~20,000 Rust | ~14,000 | 10-13 weeks single person; 5-7 with two workers in parallel and review | | |

Python-to-Rust expansion of about 2.5 to 3 times in lines is normal (explicit error handling, types, no
dynamic dicts): 6,144 real lines plus ~1,500 outside become ~20,000. The estimate bands are wide; the
engine and bot have the widest. The plan's "~8,100 Python lines moved" corresponds to this.

What a night worker can do, in order of value: (1) the Python-side group A to E tests and vectors (no Rust
needed, runs on WSL's 3.12 through `scripts/contract.sh`); (2) 2a, because it has a Python oracle and no I/O;
(3) 2b's text and Telegram client against the fake, once the cert fix is reviewed; (4) skeleton crates and the
rpc server module with its own tests. What must not be left to a worker: the harness cert change (reviewed),
the deploy script (reviewed), anything touching the live server, the dependency sign-off, the switch.

Parallelism: A to E tests, 2a, and the build spike are independent and start together. 2b and 2c share only
`pyjson` and the HTTP stack; 2d needs both; 2e needs 2a and 2c. Two workers in parallel from week 2 is the
right size; three would collide in `ampi-bridge`.

## 15. Risks and open questions for the owner

Real risks, short:

1. Time arithmetic (7.3.5): a wrong DST rule fires a watcher an hour early or twice, once a year, unobserved
   in tests unless the vectors exist. Mitigation: vectors, generated by Python, around every transition.
2. Regex semantics for user `ignore` patterns: a pattern that compiles differently silently changes what a
   watcher ignores. Mitigation: the pre-flight and refuse-on-difference.
3. Hash drift (7.1): any difference in hashed JSON makes an approved watcher look changed. Mitigation: 2a's
   gate; the daemon (stage 3) shares the crate.
4. JSON text and float repr (7.3.6): `read_back` compares raw text; one `1e16` formatted differently breaks
   it. Mitigation: `pyjson` vectors with floats.
5. The harness cert (6.2): without the fix every Rust Telegram test fails for the wrong reason. Mitigation:
   done first and reviewed.
6. Build prerequisites (13.2): musl and C dependencies are not provable until the spike runs.
7. One unobserved path: the engine's behaviour over weeks (recover after crash, parked retry) has one harness
   run today. Mitigation: E4, and the soak.
8. The unit's PATH lacks the venv bin for `social-mcp`: needs the `bin_dir` key (11.2). If the owner does not
   want a config key, the alternative is a drop-in `Environment=PATH=...`.

Open questions (superseded: the single ordered list is in S14, section 18; kept for the original wording):

- Q1. Install `musl-tools` on the build host (WSL, `apt install musl-tools`) and the musl rust target, or
  accept a glibc build (amends D-RW-6)? The spike is blocked on this. Recommendation: install; it is the
  smaller change.
- Q2. Approve `rusqlite` (bundled), `fancy-regex`, `jiff`, `toml` under D-RW-5 (rule 8 does not list them)?
  Recommendation: yes to all four; no alternative for rusqlite and toml.
- Q3. Exit code on a crashed poller: the Python bridge returns 0, so `Restart=on-failure` does not restart it
  after a start-up failure such as a `getMe` network error (`main.py:257-268`). Keep exit 0 for the first
  switch (identical behaviour), then fix in both languages? Or fix now in both before 2f? Recommendation:
  fix in both, as its own change before 2f, so the switch is not mixed with a behaviour change. Needs
  your yes because it changes restart behaviour.
- Q4. Run the regex pre-flight over the deployed watchers and the DST vectors' zone list (which zones do your
  watchers use?) before 2e starts? This needs read access to the live specs, which a worker does not have.
- Q5. unix-rpc Server: build in Ampi first and upstream after graph-doc (Option A, recommended), or have a
  Shared-crates branch (Option B)?
- Q6. `[tools] bin_dir` config key for the social server (11.2), or a PATH drop-in?
- Q7. Is a 7-day soak right, and who does the switch-back drill?
- Q8. Delete the dead `watchers.py` in Python now, or leave it until the Python bridge is retired?

## 16. Follow-ups (after the switch, not in stage 2)

- Fix the exit code (Q3) if not done before.
- Upstream the RPC server to Shared-crates after graph-doc merges and bump the pin.
- Process-group kill of claude children, if grandchildren ever leak (the unit's cgroup already contains them).
- Proxy support in `tg-api`, only if a deployment needs one.
- `tg-reader` client moves to the shared crate with the tg-reader port if D-RW-3 changes.
- Remove the Python bridge, `watchers.py` and the Python MCP modules at the end of the retention period.
- Consider WAL for `bridge.sqlite3` once Python is gone (separate schema/pragma change).

## 17. Done criteria for stage 2

1. `scripts/contract.sh` green with `AMPI_CT_BRIDGE` = the Rust binary, on 3.12.3, including every new test of
   section 9, and green with the Python bridge (same tests, same results).
2. All new vectors pass in Python and in Rust, byte for byte.
3. `scripts/rust-check.sh` green; no `unsafe`; cargo-deny clean with the four approved additions.
4. `rust/dist/manifest.txt` lists the three binaries; `install-bridge.sh --rust` verifies it; `--python`
   restores.
5. The three-way database run and the switch-back drill pass.
6. Seven days on the server without a rollback trigger.
7. The doc, the plan's stage 2 row and D-RW-8 updated by the plan's owner (this document does not edit the
   plan).

## 18. Changes after skeptic review 1 (override earlier sections)

Each item was checked against the code at 5ffdfbd. Where the reviewer was right it says so with the line; where a
detail differed, the item says that. Paths: `src/assistant_bridge/` unless stated, tests under `tests/contract/`.

S1. **Sub-stages re-ordered and re-gated (overrides section 3 and the gates in section 14).** Verified: the
old gate for 2b (`test_bridge_telegram`) needs a running bridge (config, offsets, runner, an owner message);
2c's gates (`lifecycle`, `permissions`, `messages`) need the bot (`/cancel` at `test_bridge_lifecycle.py:73`,
`pm:` callbacks at `permissions.py:314`); 2d needs pieces of 2e (`Control.on_spawn`, `main.py:216-217`;
`protected_chats`, `main.py:120-130`, which reads the engines' watchers; the `WatchUI` of `tgui.py`). Decision:
2a, 2b and 2c are gated by unit tests, vectors and virtual-time tests only (plus the MCP contract tests D1 in 2c,
which spawn the MCP binaries against fake sockets and need no bot). A vertical-slice sub-stage 2v is the first
contract-test gate. The control registry (`Control` on_spawn/on_exit and the runs registry) moves into 2c; the
tgui and `protected_chats` stubs (traits with a watcher-less implementation; `/watchers` answers "not ported yet")
move into 2d and are replaced in 2e. Letters stay stable; 2v sits between 2c and 2d.

| Sub-stage | Content | Gate (all must pass) | Size |
|---|---|---|---|
| 2a | `watch-spec`, `pyjson` (formatter and the parser of S5/S13), generated Unicode data (S5), `ampi_tools.permissions` mirror | vectors byte-identical in Rust and Python; unit tests. No process, no socket. Q2 answered first | L |
| 2b | `tg-text`, `tg-api`, harness cert fix | unit tests; `text_render`, `text_hashes` and new text vectors; retry and back-off schedule in virtual time against an in-process fake; the cert fix gated on its own (Python bridge green before and after) | L |
| 2c | config, store (rusqlite), runner with the S2 cancel design, control registry (`Control`, runs registry), rpc `Server` module (S4), permission socket and broker, MCP binaries (S7), `--check`, dumpable | unit, argv/config/json_columns vectors, virtual-time tests, a Rust integration test of the runner against the contract's fake claude (signals, S2), D1 MCP contract tests | XL |
| 2v | vertical slice: binary wiring of config, store, tg-api, runner, plain message path, offsets, `/cancel`, `pm:` permission buttons, restart message, poller supervision | first contract gate: `test_bridge_telegram`, `lifecycle`, `permissions`, the runner part of `messages` | L |
| 2d | rest of the bot: commands, batching, social, attachments, approvals relay (`ap:`), tools-socket client, device-quiet; tgui and `protected_chats` stubs | `messages`, `approvals`, new command/attachment/batching tests, with watchers stubbed | XL |
| 2e | watchers: engine, control socket, pipeline, triggers, real tgui, migrate only if kept (S9) | `watchers`, engine vectors, DST vectors | XL |
| 2f | lifecycle, memory, release and install scripts, switch | full harness and soak | M |

S2. **Cancellation is an explicit, awaited stop; never a dropped future (overrides the first bullets of 8.1).**
Verified: Python's cancel and timeout paths call `_stop` (SIGTERM, 10 s, SIGKILL, `claude_runner.py:293-303`),
from `:215-220`, and `finally` then runs `on_exit`, i.e. `runs.unregister` (`:221-224`). `kill_on_drop(true)` plus
drop-based cancellation would send SIGKILL at once and skip both. Decision: `kill_on_drop(false)`; the runner owns
the `Child` outside any `select!`; one `select!` over collection, the timeout and a cancel token (a
`tokio::sync::watch` or `Notify`, no new crate); the losing arms never own the child; every exit path (finished,
timeout, `/cancel`, bridge shutdown) goes through one `async fn stop(&mut Child)` that sends SIGTERM through
rustix, waits 10 s, SIGKILLs, and reaps; `on_exit` is awaited explicitly after it, on all paths, not in a `Drop`.
Shutdown cancels the token and awaits the tasks; it never aborts them. New contract test, listed among the tests-first
gaps (section 9, group B): the fake claude gets a mode that traps SIGTERM and writes the signal name to a file,
then exits; `/cancel` and the timeout each must leave "TERM" in that file (and nothing else before it), and the
fake tools daemon must see `runs.unregister` after the process is gone. The existing 10.5 s test covers the
SIGKILL leg. The same fake runs in 2c's Rust integration test, so this does not wait for 2v.

S3. **`snapshot_hash` corrected (7.3 item 3, fixed in place).** Verified `watch_spec.py:303-307`: sha256 of
`path + NUL + sha256-hex(raw bytes) + "\n"` per sorted path; no JSON. `pyjson` is needed for `trigger_identity`
(`:573`, `json.dumps(ident, sort_keys=True)`, default separators, `ensure_ascii`) and the DB text columns. The 12
`snapshot_hash` vectors need only raw-byte inputs, including non-UTF-8 content and path encoding (`path.encode()`).

S4. **Server: two disconnect modes, required per socket, no default (overrides 5; Disconnect part).** Verified:
the watchers socket reads the line first (10 s), then resolves the pid, then replies REFUSED as JSON
(`control.py:115-135`; pinned by `test_bridge_watchers.py:50` and `:53`), so there is no `pre_read` there: the
handler does it, and `pre_read` is dropped from the Rust use (it stays in the designed API only if another
consumer wants it). The permission socket's "gone" is EOF only (`permissions.py:167`, `reader.read()`; bytes
sent after the request are drained, a half-close withdraws). The designed `is_gone` counts any readable byte. Decision, with the
Vigla session's input: `Server::serve` takes a required `DisconnectMode` argument, with no `Default` and no
builder default, so every consumer must choose: `AnyByte` (the designed behaviour: buffered bytes, a readable
peek, or EOF) or `EofOnly` (poll for EOF, discarding data). Vigla's control channel needs neither; a third
variant `Ignore` (never gone) is proposed so such a consumer chooses explicitly, to be confirmed with the Vigla
session, not added until then. The permission socket uses `EofOnly`; the Rust `permission-mcp` must therefore
not half-close its write side after sending (the Python one keeps the socket open), and a test sends the request,
half-closes, and expects the Python outcome (request withdrawn). The watchers socket needs no mode: it
answers one line and closes. Sequencing is settled with the Vigla session: Option A (build the module in Ampi
first, upstream after graph-doc merges). Q5 is closed.

S5. **Regex, Unicode and the generated data (overrides 10 and 7.3 item 4; removes the contradiction between 4 and
10).** Count (rg, in scope): 83 `re.<fn>(` call sites plus about 45 calls of compiled patterns, about 130 uses. Decision: one
Rust table of the patterns as Python source text, each with flags and the use kind (match, search, fullmatch,
sub, finditer), built through one function that expands the Python classes `\w`, `\s`, `\d` (and `\b`) into classes
generated from Python 3.12.3's `unicodedata`, then compiles with `regex` when the pattern has no lookaround,
backreference or `\b`, and with `fancy-regex` otherwise. Hand-written scanners only where a pattern is trivial
(a prefix test, a split). `fancy-regex` is therefore used for the fixed `text.py` patterns too (the lazy lookbehind patterns at
`text.py:127-131` and `pipeline.py:416, 423-428`), not only for user `ignore`; a step limit is set. Python specifics to reproduce, each with
vectors: `\w` is `str.isalnum` plus `_` (includes No and Nl, excludes combining marks; the regex crate's differs both ways);
`\s` includes U+001C..U+001F (the std `char::is_whitespace` already has U+0085, so only those four differ);
`\b` follows Python's `\w`; `\d` is Unicode Nd (so `TIME_RE`, `FIELD_RE`, `LIST_RE` accept non-ASCII digits and
`int()` must accept them too); `re.I` uses simple case folding; `.lower()` is the full mapping.
Unicode versions: Python 3.12 has Unicode 15.0, Rust 1.88's std has 16.0. `visible()` treats category Cn as hidden
(`permissions.py:54`, a display-safety rule), and a codepoint assigned in 16.0 would show in Rust and hide in
Python. Decision: the class tables (`\w`, `\s`, `\d`, `Cc/Cf/Co/Cn/Zl/Zp`, `isspace`, `isalnum`) are generated by a
script from Python 3.12.3's `unicodedata`, committed as data, embedded with `include_str!` or a build script, and
used instead of the std and regex-crate tables; a test regenerates them under the pinned Python and diffs.
Location of the generator and data is for the vectors worker (proposal: next to the vectors); Rust never calls
`char::is_alphanumeric` or `is_whitespace` for Python semantics.

`$` and the trailing newline. Verified: `re.match` with `^...$` accepts a trailing `\n`: `_NAME_RE.match` at
`config.py:171`, `:196`, `:292` and `PACKAGE_RE.match` at `permissions.py:210` (a package "vim\n" passes in
Python, and then goes into the apt plan request). All the `watch_spec` patterns use `fullmatch` and are not
affected. Decision: treat it as a Python bug and fix it in Python first (`fullmatch`, with a test), as a small
separate change before 2c (port rule: behaviour changes land in both languages, Python first). Rust uses
`fullmatch` semantics. Until the Python fix merges, the vector "vim\n" is marked `python_bug` and is expected
accepted by Python only. If the owner declines the Python fix, Rust must reproduce the acceptance. Owner question
Q11.

Inventory. `watch_spec.py`, all patterns (engine column: R = `regex` crate on expanded classes, F = `fancy-regex`):

| file:line | pattern (shortened) | flags | use | engine |
|---|---|---|---|---|
| watch_spec.py:22 | `NAME_RE` `^[a-z0-9][a-z0-9_-]{0,39}$` | none | fullmatch (:786 and engine, control) | R |
| :23 | `STEP_ID_RE` | none | fullmatch (:328, :617) | R |
| :24 | `PATH_RE` | none | fullmatch (:275) | R |
| :25 | `TIME_RE` `([01]\d\|2[0-3]):[0-5]\d` | none | fullmatch (:531) | R, Nd table |
| :33 | `MODEL_ID_RE` | none | fullmatch (:658) | R |
| :232 | `HIDDEN_RE` explicit code points | none | search (:240, :262), sub (:943) | R |
| :318 | `FIELD_RE` with `\d` | none | fullmatch (:338) | R, Nd table |
| :319 | `LIST_RE` with `\d` | none | fullmatch (:343) | R, Nd table |
| :320 | `ENUM_RE` | none | fullmatch (:346) | R |
| :417 | `REF_RE` with `\s` | none | sub (:456), finditer (:466) | R, `\s` table |
| :418 | `WHOLE_REF_RE` with `\s` | none | fullmatch (:453) | R, `\s` table |
| :486 | `(item\|steps\|run)(\.[A-Za-z0-9_-]{1,40}){1,6}` | none | fullmatch | R |
| :546 | app id | none | fullmatch | R |
| :547 | denylist of Telegram client names, on `.lower()` | none | search | R (+ `.lower()` vector) |
| :550 | `https://[^\s{}]{4,490}` | none | fullmatch | R, `\s` table |
| :555 | user `ignore` pattern, compile check only | none | compile | F (acceptance must match Python) |
| :589 | `https://[a-z0-9.-]{3,253}(:\d{1,5})?` | none | fullmatch | R, Nd table |
| :596 | card name | none | fullmatch | R |
| :604 | `AGENT_TOOL_RE` | none | fullmatch (:674; migrate.py:43) | R |
| :636, :638 | `lib/...`, `scripts/...` run paths | none | fullmatch | R |
| :677 | `Bash\(([a-z0-9-]+):\*\)` | none | fullmatch | R |
| :691 | op `[a-z]+\.[a-z_]+` | none | fullmatch | R |
| :718 | `https://[^\s{}]{4,490}` | none | fullmatch | R, `\s` table |
| :793 | `[a-z][a-z0-9-]{0,30}(\.[a-z0-9_]{1,20}){0,2}` | none | fullmatch | R |
| :879 | `AGENT_CHANGING_TOOLS` `^(Edit\|Write\|Bash\(.*\))$` | none | fullmatch (:902, :1012; pipeline.py:325) | R |
| triggers.py:179 | user `ignore` patterns | `re.I` | search, per line | F, case folding vectors |

The rest, grouped:

| group | sites | engine and note |
|---|---|---|
| ASCII name-like checks | abilities.py:11; approvals.py:46; bot.py:254, 271, 273, 1077; config.py:16 (`.match`, see `$` above), :219; permissions.py:43 (`.match`), :67, :68, :94; engine.py:129, 134, 556; chatlog.py:26; claude_runner.py:21, 22 (`re.I`) | R; `\w` in `bot.py:254, 271, 273` uses the `\w` table |
| `\s`, `\w`, lookaround or `\b` in fixed text rules | text.py:11, 12, 83, 87, 90, 94, 109, 111, 119, 122, 127-131; pipeline.py:109, 416, 423-428 (`re.I`); bot.py:36 (`re.M`), 1249-1254; persona.py:40 (lookahead, `re.I`); reactions.py:15, 16, 32; approvals.py:106 | F where lookaround or `\b` (text.py:127-131, pipeline.py:416, 423-428, persona.py:40, bot.py:1254), else R with tables |
| big alternations, `re.I`, non-Latin | permissions.py:71 `SECURITY_RE` (`\b`, Cyrillic and Greek case folding); engine.py:35 `TRANSIENT`, :39 `REFUSED` (`\w`) | F; vectors for the Cyrillic and Greek words under `re.I` |
| scan loops | engine.py:692 (`finditer` over `watcher.toml`); watch_spec.py:456 | R |

`bot.py:1254` regex and `.strip`/`.split` uses elsewhere (for example `store.py:76`, `text.py`) use the Python
`strip`/`split` helpers of section 10.

S6. **DST: civil arithmetic only (overrides 7.3 item 5).** Verified `triggers.py:195-216`: `_at` builds
`datetime(y, m, d, hh, mm, tzinfo=tz)` (naive wall clock with a tzinfo attached), compares `slot <= now` and
`now - due` on wall clock (same tzinfo object), and formats key and slot with `strftime`. A slot inside a DST gap is not normalised: it stays "02:30" in the
key and the slot text. jiff's `compatible` disambiguation would move it to 03:30 and produce a different key and slot string.
Decision: use `jiff::civil::DateTime` and `civil::Date` only; never `Zoned` arithmetic or comparison. A `Zoned` is used
once, to turn `now_utc` into the civil time and offset of `now` (`isoformat(timespec="seconds")` at `:216`). Weekday and
`(now - timedelta(days=n)).date()` are civil. Additional vectors: `%A` (`triggers.py:215`, English, C locale);
the `/new` default title from `datetime.now()` with `%b` (`bot.py:1018`, `Chat %d %b %H:%M`, process-local time, not the
config zone); the attachment path stamp `%Y-%m-%d/%H%M%S` (`bot.py:890`, also process-local). For the process-local ones the Rust
side must resolve the same local zone as Python (`TZ`, then `/etc/localtime`); vectors set `TZ` explicitly. `_every`
and the rest of 7.3 item 5 stand.

S7. **social-mcp: two options, recommendation, owner question (overrides 11.2 and 11.3 for social).** Two problems
with the Rust server of 11.2. (1) Python's server returns only `"{name} failed (ExcName)"` for an exception
(`social_mcp.py:58-59`); a Rust server that spawns the commands and returns their output would return traceback
text, which the exception rule exists to prevent. (2) It would resolve `instagram` through `PATH`, which starts with
`/home/assistant/.local/bin` (`claude-assistant.service:13`), where runs can write (the unit's `ReadWritePaths` is
`/home/assistant`); today the commands run in-process from the root-owned venv. Option A: a `python -I` shim, called by
a Rust server, that calls `instagram_main` and `threads_main` in process and prints exactly the Python result
(same stdout/stderr capture and exception text); a Rust layer on top of a Python process, so no gain. Option B: keep
`social_mcp.py` as it is until the `ampi_tools` client is ported (stage 6, as the review proposes; not re-checked
against the plan's table here): the Rust bridge writes the same `--mcp-config` for social (`bot.py:1236`:
command `sys.executable`, args `-I -m assistant_bridge.social_mcp`), with the interpreter path taken from an
`AMPI_PYTHON` variable set in the `rust.conf` drop-in (a deployment input, not a config key). Recommendation: B.
It changes D-RW-8, so it is an owner question (Q8). With B the `social-mcp` crate and binary leave sections 4, 11
and 13.2; the manifest lists two binaries; the `[tools] bin_dir` key of 11.2 is dropped either way (Q6 answered: no new
config key, plan rule 1). `permission-mcp` stays Rust; its `command` is the absolute path of the installed binary.

S8. **Binary location (overrides 13.1 and 13.2 where they say `/home/assistant/app/bin`).** Verified `install.sh:52-53`:
`/home/assistant/app` is `root:assistant` with `g-w`; its EXIT trap re-owns it on every install. Decision: root-owned
0755 binaries (and directory) in `/usr/local/lib/ampi-bridge/` (`ampi-bridge`, `permission-mcp`), the same pattern as
`/usr/local/lib/ampi-dash` (`install-dash.sh:16`). The drop-in's `ExecStart` and the MCP `command` point there. Owner
confirmation: Q9.

S9. **Cuts and scope (overrides the in-scope table in 1).** (a) `bot.run_watcher` and `_watcher_prompt`
(`bot.py:704-793`) are not ported: the only caller is `watchers.py:103`, and nothing in `src/` imports `watchers.py`.
(b) `watch_state` writes (`set_watch_state`, `store.py:280`, called only from `watchers.py`) are not ported;
the table stays in the DDL verbatim, and the two reads stay (`get_watch_state`: `main.py:114` in `protected_chats`,
`migrate.py:96`). (c) `migrate.py` (and the 20 s `migrate_later` task, `main.py:243-254`) is probably cut: it returns at
once when the marker `_migrated_v2` is set for the profile (`migrate.py:77`, set at `:117-118`). Whether the live
database carries the marker is unknown to the design and is an owner question (Q3'); until answered, the plan
keeps it as a late item of 2e. If it has not run, cutting it leaves old v1 watchers unconverted and not running. (d)
`watchers.py` stays (Q8 of the old list, answered: `tests/test_watchers.py:12, 211` imports it).

S10. **More observable behaviour, each with a test first (adds to section 9).** Group A and B vectors, group C
contract tests, all run against Python first:
- restart message for pending batches on shutdown (`bot.py:324-332`: the text, 5 s per message, sent after the
  pollers are cancelled, `main.py:261-265`);
- any poller ending stops the bridge (`main.py:253-257`; with Q3 kept at exit 0): crash a poller, expect the exit;
- the `set_my_commands` payload (`COMMANDS`, `bot.py:60`, call at `:228`), and the `/start`, `/help` and `/cancel`
  reply texts (`_cmd_start` `bot.py:1009`, `_cmd_cancel` `:1050`; `/help` located when the test is written);
- device-quiet notes (`DEVICE_QUIET = 20`, `bot.py:58`; the hold logic `:265-292`; `device_quiet.py`);
- error text built from Python exception class names that reaches claude: `services.py:22` and `:28`
  (`ServiceUnavailable`/`ServiceError`, `type(e).__name__`) into `permissions.py:217`. The Rust client maps
  `io::ErrorKind` to the Python names (`FileNotFoundError`, `ConnectionRefusedError`, `PermissionError`,
  `TimeoutError`, `OSError`); tested with a missing, a refusing and a stalled fake package socket;
- `network error: {e!r}` on `--check` stdout (`telegram.py:59`): the tail is httpx's `repr` and cannot be
  reproduced. Decision: pin the prefix `network error: ` and the absence of the token; the test normalises the tail;
- timers, each through the injected `Clock` in virtual time: approvals relay 3 s (`approvals.py:132`) and
  protect poll 300 s (`:128`); engine `SYNC_EVERY` 60, `PARKED_EVERY` 20 (`engine.py:30-31`), start delay 3 s (`:183`),
  worker sleep 60 s (`:361`); typing refresh 4.5 s (`bot.py:830`); transcript wait 60 s and poll 3 s (`bot.py:30-31`);
  migrate delay 20 s (`main.py:244`, only if migrate is kept);
- the social `--mcp-config` (`bot.py:1236`) in the argv vector normalisation (command and `-I -m` args normalise to
  `<python>` and the module, as the permission one does).
Also group E (section 9) is extended to read `test_watch_spec.py`, `test_relay.py`, `test_origin.py` and
`test_watchers.py` as case sources.

S11. **Size (overrides 14).** The tests-first estimate (groups A to E, vectors, generators, the Unicode data and
its generator, the S2 signal test) is raised from about 2,000 to about 4,000-5,000 lines; total test and vector lines
from about 14,000 to about 16,500; elapsed time about one week more for one person (11-14 weeks single, 6-8 with two
workers). The cuts of S9 remove under 150 Python lines of work. The new `pyjson` parser (S13) adds about 300 Rust
lines to 2a.

S12. **SQLite (overrides the pragma reasoning in 8.2; fixed in place there).** Two connections (`store.py:106`,
`watch/db.py:59`) are kept as two `Mutex<Connection>`. `runs` is AUTOINCREMENT too (`store.py:27`), so the
cross-language id test covers both tables. Nothing else reads `bridge.sqlite3` (the dashboard does not). Decision
stands: no WAL, `busy_timeout` 5000 ms, with the corrected reason: switch-back to Python, and the bridge's own two
connections.

S13. **Dependencies and JSON numbers.**
(a) `toml/preserve_order` (and `serde_json/preserve_order`) in Ampi's workspace: needed, because `outputs` key order
feeds `--json-schema` argv (`pipeline.py:118-121` iterates `schema.items()` in file order). D-RW-5's ban on `toml`
`preserve_order` and `fast_hash` is stated for Vigla's `check.sh` (plan D-RW-5; the hash trap is Vigla's config hash,
plan section on Shared-crates), not for Ampi's script, which gets an allowlist `deny.toml` that lists the
features. Feature unification would also switch it on for graph-doc whenever Ampi's workspace builds both. Per the Vigla
session: graph-doc is being changed to sort keys itself and will no longer depend on the feature, so enabling it in
Ampi's workspace is acceptable. A later stage 4 build that compiles graph-doc in Ampi's workspace relies on that
graph-doc fix; until it merges, Ampi's workspace does not build graph-doc.
(b) `_as_text` on ints (`watch_spec.py:443`, `str(v)`): Python ints are unbounded, and serde_json's default turns an
integer beyond u64 into a lossy f64. `arbitrary_precision` is rejected: it is a workspace-wide switch that changes `Value` behaviour
for the dashboard too. Decision: `pyjson` gains a small parser and value type for the values that reach
`_as_text`, `render` and the DB columns (exact big ints as digit strings, Python float repr, key order, last duplicate wins,
`NaN` and `Infinity` accepted as `json.loads` does); serde_json stays for Telegram and tools-socket envelopes.
Vectors: ints beyond i64 and u64, `-0`, `1e400`, `NaN`.

S14. **Owner questions: one list (replaces section 15's list), most blocking first.**
1. **Q2 (answer before any Rust code of 2a starts).** Approve `rusqlite` (bundled), `fancy-regex`, `jiff`, and `toml` with
   `preserve_order` under D-RW-5. 2a needs three of them at once (`toml`, `jiff`, `fancy-regex`). Recommendation: yes to all four.
2. **Q1.** Install `musl-tools` on the build host, or accept a glibc build (amends D-RW-6)? Blocks the build spike
   that opens 2c. Recommendation: install.
3. **Q3'.** Has `migrate.py`'s migration run on the live database (the `_migrated_v2` marker rows in `wt_triggers`
   state)? If yes, `migrate.py` is cut (S9). Blocks the scope of 2e only.
   **Answered 8 Dec 2026: yes.** `migrate.py` is cut from 2e. Old `[[profiles.watchers]]` blocks in a config must
   keep parsing and be ignored, as Python does once the marker is set.
4. **Q8.** `social_mcp`: Option A (python shim) or B (keep in Python until stage 6; amends D-RW-8)? Recommendation: B (S7).
5. **Q9.** Confirm the binaries install to root-owned `/usr/local/lib/ampi-bridge/` (S8).
6. **Q4.** Run the regex pre-flight over the deployed watchers and tell which time zones they use, before 2e (read access to live specs, which a worker does not have).
   **Answered 8 Dec 2026:** `scripts/regex-preflight.py` (with the `preflight` example of crates/pytext) ran on the
   server: there are no user patterns to compare. Rerun it before 2f. The zones in use follow EU daylight-saving rules.
   2e adds DST vectors for more zones.
7. **Q11.** Fix the `$`-matches-trailing-newline bug in Python first (config names, package names; S5)? Tightening only.
8. **Q7.** Is a 7-day soak right, and who does the switch-back drill?

Settled by this review, not asked again: Q3 (exit code): keep exit 0 for the switch (plan rule 5), fix in both
languages afterwards (section 16); Rust returns 0 too. Q5: Option A for the Server, agreed with the Vigla session. Q6: the
binary path travels through the `rust.conf` drop-in (`AMPI_PYTHON`) or the MCP config env; no new config key (rule 1).
Old Q8 (`watchers.py`): kept, `tests/test_watchers.py` uses it (S9).

S15. **Owner answers, 7 December 2026 (override earlier sections).**
- Q2: approved. `rusqlite` (bundled), `fancy-regex`, `jiff`, and `toml` with `preserve_order` are allowed in Ampi's workspace.
- Q1: a glibc build is accepted; this amends D-RW-6 for the bridge. Target `x86_64-unknown-linux-gnu`, built in WSL
  (Ubuntu 20.04, glibc 2.31), so the binary needs only glibc 2.31 or newer; the server has 24.04. Dynamically linked
  against the C library only; `rusqlite` stays `bundled`, so no system SQLite. The release script checks with `ldd`
  (or `readelf -d`) that the only `NEEDED` entries are glibc's, and records the highest `GLIBC_` symbol version in the
  manifest. `musl-tools` is not needed, and the musl build spike of 13.2 is dropped; a glibc build spike (rusqlite,
  ring, run on the server) still opens 2c. `mimalloc` is no longer needed for the musl reason (12) and is left out
  unless the memory check asks for it.
- 2a starts now. The other questions of S14 stay open.

## 19. S16: Telegram is one channel (overrides sections 3, 4, 6.1-6.5 and 14 where it says so)

Owner direction: Telegram became essential by accident; it is one way to talk to Ampi, and Discord, WhatsApp and
others may follow. The Rust bridge therefore gets a channel seam: neutral types and a trait that the bot logic
uses, with Telegram as the only implementation. No second channel is built, and nothing is built only for one
(no capability matrix, no degraded-mode test runs). The port rules stand: on Telegram the outside behaviour is
byte-identical to Python (messages, HTML, splitting, buttons, `pm:`/`ap:`/`pi:`/`wt:` data, retry and back-off,
offsets, DB contents), no new config key (plan rule 1), switch-back to Python works.
Python line numbers are `src/assistant_bridge/` at bc764a7. This is S16, the next S-item after section 18's
S1-S15; it is section 19 because sections 16 and 17 exist. Revised after skeptic review 2 (A1-A4, B1-B11, C-E).

**Shape (Q-C0, decided by the orchestrator, open for the owner to overturn).** A real seam, not a full
abstraction: the neutral `Inbound` boundary (bot logic never reads raw JSON), `kind` instead of the sign test, a
`Channel` trait that carries everything Telegram needs, a `FakeChannel` with a conformance suite, choice ids owned
by bot logic, and `OwnerPort`. What a second channel would need beyond that is a short list of known gaps (19.9),
not a design.

### 19.1 The line: channel versus tool

Telegram appears in two roles; they stay apart.

- **Channel**: the bot the owner talks to. Everything that goes through the bot token (`TelegramAPI`,
  `telegram.py`). In scope.
- **Tool**: Telegram used with the owner's own account (MTProto, tg-reader) or through the tools daemon. Out of
  scope; stays Telegram-named, untouched.

| Case | Side | Why |
|---|---|---|
| `tg_reader` (voice transcript, `bot.py:928-944`, `tg_request`) | tool | the owner's own Telegram account, so tool territory. **Transcription belongs to bot logic** (2d), which calls the tg-reader client and builds the prompt lines; the channel is not given the client and has no `transcript` method. The channel supplies only a `TranscriptCtx` on each voice or video message's `Attachment` (peer, date, duration, kind; peer is the bot's own id in a private chat, else the chat id, `bot.py:932`) |
| `ops_telegram`, the daemon's telegram store, `telegram.read/send/edit/delete/mark_read` (`watch_spec.py:105-108`) | tool | run in the daemon as the owner's account; the bridge never executes them. They stay in `watch-spec` as vocabulary |
| `telegram.new` trigger, `kind = "telegram"` v1 watchers, `peer_id` | tool | read through tg-reader |
| watcher `notify` step (`watch_spec.py:700-714`: keys `template`/`text`/`format`, **no target**) | channel | the engine sends it with `_send_text(owner_chat_id, thread, ...)` (`engine.py:145-175`): "message the owner" via the bot, not "write to a Telegram chat" |
| `telegram.send {chat, text}` as a watcher `adapter` step (`BUILDER.md:129`, `SENDS_OUT`, `watch_spec.py:201`) | tool | the daemon sends as the owner to a fixed chat; risk class `route=("chat",)` |
| `bot.notify` (`bot.py:697-702`), approval requests and notices, permission requests, `/watchers` UI | channel | all through `bot.api` |
| `watch.settings` `thread` (`engine.py:152-157`), `topic.deliver` (`topics.py:103-108`) | channel data held by the daemon | a topic number of the owner's bot chat; daemon protocol unchanged (stage 3) |
| `telegram.protect {ids, bots}` (`approvals.py:163-175`, `main.py:100-131`) | **the one seam** | says to the tool "these chats are Ampi's own". Built from channel facts (bot id, group ids) and tool facts (watcher peers). A method of the concrete `TelegramChannel` (`tool_exposure()`), called by the wiring in `main`, never by bot logic |

Rule: if the bot token carries it, it is channel; if the owner's account or the daemon carries it, it is tool.

### 19.2 Inventory

"Neutral" means the concept exists on any chat platform and only the encoding is Telegram's; "TG" means the
concept is Telegram's.

Transport (`telegram.py`, `bot.py:223-247`):

| Item | Cite | Concept | Goes to |
|---|---|---|---|
| `call`: 5 attempts, 30 s, back-off `min(2**n,30)`, 429 `retry_after`, 5xx, non-JSON | `telegram.py:36-74` | neutral in TG encoding | `channel-telegram::api` (old `tg-api`) |
| long poll `getUpdates`, `allowed_updates = [message, callback_query]`, 50+15 s, 1 attempt; error then 5 s | `:81-87`, `bot.py:233-235` | neutral (receive loop) | `Channel::run` |
| `getMe`, `setMyCommands` (errors swallowed) before polling | `bot.py:224-228` | neutral | `Channel::run` start-up; command list from bot logic |
| `sendMessage` (thread, `parse_mode`, preview off) | `:92-104` | neutral | `send_chunked`, `send_exact` |
| `sendMessage` with `inline_keyboard`, one message, never split | `:106-119` | neutral | `send_choices` |
| `editMessageText`, drops buttons, optional entities | `:121-129` | neutral | `edit` |
| `deleteMessage`, 2 attempts | `:146-147` | neutral | `delete` |
| `answerCallbackQuery` (text up to 190) | `:131-132` | neutral | `answer_press` |
| `sendChatAction typing` every 4.5 s | `:134-139`, `bot.py:826-830` | neutral | `typing` |
| `setMessageReaction`; `hasattr` test is today's capability check | `:141-144`, `bot.py:644` | neutral, optional | `react`, `reaction_set()` |
| `createForumTopic` | `:149-150`, `bot.py:1024` | TG encoding of a new sub-conversation | `new_thread` |
| `getFile` + download to `.part`, 120 s | `:152-170` | neutral | `fetch` |
| `sendDocument` / `sendPhoto` multipart, 300 s | `:172-183` | neutral | `send_file(.., as_photo)` |
| send limits: 50 MB, photos up to 10 MB with suffixes jpg/jpeg/png/webp; "too large for Telegram (max 50 MB)" | `bot.py:32-34, 994-1005` | TG numbers and wording | bot logic constants and literal text in `prompts`; **bot logic chooses `as_photo`** |
| download limit 20 MB and the sentence "too large to download through the Bot API" | `bot.py:29, 911-914` | TG number and wording | bot logic constant and literal text; no channel hook |

Identity:

| Item | Cite | Concept | Goes to |
|---|---|---|---|
| owner check `user.id in owner_ids`; strangers logged and dropped | `bot.py:342, 367-374` | neutral; list is channel config | channel sets `from_owner`; bot logic drops the rest |
| private versus group versus other | `bot.py:345-365` | neutral | `Conversation.kind`; other chat types dropped by the channel |
| group lookup by negative `chat_id` from config | `config.py:97-98, 167-169` | neutral | bot logic through the conversation key |
| `message_thread_id` only when `is_topic_message` for the key, but the raw value for notes | `bot.py:377, 302` | neutral | decode sets `key` and `note_to` separately (19.3) |
| `chat_id < 0` is group, `> 0` private | `bot.py:1015, 1019, 1044` | **TG sign convention leaking** | `kind` |
| watcher pseudo-topics, negative thread ids | `bot.py:704-715, 1056, 1272` | dead after S9a (`run_watcher` is cut) | not ported; old DB rows stay readable; the branch at `bot.py:1056` is not ported |
| bot id from the token prefix; `own_bot_ids` (all profiles) | `bot.py:201-203`, `main.py:183-186` | TG token format | `TelegramChannel`; two predicates on `Quote` (19.3) |
| `owner_chat_id = min(owner_ids)` | `config.py:93-95` | TG | `owner_conversation()` |
| group upgrade `migrate_to_chat_id` | `bot.py:346-354` | TG event, neutral effect | `Inbound::Moved` |
| forum topic created/edited gives a title | `bot.py:379-381` | TG | `Message.thread_title` |

Text:

| Item | Cite | Concept | Goes to |
|---|---|---|---|
| Markdown to Telegram HTML, `links` flag | `text.py:64-132` | TG | `channel-telegram::text` (old `tg-text`) |
| `split_markdown`, 3800 code points; also for plain text; strips and drops empty | `text.py:15-61`, `bot.py:971` | neutral with a TG constant | inside `send_chunked` only |
| limits in bot logic: `MAX_MESSAGE` 4000 UTF-16 + `fit`; `[:3900]`; `[:4000]` code-point slices; 1500; 4000 | `approvals.py:29-43, 355`, `info_ui.py:47`, `tgui.py:51, 97` | TG numbers | **named constants with their Python units** in bot logic; no margin arithmetic |
| unsplit raw sends: notices cut by `fit(.., 4000)`; `/dashboard` text | `approvals.py:181-187`, `info_ui.py:71` | neutral | `send_exact` |
| UTF-16 offsets of mentions | `bot.py:421-429` | TG | inside decode (`mentions_me`) |
| HTML-400 fallback to the plain chunk | `bot.py:975-981` | TG | `send_chunked` |
| `card_text` HTML (`<b>`, `<blockquote>`), `shown_len` | `approvals.py:86-110, 251-261` | styled text neutral, HTML TG | `Content::Card`, rendered in the channel |
| texts that name Telegram: system prompt, permissions prompt, "Telegram doesn't let you fetch older messages", "Telegram allows only:" (reactions) | `bot.py:103, 118-119, 148, 165, 807`, `reactions.py:24` | TG wording in argv | literal strings in a `prompts` module, byte-identical (A4 goldens); per-channel wording is the follow-up of Q-C6 |

Interaction:

| Item | Cite | Concept | Goes to |
|---|---|---|---|
| inline keyboards; data `ap:`, `pm:`, `pi:`, `wt:` | `approvals.py:113-124`, `permissions.py:260-263`, `info_ui.py:45`, `tgui.py:50, 85` | neutral (a choice with an opaque id) | bot logic owns the strings (19.5) |
| dispatch by prefix; regexes on `ap:` data in the poll loop | `bot.py:679-693, 254, 273` | neutral | bot logic, on `Press.choice` |
| `cq.message` may be absent: "Not an approval message." | `approvals.py:271-279` | neutral | `ButtonPress.on: Option` |
| commands `/cmd@bot args`, not for forwards; unknown `/x` is a message; `/cancel` exemption checks text only, not the caption | `bot.py:384-395, 270` | neutral convention, TG `@bot` | pure functions in bot logic; `target` compared with `self_name()` |
| `set_my_commands` payload | `bot.py:60-76, 228` | neutral | bot logic list, channel announces |
| reactions: allowed list, aliases, `REACT \d{1,12}` | `reactions.py:8-16`, `bot.py:641-669` | neutral, optional, list TG's | `reaction_set()` returns it; `parse` takes it |
| replies: quote text, topic root (two different tests), files of a replied-to message in protected chats | `bot.py:416-418, 857-864, 879-882` | neutral | `Message.reply` (19.3) |
| forwards, kinds, someone else's text | `bot.py:834-846, 1277-1315` | neutral, TG encoding | `Message.forward` with the prompt line prebuilt |
| albums `media_group_id` | `bot.py:438-440` | neutral | `Message.batch_key` |
| edits of the owner's messages | not subscribed | unused | no `Edited` event |
| edit of Ampi's message keeping entities; `edit_date` tamper check | `approvals.py:280, 371-374`, `permissions.py:310`, `tgui.py:96`, `info_ui.py:100` | neutral edit, TG entities | `edit` + `FormatToken`; `ButtonPress.edited` |
| attachments: photo (largest, `photo[-1]`), document, voice, audio, video, video note, animation | `bot.py:889-926` | neutral | decode (19.3) |
| location and contact lines (Python `str()` of float, int or `None`) | `bot.py:871-877` | TG fields | decode builds the lines; needs `pyjson` repr |
| voice transcript | `bot.py:928-944` | TG feature, tool | bot logic asks tg-reader (2d); decode supplies `Attachment::transcript: Option<TranscriptCtx>` |
| dashboard link deleted after 300 s | `info_ui.py:58-78` | neutral | `delete` |
| `is_from_offline`, `date` for device-quiet | `bot.py:262-303` | TG fields | `Message.deferred`, `sent_at` |
| dashboard-key scrub of message updates | `bot.py:337-338` | neutral security rule | decode (19.3) |

Storage (`store.py:13-69`, `watch/db.py:37`): `conversations`, `runs`, `owner_messages`, `social_messages`,
`wt_builders` hold Telegram `chat_id`, `thread_id`, `message_id`; `offsets(profile, next_update_id)` is the poll
cursor; `settings` keys `protected:{chat}:{thread|*}`, `topic-title:..`, `react:..` embed ids; `runs.register` and
`topic.get scope` and `approvals.notified/decide {message_id}` carry them to the daemon (which compares equality).
All neutral concepts in TG encoding; handled in 19.7.

Watchers: `bot.notify` and `_notify_text` are the channel; `tgui` (`WatchUI`) is bot logic that builds `wt:` buttons
with `send_choices`, `edit` and `answer_press` and needs nothing else.

### 19.3 Crates and neutral types

| Crate | Holds |
|---|---|
| `channel` | neutral types, `Channel` and `Inbox` traits, `ChannelError`, helpers (`fit`, `utf16_len`, `fallback_main`), the `ColumnCodec` trait, and `channel::testing`: `FakeChannel` and the conformance suite (behind the `testing` cargo feature, enabled by dev-dependencies, so it is not compiled into the bridge). No network, no Telegram. Depends on `tokio` (sync, time) and `log` |
| `channel-telegram` | `api` (old `tg-api`), `text` (old `tg-text`), `decode` (update JSON to `Inbound`, scrub, entities, forward and attachment notes), `encode` (`Content` to API calls, HTML-400 fallback, cards), `ids` (`TelegramColumns: ColumnCodec`, 19.7), `TelegramChannel: Channel`, `tool_exposure()`; `api::testing` (`ScriptedHttp`) behind the `testing` feature. Depends on `channel`, hyper stack (6.1, 6.2 unchanged), `pyjson` (the `getUpdates` reply read as `json.loads` reads it, and float and int `str()` for the location and contact lines) and `pytext` |
| `ampi-bridge` | bot logic against `dyn Channel`; names `channel_telegram` only in `main.rs` wiring |

Both new crates are Ampi-only. Types (in `channel`), only what Python reads:

```text
ConvKey, MessageId                  OPAQUE: constructed and read only by their channel and by that channel's
                                    ids conversion. Bot logic compares, hashes, stores and prints them; no
                                    arithmetic, no sign test. Two accessors: ConvKey::is_main(), thread_label()
                                    (the "topic-N" suffix of chat-log directories, the daemon's topic scope)
Conversation { key: ConvKey, kind: Direct | Group, title: Option<String> }
MessageRef { conv: ConvKey, id: MessageId }
UserRef { label: String }           for logs only; never a decision input
Inbound (enum): Message(Message) | Press(ButtonPress) | Moved(Moved)
  accessors used by the pre-filters, which run on every variant (bot.py:240-247):
  from_owner(), sent_at(), deferred(), note_to(), cancel_text()
Message {
  at: MessageRef, conv: Conversation, from_owner: bool, sender: UserRef,
  note_to: ConvKey,                 chat + the RAW message_thread_id or 0, regardless of is_topic_message (bot.py:302)
  text: String,                     text-or-caption, UNstripped; text_is_caption: bool (bot.py:270 reads text only)
  sent_at: Option<i64>, deferred: bool, batch_key: Option<String>,
  mentions_me: bool, replies_to_me: bool,
  reply: Option<Quote>, forward: Option<Forward>,
  links: Vec<String>, notes: Vec<String>, attachments: Vec<Attachment>, thread_title: Option<String>,
}
Quote {                             one reply_to_message
  id: MessageId, text: String,      unstripped text-or-caption (the withheld test hashes it)
  forward: Option<Forward>, attachments: Vec<Attachment>,   (bot.py:879-882 downloads these in protected chats)
  sent_at: Option<i64>, conv_kind,                           (transcripts of replied-to voice messages, bot.py:931-933)
  from_bot: bool,                   sender id == THIS bot (bot.py:418)
  from_own_bot: bool,               sender id in own_bot_ids of ALL profiles (bot.py:881)
  starts_topic: bool,               forum_topic_created (bot.py:863)
  is_thread_root: bool,             forum_topic_created OR (is_topic_message AND id == thread) (bot.py:416-417)
}
Forward { note: String, origin: User{own_bot: bool} | Anonymous | Unknown }
Attachment { kind, name, size: Option<u64>, duration: Option<u32>, handle: opaque,
             transcript: Option<TranscriptCtx> }                  in Python's field order; Some only for voice and video notes
TranscriptCtx { peer: Option<i64>, date: Option<i64>, duration: u32, kind }   what `_transcript` asks (bot.py:928-933); asking is bot logic's
Moved { from: ConvKey, to: ConvKey, from_owner: bool, sent_at: Option<i64>,
        deferred: bool, note_to: ConvKey }                                    the filters see it too (a held note goes to note_to)
ButtonPress { id: PressId, from_owner: bool, conv_kind, choice: ChoiceId,
              on: Option<MessageRef>, shown: Option<Shown>, edited: bool }              (cq.message may be absent)
Shown { text: String, token: FormatToken }       FormatToken is opaque (TG: bold and blockquote entities)
ChoiceId(String), Choice { id, label }           rows: Vec<Vec<Choice>>
Content: Markdown { text, links } | Plain(String) | Card { card, fallback }   (fallback = request_text(item))
Sent { at: MessageRef, text: String }            text = the platform's echo, else the chunk (bot.py:983)
```

Decisions inside the types:

- **Content is Markdown or plain.** Claude's replies are Markdown (`bot.py:118-120`); every owner-facing line is
  plain. The approval card is the only structured content and is a fixed struct. No rich-text model.
- **The channel builds prompt-ready lines** where a platform feature only ever becomes text for Claude:
  `Forward.note` (`_forward_note`, including the `https://t.me/..` link), `notes` (location, contact),
  `links`. Byte-identity then lives in one crate with its vectors.
- **Decode traps, each with a vector (19.8):** a GIF carries both `document` and `animation` and Python saves two
  files, in field order (`bot.py:895-906`); `photo` is `photo[-1]`; default names use `file_unique_id` with
  fallback `x` and the default extensions; the sizes check uses `file_size or 0`; location and contact use
  Python `str()` of whatever JSON gave (a float, an int or `None`), so decode reads those through `pyjson`'s
  value type (S13); `_safe_name` stays in bot logic (it builds the `inbox/` path).
- **Scrub.** Python scrubs `json.dumps(msg)` of **message** updates only, inside `handle_message` after the two
  filters (`bot.py:337-338`); callbacks are never scrubbed, and their text is re-sent in edits
  (`approvals.py:356-374`, `tgui.py:97`, `info_ui.py:102`). So: `scrub` (same length, `x` fill) is applied to
  every **decoded string value** of a message update, including the nested reply and forward, and never to a
  callback. It is not applied to wire bytes (they depend on Telegram's escaping). Entity offsets stay valid
  because the length does not change.
- **`Message` has no `protected` field.** Bot logic wraps it as `Queued { msg, protected, tagged }` (Python
  mutates the dict, `bot.py:449`).
- **No `Edited` event**: Python does not subscribe to edits.

### 19.4 The trait

```text
type Fut<'a, T> = Pin<Box<dyn Future<Output = T> + Send + 'a>>;   // every method borrows 'a from &'a self

trait Channel: Send + Sync {
  fn id(&self) -> ChannelId;                          "telegram"
  fn self_name(&self) -> Option<String>;              @username, known after connect
  fn owner_conversation(&self) -> ConvKey;            config.py:93
  fn reaction_set(&self) -> Option<&ReactionSet>;     None = no reactions (today's hasattr test)
  fn run<'a>(&'a self, inbox: Arc<dyn Inbox>, stop: Cancel) -> Fut<'a, Result<(), ChannelError>>;
         // Err when it could not connect, and when the poll cursor cannot be kept (an update with no id, a store that
         // refuses the save): Python's poller dies of those too. A failed poll is waited out (5 s), never returned.
  // sending (no topic-fallback parameter: the fallback to the main conversation is the helper `fallback_main`, below)
  fn send_chunked<'a>(&'a self, to: &'a ConvKey, c: Content) -> Fut<'a, Result<Vec<Sent>, SendFailed>>;
  fn send_exact<'a>(&'a self, to: &'a ConvKey, text: &'a str) -> Fut<'a, Result<Sent, ChannelError>>;
  fn send_choices<'a>(&'a self, to: &'a ConvKey, c: Content, rows: &'a [Vec<Choice>]) -> Fut<'a, Result<Sent, ChannelError>>;
  fn edit<'a>(&'a self, at: &'a MessageRef, text: &'a str, keep: Option<&'a FormatToken>) -> Fut<'a, Result<(), ChannelError>>;
  fn delete / answer_press / typing / react / send_file(.., as_photo: bool) / new_thread(chat, title)
  fn fetch<'a>(&'a self, a: &'a Attachment, dest: &'a Path) -> Fut<'a, Result<(), ChannelError>>;
  // no `transcript`: tg-reader is the owner's own account, tool territory (19.1). Bot logic asks it, from the
  // `TranscriptCtx` that decode puts on a voice or video message's `Attachment`.
}
trait Inbox: Send + Sync {
  fn on_event<'a>(&'a self, ev: Inbound) -> Fut<'a, ()>;
  fn commands(&self) -> Vec<BotCommand>;                      COMMANDS (bot.py:60-76), announced by `run` after getMe
}
struct SendFailed { sent: Vec<Sent>, error: ChannelError }    the chunks that DID go out (A2)
```
(`Inbox::commands` is an addition to what this section first said: the list has to come to the channel from bot logic
somewhere, and the inbox is bot logic's side. `Channel::transcript` was in the first version and is gone, 19.1.)

Boxed futures, not `async fn` in the trait and no `async-trait` (rule 8), so `Arc<dyn Channel>` works. Every
method is required: there are no capability flags and no `Unsupported`. `FakeChannel` implements all of them; a
future channel that lacks one returns an error and the gap is listed in 19.9.

**Three kinds of send, because Python has three** (A1):

1. `send_chunked(Markdown | Plain)`: `_send_text` (`bot.py:969-983`) verbatim. `split_markdown` (also for plain),
   per chunk HTML with `parse_mode HTML`, on 400 that chunk as plain, other errors propagate. It returns the chunks
   sent so far **even on failure** (`SendFailed.sent`), so the social store still records chunk 1 when chunk 2
   fails (`bot.py:982-983`, `engine.py:160-166`; a lost record would let a later forward or quote of it through,
   `bot.py:843, 859-862`). Bot logic records `sent` in both arms.
2. `send_exact(text)`: exactly one `sendMessage`, plain, no split, no strip, no HTML. For approval notices (cut
   by `fit(.., 4000)`, `approvals.py:181-187`) and `/dashboard` (`info_ui.py:71`). A 3,900-code-point notice is one
   message.
3. `send_choices(content, rows)`: exactly one message with the keyboard, never split. `Content::Card` uses the
   card's HTML if `shown_len <= 4000`, else or on 400 the `fallback` plain (`approvals.py:251-261`); `Plain` is
   plain.

**Errors.** `ChannelError { kind, method, description, retry_after }`; `Display` is `"{method}: {description}"`
(`telegram.py:24`), which reaches the DB through `engine.py:175` and `pipeline.py:189` and `--check` stdout
(`main.py:92`); `method` is the Telegram method name. Kinds: `Refused` (400), `Denied` (other 4xx but 429),
`Transient` (429, 5xx, network), `Other`. Python branches on the code at `bot.py:977`, `approvals.py:187, 213,
244, 258`, `permissions.py:295`, `engine.py:163, 171`; one mapping function with a test per branch. **`Refused` means
"the content or the target was not accepted", and that includes a deleted topic** (Telegram says 400 for both); a
channel must map "target gone" to `Refused` so the topic fallbacks work. The token never appears (6.4).

**Fallbacks to the main conversation, three call shapes, one helper.** `channel::fallback_main(key, f)` (an async
function in `channel`; it replaces the `Fallback` argument the first sketch put on `send_chunked`) runs `f(key)` and,
on `Refused` when `key` is not already the main conversation, runs `f(key.main_of())` once. The three uses differ and
stay different: the engine's
`send_chunked` (`engine.py:158-166`, with `links`/`social` kept); notices' `send_exact` with the rule "only if a
thread was given" (`approvals.py:181-187`); approval and permission `send_choices`, where the card's own HTML-400
fallback sits **inside each attempt** (`approvals.py:238-261`, `permissions.py:288-298`). The restart message goes
to each pending conversation, possibly a group, through `send_chunked` directly with 5 s each (`bot.py:325-329`),
not through `OwnerPort`.

**OwnerPort** (built in `main` over the profile's primary channel, today the only one): `notify(text)` is
`bot.notify` (plain, `send_chunked` to `owner_conversation()`, a failure is a warning) and `owner()` returns the
key. Engine, approvals and permissions use `owner()` and the three call shapes above.

### 19.5 Callback data and trust

All four families are a prefix plus fields (`ap:{id}:{nonce}:{y|n|a|x<key>}`, `pm:{pid}:{nonce}:{y|n}`,
`pi:{nonce}`, `wt:{nonce}`), built and parsed by the modules that own the nonces; every platform's button id is an
opaque string handed back. Decision (a deviation from the brief, Q-C4): **`ChoiceId` is an opaque string owned
by bot logic**, in one module `choice_id` (encoders, parsers, vectors). The channel passes it through
untouched, so "identical strings" holds because nothing re-encodes them. The poll-loop regexes
(`bot.py:254, 273`) parse `Press.choice` through it. **There is no runtime length check**: Python has none (the
nonce comes from the daemon, `approvals.py:117`); an over-long id is a 400 that becomes the "couldn't be shown"
notice (`approvals.py:213-217`). A test asserts the 64-byte bound for the ids we build.

Security stays as in Python and is expressed on the neutral types: a press is honoured only if `from_owner`, the
conversation is the owner's `Direct` one, `on` is present and matches the stored message id, and `edited` is
false (`approvals.py:273-283`, `permissions.py:320-335`). A press with `on = None` gets "Not an approval message."
(`approvals.py:277-279`, B3).

**The one rule, not a capability flag:** approvals and permission requests need a channel that can show buttons
and tell which message a press came from. A typed "yes" is never an approval (the nonce and message binding,
`approvals.py:1-8`). Today's only channel qualifies; a channel that cannot do buttons cannot be the approvals
channel, and a profile whose approvals channel is missing behaves as one with no approvals (the
`NO_PERMISSIONS_PROMPT` path, `bot.py:98-101`). Which channel is the trusted one is Q-C7.

### 19.6 Async shape, back-pressure, supervision

- tokio as in 12. Each channel is one task: `Channel::run(inbox, stop)` owns connect (`getMe`, then
  `setMyCommands`, errors ignored) and the poll loop (error then 5 s wait).
- **Events are delivered one at a time by awaiting `inbox.on_event`; no queue.** Python's loop awaits
  `_already_running` and `_typed_on_ampis_phone` (network calls, up to 3 s for `device.quiet`) before it spawns the
  handler (`bot.py:240-247`). Those filters therefore live in the bot's `on_event`, on the poll task, and see
  every `Inbound` variant (a group upgrade is held too, B2; the note goes to `note_to`, the raw thread). The
  channel keeps the offset itself (`update_id + 1`, also for an update that decodes to nothing) and saves it before
  `on_event`; an update without an `update_id` or a store that refuses the save ends `run` with an error, as the same
  failures end Python's poller (6.3). Back-pressure: the next `getUpdates` waits for `on_event`. A bounded
  channel would move the filters to another task and change ordering; not done.
- Per-conversation order is the bot's locks and timers, unchanged.
- Supervision (S10): `run` is one of the supervised tasks `poll-<profile>`; if it ends the bridge stops
  (`main.py:253-257`); shutdown cancels through `stop` and awaits (S2: never abort).
- Several channels at once: not built. One channel per profile, and the profile constructor refuses two (tested).

### 19.7 Ids, storage, config

**Stage 2 keeps the Python schema.** `ConvKey` and `MessageId` are opaque in the neutral layer; Telegram's
channel holds `i64`s. The store reads and writes today's columns and settings keys through an explicit per-channel
conversion, `channel-telegram::ids` (`to_columns(&ConvKey) -> (chat, thread)`, `from_columns`, `thread_label`),
reached through a small `ColumnCodec` trait (in `channel`; `TelegramColumns` implements it) the store is given. The same conversion builds the daemon's `scope`
strings and the chat-log directory names (`chatlog.py:19-27`), which Python derives from the integers. The poll
cursor is `offsets.next_update_id`, saved before the update is handled, through an `OffsetStore` the channel is
given (the channel crate does not depend on rusqlite). Watcher pseudo-topics (negative threads) are not ported
(S9a); old rows stay readable and the branch at `bot.py:1056` is dropped.

**Follow-up after 2f (when switch-back ends), two ways for a second channel, recommended: the second.**
(1) A `channel TEXT NOT NULL DEFAULT 'telegram'` column on `conversations`, `runs`, `owner_messages`,
`social_messages`, `wt_builders`, `offsets`, primary keys rebuilt, `settings` keys split, daemon calls and log
directories given the channel. Clean, but a one-way migration and a daemon protocol change.
(2) A channel-local **id-mapping table** `channel_ids(channel, native TEXT, id INTEGER)` that maps a channel's
native ids (Discord snowflakes, WhatsApp string ids) to synthetic integers in a range that cannot meet Telegram's
(for example from 2^62 up) and stores those in today's columns. Python ignores the extra table, so even then
switch-back works; no key rebuild, no daemon change, string message ids fit. Cost: rows are not self-describing.
Recommend (2) first, (1) only if a third channel or reporting makes the cost bite. This can even precede the
end of switch-back.

**Config.** No key changes. `bot_token_env`, `owner_ids`, `[[profiles.groups]]`, `telegram_api`
(`config.py:78-80, 113-127, 167-183, 299-340`) build `TelegramCfg`; a profile with a token means "the Telegram
channel is enabled". Validation errors keep their Telegram wording and byte-identical texts. Follow-up only: a
`[[profiles.channels]]` list with `type = "telegram"` taking today's keys, flat keys kept as a shorthand;
`owner_ids` per channel (Q-C1).

### 19.8 Revised sub-stages (overrides the 2b row of S1, and adds to 2v, 2d, 2e)

| Sub-stage | Content | Gate | Size |
|---|---|---|---|
| 2b | `channel` (types, trait, helpers, `FakeChannel`, conformance suite) and `channel-telegram` (`api`, `text`, `decode`, `encode`, `ids`, `TelegramChannel`), harness cert fix | unit tests, `text_render`, `text_hashes`, new text vectors, retry and back-off in virtual time against an in-process fake, cert fix on its own; **new: decode vectors (below)**, the error-mapping test, the conformance suite on `FakeChannel` and on `TelegramChannel` over the in-process fake HTTP server | XL (was L) |
| 2c | unchanged | as S1 | XL |
| 2v | adds: `main` builds `TelegramChannel` and `OwnerPort`; bot against `dyn Channel`; **`choice_id` encoders and parsers** (2v has `pm:` and the `ap:` filters, B10) | contract tests as S1 on Telegram | L |
| 2d | rest of the bot against the trait; attachments through `fetch` (naming, `inbox/`, limits stay in bot logic); approvals, `/info`, `tgui` stubs on `send_choices` | contract tests on Telegram, plus the new group C tests | XL |
| 2e | engine uses the three send shapes through `OwnerPort`; `telegram.protect` list from `tool_exposure()` plus the watchers' peers | as S1 | XL |

**Decode vectors have no Python oracle today, so one is made (B9).** A new generator family in `tests/vectors`
(`gen_decode.py`, part of 2b) feeds Telegram update JSON through Python's own helpers and records their outputs:
`bot._forward_note`, `bot._hidden_links`, `ProfileBot._tagged`, `_for_ampi`, `_withheld_forward` and
`_from_others`; `_save_attachments` and `_build_prompt` run against a stub api that records `get_file` and
`download_file` calls (for the attachment spec list, names, sizes, the GIF double file, and the location and
contact lines); `bot._safe_name`; `bot.DASH_KEY` on the decoded strings; `chatlog.message_time`; `handle_message`'s
command split (`bot.py:384-395`) and the two device-quiet predicates (`bot.py:262-303`). Inputs include
astral characters before a mention, `text_mention`, the topic-root reply, every forward kind, albums, `file_size`
absent, and floats like `1e-7` and `51.5`. The Rust test decodes the same JSON and checks the neutral fields and
the prompt lines built from them.

**New contract tests, group C, written and run against Python first, before 2d** (they have none today): the
scrub (a message carrying `k=` + 43 characters, and the same in a callback's message that is re-sent in an edit,
unscrubbed); `edit_date` on `ap:` and on `pm:` presses; album batching and `_for_ampi`; forward origins and the
withheld notes; mention offsets after astral characters; a press without `message`. About 400 Python lines.

**Re-estimate (replaces the 2b, 2d and total rows of section 14 for the seam).** 2b: Rust 2,200 becomes about
3,500 (types and helpers 500, `FakeChannel` and conformance 400, `decode`/`encode`/`ids` 700, which move out of
2d); tests and vectors 1,800 becomes about 3,200, including the generator. 2d: Rust 5,500 becomes about 5,100;
tests unchanged (no degraded re-runs) plus the 400 Python contract lines above. Net for the stage: about +900
Rust, +1,300 test and vector lines, **about +0.8 week for one person** (11.5-14.5 weeks single, 6-8 with two
workers). 2b is the reviewable surface; the conformance suite and the vectors are what make it cheap to review.

### 19.9 Known gaps for the next channel (not designed for now)

Listed so the next channel's design starts from them; none is built, none changes the Telegram port.
- Ids: snowflakes and string ids need the mapping table of 19.7; `REACT \d{1,12}` and `[message N]` in the prompt
  (`reactions.py:15, 20`) assume integer message ids.
- Buttons: Python allows up to 4 choices with 40-character labels, one per row; other platforms differ in count,
  label length and layout. Messages with buttons are never split and the card is unsplit (`approvals.py:206`); a
  platform with a smaller limit needs a rule.
- Press acknowledgement: `answer_press` is called late or not at all in places (`tgui.py:98-100`), which some
  platforms treat as a failure after a few seconds.
- `Shown` and `Sent.text` assume the platform echoes the text; if it does not, the channel must store what it sent.
- Forwards without an origin (`Forward.origin = Unknown` is withheld, `bot.py:846`).
- WhatsApp-style windows and asynchronous delivery: the primary channel must be able to send at any time (Q-C2).
- Threads supported in some conversations only (Telegram topics need a forum or private-topic mode); `new_thread`
  has one reset fallback today (`bot.py:1026-1038`).
- Conformance assumes a polled cursor; a webhook or gateway channel will not have one.

### 19.10 Risks and owner questions

Risks:
1. A 15-method trait without a second implementation is easy to get wrong. Mitigation: only what Python calls,
   `FakeChannel` as a real second implementation, the conformance suite, nothing built for imagined channels.
2. Drift between `decode` and what Python reads from the raw dict. Mitigation: the Python-generated decode vectors
   and the new group C contract tests.
3. The scrub is applied after decode, not on wire bytes; equal for every input Python can see, checked by vectors
   with escapes and astral characters.

Questions; **none blocks 2b**:
- **Q-C0 shape.** Decided by the orchestrator, open for the owner to overturn: a real seam (19 intro), not a full
  abstraction. Answering "full abstraction" would reinstate capability flags and degraded tests, about +1 week.
- **Q-C1 identity.** One owner per profile, each channel listing the owner's accounts there. Recommend yes, with
  Q-C7 so that "one owner" does not become the union of every channel's risks.
- **Q-C2 where notifications go.** Watcher notify, approval requests, permission requests and restart notes go to
  the profile's primary channel, which must be able to send to the owner at any time. Recommend yes; a per-watcher
  channel would be a new spec field, so not now.
- **Q-C3 approvals without buttons.** Not offered, never typed text (19.5). Recommend yes.
- **Q-C4 choice ids owned by bot logic** (19.5). Recommend keeping; reversing costs about 80 lines and a second
  vector set, and changes the shape of `ButtonPress`.
- **Q-C5 schema.** Option (2) of 19.7 (id-mapping table) first, option (1) later; no second channel before 2f
  unless the owner wants (2) earlier. Recommend (2).
- **Q-C6 wording.** The system prompt and the lines that name Telegram (19.2) stay literal in a `prompts` module
  for stage 2; per-channel wording is a follow-up.
- **Q-C7 per-channel trust.** Approvals, permission prompts, `/dashboard`, `/info` and watcher buttons happen only
  on one designated channel (the primary), not on any channel the owner has. Recommend yes.
- **Q-C8 device-quiet.** The hold after Ampi acts on its phone covers every channel whose owner account is signed
  in on that phone. Recommend yes; today's code covers Telegram only (`bot.py:262-303`).

## 20. S17: what 2c built and decided (8 December 2026; overrides earlier sections where it says so)

**Build (amends S15 and 13.2).** The glibc spike was built in WSL 20.04 for `x86_64-unknown-linux-gnu`. It contains rusqlite bundled, ring, rustls with the system roots, and tokio with a child process. It runs and prints `ok`.
- **`NEEDED` entries:** libc, libm, libpthread and libdl (glibc), **and libgcc_s.so.1**. Rust's std links the GCC runtime on glibc. libgcc_s is in `libgcc-s1`, which Ubuntu marks as required, so the release script's check allows exactly these five.
- **Highest symbol version:** `GLIBC_2.29`. The server has 2.39.
- **Owner's step:** running the spike on the server. The binary and its notes are outside the repo, in `reports/glibc-spike/`.

**unix-rpc Server (overrides 5 and S4 where they differ; Shared-crates `docs/unix-rpc.md` §3, draft 4).**
- **Where:** built in Shared-crates, not in Ampi. Option A of section 5 is dropped, because Shared main was free.
- **Async only** (tokio). Vigla agreed it needs no blocking Server.
- **Disconnect modes:** `serve(mode, handler, stop)` takes a required `DisconnectMode { AnyByte, EofOnly, Ignore }`. In `Ignore` mode, `gone()` never resolves; Vigla asked for that mode.
- **Raw lines:** `raw_requests()` hands the handler every complete line unparsed (`Request.raw`, `terminated`), and `Reply::Raw` writes bytes exactly as given. The reason is that serde_json refuses lines Python's `json.loads` accepts (lone surrogate escapes, NaN, a BOM, surrogatepass bytes) and cannot write `json.dumps` bytes. The bridge parses and writes with `pyjson`.
- **Stop:** `stop_grace` bounds how long a stop waits.
- **Stale socket:** `bind` replaces only a stale socket. The bridge first removes any file at the path, as Python's `os.unlink` does.
- **Branch:** `unix-rpc-server`, rebased onto main cd2c58e as 9b45501. Merging it onto main and tagging the pin are the owner's steps.

**permission-mcp.**
- In Rust, std only, as 11.1.
- It passes the D1 contract tests (`test_mcp_permission.py`, 167) against both Python and Rust.
- The bridge writes the binary's absolute path as the MCP `command`, with `args = []`. The path is the sibling of the running bridge binary (`current_exe()`), so it is the same in the install directory (S8) and in a cargo target directory.
- Proposal, not built: an `AMPI_PERMISSION_WAIT` override of the 1800 s wait, for tests. It would land in Python first.

**ampi-bridge so far.**
- Config, the store and the watch DB (two connections), and `--check`; dumpable is set first.
- The claude runner (S2). Its pipes stay open and drained until the child is reaped. Every end of a run goes through one stop, then `on_exit`.
- The run registry: `Control` without its socket.
- The tools hooks of `main.py:214-237`.
- One Unix-socket client, with CPython's mapping from errno to exception names.
- The permission broker on the Server (`EofOnly`), and `choice_id` for `pm:`.
- Shutdown order for 2v: pollers, then runs (cancel and await), then the broker's stop, then channels and store (section 12).
- Without `--check` the binary refuses to run ("not ported yet").

**Deliberate deviations recorded in the code.** Each is pinned by a test or vector where it can be.
- **Integers beyond 64 bits** in `max_concurrent_runs` and `run_timeout_seconds` saturate. The runner caps the timeout at 100 years and the semaphore at its maximum. Python accepts any int; Rust would panic.
- **Environment order:** the child's environment reaches it in sorted order (section 12).
- **Lone surrogates:** one cannot be in a Rust prompt. `claude_run_turn` keeps the one Python-only vector.
- **UTF-16/32 JSON** is refused where Python decodes it. No peer sends it.
- **Large replies:** a Unix-socket reply over 64 MiB is "a broken reply". Python reads without a bound.
- **Logs:** timestamps are UTC, and a Python crash prints its last line, not the traceback.
- **`--check` network errors:** the tail of the text differs. Only the prefix is pinned, as decided in S10.

## 21. S18: what 2v built and decided (8 December 2026; overrides earlier sections where it says so)

**Stubs in the 2v bot.** What 2d and 2e will port is answered with a fixed text and never starts claude.
- **Unported commands** (`/watchers`, `/persona` and the other commands of `COMMANDS` that the bot does not handle yet): "/NAME is not ported yet in this build."
- **Buttons** (`pi:`, `wt:`, `ap:`): a press without a message (`pi:`, `wt:`) only stops the spinner; one with a message is answered "Not ported yet in this build." and changes nothing. `pm:` presses go to the permission broker.
- **Attachments:** the file is not downloaded. If any message of a batch had a file, the owner gets `ATTACHMENTS_STUB` once ("Attachments are not ported yet in this build: the file was not saved."), and the run goes on with the words that came with it (a caption, other messages of the batch). With no words at all the stub is the only answer, as before. So the owner always knows that a file was not seen.
- **Social mode:** a private conversation in social mode answers `SOCIAL_STUB` and runs nothing; `/reset` leaves social mode.

**Switch-back and what is missing.** `serve::MISSING_PARTS` lists what is not ported (attachments, the unported commands, topic roles and `/info` through the tools socket, the `ap:`/`pi:`/`wt:` buttons, device-quiet, social mode, the watchers). The binary built with the `switchable` feature (the one the install would use) refuses to start while the list is not empty and says what is missing. Without the feature the bridge runs, for tests and development. The list shrinks with 2d and 2e; the test that it is not empty goes with its last entry.

**`AMPI_WATCHERS_SOCKET` is set but not served.** `serve` sets it in the environment of every run, as Python does, to `<run dir>/watchers.sock`. The run dir is `RUNTIME_DIRECTORY`, else Python's `tempfile.gettempdir()` (the first of `TMPDIR`, `TEMP`, `TMP`, `/tmp`, `/var/tmp`, `/usr/tmp` and the current directory in which a file can be created). Nothing listens on that socket yet, so `watchers` inside a claude run fails with a connection error. This is one reason why the switchable build refuses to start.

**Fixes after the review of 2v.**
- **Shutdown (B1).** `closed` is set first thing in `shutdown`. A worker checks it under the state lock before it starts a job and drops the job silently, as Python's `_process` that waits for the conversation lock is cancelled. So a message queued behind a running one never starts a run during shutdown, and shutdown does not wait for one. The restart messages are unchanged (a batch that waits is dropped and announced). A batch that is flushed while they are sent starts nothing.
- **Running (S1).** `running[key]` is removed when the run is over, as Python's `finally` (`bot.py:612-614`) does: at once for a finished run, but after the "Stopped." message of a stopped run and after the failed reaction of a failed one, since Python's `finally` runs after its handlers. During delivery (an upload, a long reply) `/cancel` says "Nothing is running here." and `/reset` and `/status` see no run.
- **Group instructions (S2).** Read with universal newlines: CRLF and a lone CR become LF before `strip`, as `read_text` does. Bytes that are not UTF-8 stay an error.
- **Outside content (S3).** Taken over the messages that have a body only, as `bodies` in Python. It decides the mail deny, the origin, the tag and the broker's `outside_content`.
- **`/new` title (S4).** `datetime.now()` is local time. `zone::local()` follows glibc: `TZ` unset, or just ":", is `/etc/localtime`; empty is UTC; otherwise the name (a leading `:` dropped) is a file under `TZDIR` (default `/usr/share/zoneinfo`) or an absolute path, and a name without a `:` that is no file is read as a POSIX rule such as `CET-1CEST,M3.5.0,M10.5.0/3`. Anything unreadable is UTC. (`EST5EDT` is a zoneinfo file, so it is read as a file.)
- **`/cancel` (N2).** "Dropped N message(s)" is said first and the run is stopped after it, so "Stopped." comes later, as in `bot.py:1063-1068`.
- **A panic in a job (N3).** Each job runs in its own task. A panic is logged like a failed handler, `running[key]` is cleaned and the worker takes the next job. If a queue's worker is gone, the next message starts a new one.
- **Files (N4, N5).** The byte order marks of `Cargo.toml` and `serve.rs` are gone, and the crate description says what 2v has. `gettempdir` takes each candidate as `os.path.abspath` does (relative paths under the working directory, `..`, `.` and repeated or trailing slashes resolved lexically). If none can be written, `serve` ends with Python's last traceback line, `FileNotFoundError: [Errno 2] No usable temporary directory found in [...]`, logged as an error, exit code 1 (Python's uncaught exception ends the process with 1 as well).

**Second round of fixes.**
- **Restart messages (SF1).** In the same lock section that sets `closed`, every flush timer is aborted, before the restart messages are sent (each can take up to 5 s). So no batch is flushed into nothing meanwhile: every batch that waits gets `RESTARTED`.
- **Typing (N-c).** The typing task is held by a guard that aborts it when dropped, so a panic or an early return cannot leave it running past shutdown.
- **Attachment notice (N-e).** When there are words to run, a failed `ATTACHMENTS_STUB` send is ignored and the run goes on.
- **Shutdown and deliveries (N-g1).** Python cancels the whole `_process` task. After the run tokens are cancelled, shutdown aborts the job tasks of the conversations that are no longer running (they deliver a reply or files), so a slow upload cannot hold it up. A stopped run still sends "Stopped." (its entry is still there), as Python's `except CancelledError` does. Shutdown still waits for those, and for nothing else.
- **Known gap, kept (N-g2).** A message is handed to its conversation's worker, which marks the conversation running when it wakes; Python marks it in the same step as it takes the lock. A `/cancel` that arrives in that moment (microseconds, on the same runtime) says "Nothing is running here." in Rust and would stop the run in Python. Matching it needs the running entry to be made in `submit`, and it is not worth the extra state. A shutdown that cancels a job while it still builds its prompt also lets the run end as "Stopped." where Python's cancelled task says nothing.

## 22. S19: what 2d built and decided (8 December 2026; overrides earlier sections where it says so)

2d ported everything the 2v stubs answered for, except the watchers. One commit per feature, in this order: attachments, the tools socket (topics, `/info`, `/dashboard`, `/persona`, `/topic`), the approvals relay, social mode, device-quiet. The stubs of S18 are gone, apart from these: `/watchers`, `/watcher` and the `wt:` buttons still answer as S18 says (2e). `serve::MISSING_PARTS` is now three entries, all 2e: the two commands, the `wt:` buttons, and "watchers: engine, control socket, migration".

**Where things are.** `bot/attach.rs` (attachments and transcripts), `bot/tools.rs` (topics, `/info`, `/dashboard`, `/persona`, `/topic`, the `pi:` buttons), `bot/approvals.rs` (the relay and its `ap:` buttons), `bot/quiet.rs` (device-quiet), `tg_reader.rs` (the tg-reader client). `Bot::wire(Extras)` is `main.py`'s attribute assignments: `tg_socket`, `tools` (`info_ui` and `topics`, only with `[tools] approvals`), `approvals` (the first profile's bot only), `quiet`, and two deployment inputs, `python` and `watchers_socket`.

**What stays as Python has it.**
- **The poll loop awaits the pre-filters.** `Inbox::on_event` is async and awaits `_already_running` and then `_typed_on_ampis_phone` before it hands the event on, on the poll task, one event at a time. A held-message check that asks the tools socket delays the next event, as it does in Python's loop. The check can take up to 10 s (connect) + 3 s (write) + 3 s (read), not 3 s: the 3 s is the timeout of each operation after the connect, in both bridges.
- **Request fallbacks.** A request for a topic goes to the topic; a 400 there goes to the main chat (`fallback_main`). Inside each attempt the channel sends the styled card and, if Telegram refuses it, the plain text. So the accidental order of `test_quirk_a_topic_telegram_refuses_is_first_taken_for_a_formatting_error` (styled in the topic, plain in the topic, then styled in the main chat) is kept.
- **Held buttons.** A held button is answered with the note cut to 190 characters; `/cancel` (with or without the bot's name) and an `ap:` reject (`n` or `xreject`) always pass; a `pm:` reject is held (pinned in `test_quirk_a_held_permission_reject_is_held_too`). Without an answer from `device.quiet` everything is held if a phone was ever known to be set up (`configured`, remembered from the last good answer), else nothing.
- **The relay runs on `bots[0]` only**, with `own_bots` the sorted ids of every profile's bot. It is a task that `serve` aborts first when it shuts down, before the pollers are stopped. It is also supervised: if it ends, the bridge shuts down, as Python has it among the `pollers`. Every tick runs as its own task, so a panic in one is logged as "approval relay failed" and the next tick goes on. A press task that is dropped in the middle of `approvals.decide` takes its request out of `running` (a guard). A tap that waits for `approvals.decide` (up to 900 s) is a task of the bot and is cancelled by `Bot::shutdown`, as in Python.

**Deviations (outside behaviour is the same unless it says so).**
1. **Download errors (attachments).** Any failure of the download is "download failed". Python lets an error that is not a Telegram error out of the handler, which then fails and says nothing.
2. **tg-reader.** `tg_reader::request` is the client's `request` with its own semantics (a socket that is missing or refuses is an error reply, not an exception; the timeout applies to each operation). It is a second client beside `services::ask`, as in Python.
3. **`msg._protected`.** Python marks the message dicts; Rust carries the ids of the messages that came while the chat was protected in `Job.protected`. The reply's attachments are saved when its message is in that list, as before.
4. **Tools replies are read loosely.** `resp.get("x")` of whatever type is read as `str()` or a truth test, as Python does. A request or notice whose `id` is not an integer that fits in 64 bits is a failed tick ("approval relay failed" in the log, and the next tick tries again) where Python would have used any hashable id. A `choices` entry or `where` with a bool where an int is meant is read as Python's `isinstance(True, int)` says for `where` (a topic of 1) and refused for `key`.
5. **Button numbers.** `int()` of the id in `ap:ID:...` follows Python (white space, a sign, any script's digits, single underscores), but a number outside 64 bits is treated as not a number (Python would send it on to the tools, which would not know it).
6. **A watcher decided through a request.** Python tells the watcher engine to pick it up (`mark_dirty`, `sync_soon`) when `approvals.decide` answers `ok` with `watcher`. There is no engine yet: **2e must add that call** in `Relay::handle_press` (the place is marked).
7. **The protect list.** `protected_chats` is the bots' ids, the groups' chats and the Telegram watchers' peers of the profiles. **2e must add** the chats of the watchers v2 triggers `telegram.new` (their peers; the list stays incomplete until each is known). Until then the list **fails closed**: `complete` is false when a config watcher of kind `telegram` does not know its peer, and also whenever the watch database remembers any `telegram.new` trigger (a `wt_triggers` row whose state has a `peer_id`), or cannot be read. A trigger that never ran leaves no row and is not seen. 2e replaces this by the peers themselves.
8. **Social mode's interpreter.** The social MCP server stays Python (S7, option B). The bridge writes the same `--mcp-config` with `command` the interpreter and `args` `-I -m assistant_bridge.social_mcp`. The interpreter is `AMPI_PYTHON`, which must be an absolute path to a file that exists. There is **no `PATH` search and no default**: the unit's `PATH` starts with `/home/assistant/.local/bin`, which runs can write to, so a planted `python3` would become the server (S7 rejects exactly this); Python uses `sys.executable`, the root-owned venv. Without it a `switchable` build logs an error and exits 1 at start; a development build logs a warning and a social run answers a fixed text (`SOCIAL_NO_PYTHON`) and runs nothing. It is a deployment input, not a config key. **The future `install-bridge.sh` must write `Environment=AMPI_PYTHON=/home/assistant/app/.venv/bin/python` into `rust.conf`.** A unit test pins that the `--mcp-config` command is exactly that path (the contract harness only checks for a `python*` name; it now sets `AMPI_PYTHON=sys.executable` in `bridge_env`). `AMPI_WATCHERS_SOCKET` in the server's environment is the path `serve` computes (the run dir's `watchers.sock`), as Python's `main` puts it in `os.environ`; `AMPI_TOOLS_SOCKET` is read from the process.
9. **Social messages.** `_send_text(social=True)` records every chunk that went out, also those before a failed one (`SendFailed.sent`), as the loop in Python does. The same for the outcome of a social request edited into its message.
10. **The log of a held event** rounds the seconds with Rust's `{:.0}`; Python's `%.0f` rounds half to even the same way, so only the exact half of a second can differ. Nothing reads it.

**Python behaviour pinned, not fixed.** The order of fallbacks above; the held `pm:` reject; `/social` in a group says it is for the private chat only; a social run without a tool rule says why and runs nothing; the answer to a checkout request (`PRIVATE_REQUEST`) is logged as `Request #N (label)` and its outcome only, not the text of the request; the high-risk confirmation window is 30 s and a second tap after it arms again.

**Gates.** The seven contract files (telegram 8, lifecycle 12, permissions 5, messages 13, slice 51, channel 56, approvals 18) pass in full against the Rust bridge and against Python; none of them needed the watchers. `scripts/rust-check.sh` and `tests/vectors` are green.

**After the two reviews of 2d** (what changed, and what was decided).
- *Social interpreter* (deviation 8): no `PATH` search, no default; see above.
- *Shutdown.* The poller races each event against the stop (`tokio::select!` in `deliver`): the event being handled is dropped, the rest of the batch is neither handled nor acknowledged, and the offset of the one dropped was saved first, as when Python cancels its poller task. The relay is aborted before the pollers are stopped. A download whose future is dropped removes its `.part` file (a drop guard).
- *Python's gap in a run.* `_running` is popped after the prompt is built and set again before the run (`bot.py:491`, `:540`); in between `/cancel` says "Nothing is running here." and `/reset` goes through. Rust has the same gap, with a test.
- *Store errors.* A store error in `/persona` or in a topic title is raised (Python does), not taken for "not set"; so is one from `add_social_message` in the relay's tick (the tick fails: "approval relay failed"). In `send_content` (a social message that already went out) it is only logged: Python would raise out of `_send_text` after the message was sent and nothing can be done about it, so the choice is to keep the answer to the owner.
- *Ids.* A `sendMessage` reply without a `message_id` is carried as id 0 by the channel; nothing is stored for it (`add_social_message` gets no id, `approvals.notified` gets `null`), as `isinstance(message_id, int)` does in Python. A run record of a social run with an empty error stores no error, as `"failed" if result.error else None`.
- *Log lines* restored: "request #N: topic T refused (...), main chat instead". The line "formatted request #N rejected" is the channel's "formatted message rejected" (the channel does not know the request number).
- *Tests that fail with the feature broken* (each was run with the feature broken in a scratch copy, and failed): a second tap while a request is carried out (one decision sent, the note answered); the running guard; a notice for a gone topic goes to the main chat; a notice is acknowledged only after it was sent, and a failure stops the rest; a 4xx request is marked shown and the owner is told; the protect list every 300 s and every 60 s while incomplete (the relay's clock can be moved on in tests); the held `ap:` reject exemption and the hold without an answer from a set-up phone; the transcript (text, empty, error cut to 300, pending polled every 3 s for 60 s, the `voice` payload); the files of a quoted message in a protected chat, not for Ampi's own bot nor a withheld forward. Not tested: a panic in a tick (nothing in a tick panics; the guard is code only), and the relay ending in `serve`'s select.

**What 2e must add.**
- The watcher engines, their `watchers.sock` control socket (the bridge exports its path to every run already) and the migration of old watchers; then `/watchers`, `/watcher` and the `wt:` buttons (`Bot::on_press` answers "Not ported yet in this build." now), and `cmd_cancel`'s extra: from the main chat `/cancel` also stops a running watcher (`bot.py:1055`).
- The two hooks above (6, 7), and the topic delivery of watchers (`/topic watcher NAME` only asks `topic.deliver` today; the engine must honour it).
- Empty `MISSING_PARTS` and, with it, remove the test that it is not empty (`a_switchable_build_refuses_while_parts_are_missing` needs its own list then).

## 23. S20: the plan of 2e (8 December 2026; overrides earlier sections where it says so)

Owner answers that set the scope: Q3' yes, so `migrate.py` and the
20 s `migrate_later` task are cut; the old `[[profiles.watchers]]` blocks still parse and are ignored. Q4: no user
regex exists today; `scripts/regex-preflight.py` is rerun before 2f.

Order (tests first, Python is the oracle; one Rust worker at a time, because C: has room for one build folder):

1. **2e-A1, vectors (Python only).** Groups E1-E3 of section 9 as vector files under `tests/vectors/`, generated
   from the Python modules and asserted against them: every trigger kind's `poll` with scripted answers,
   `_fresh`, `_every`, `_at` around both DST changes of Europe/Nicosia, Europe/Athens, Europe/Berlin,
   America/New_York, Asia/Kolkata (no DST, half-hour offset) and Australia/Adelaide (half-hour offset with DST),
   leap day and midnight; `_filter_lines`; `describe_item`; the pipeline helpers (`_clip`, `untrusted`,
   `_json_from_text`, `json_schema_for`, `_unlink`, `_defang`, the two system prompts); `_failure`,
   `_kept_error`, `TRANSIENT`, `REFUSED`.
2. **2e-A2, contract tests (Python only).** Groups E4-E5 as bridge contract tests: the engine paths (sync,
   caps, retry delays, parked and resumed items, recover at start, `test`, `propose`, the builder, run and
   status files, topic delivery), the control socket matrix by caller class, `/watchers`, `/watcher`, the `wt:`
   buttons, `/cancel` stopping a watcher, the approvals hook (`watcher` in a decide answer) and the protect list
   with the `telegram.new` peers. All pass against the Python bridge.
3. **2e-B1 (Rust).** Triggers, pipeline helpers and failure classification as pure functions on the A1 vectors.
4. **2e-B2 (Rust).** The engine, the pipeline runtime, the control socket, the Telegram UI and the hooks; empty
   `MISSING_PARTS`. Gate: every bridge contract file passes against the Rust bridge.
5. Two skeptic reviews, fixes, report.

## 24. S21: what 2e built and decided (9 December 2026; overrides earlier sections where it says so)

2e-B2 built the watcher engine, the pipeline runtime, the `watchers.sock` control socket, the Telegram UI and the
hooks, and emptied `serve::MISSING_PARTS`. Python is the oracle; every item below names where it differs or why a
Python behaviour is kept.

**Where the code is** (`rust/crates/ampi-bridge/src/watch/`): `engine.rs` (the engine: sync, pollers, workers, the
queue, retries, runs, parked and recovered runs, status and run files), `engine_ops.rs` (manual run, retry, `test`,
`propose`, the builder, the library catalog), `pipeline.rs` (steps: script, structured, agent, action, resume),
`control.rs` (the socket, `list_text`, `show_text`, `HELP`), `ui.rs` (`/watchers`, `/watcher NAME`, the `wt:`
buttons), `b64.rs`, `social_stub.rs`, `help.txt`. The bot keeps the UI in `Extras.watch`; `serve.rs` makes one
engine per profile and binds the control socket before the brokers.

**Deliberate differences**

- **Cancellation.** Python cancels an asyncio task. Rust gives every run a `CancelToken`; `execute` selects on the
  pipeline, the run timeout and the engine's `closing` token, cancels the token and then awaits the pipeline (a
  `claude` future is never dropped, so its process is always reaped). A timeout ends the run `failed` with "the run
  took longer than N s"; a shutdown ends it as cancelled (the item goes back to the queue, as Python's
  `CancelledError` path does). The pipeline's non-step ending is `Stop::{Cancelled, Crash}`; a crash leaves the run
  row `running` and the worker marks the item failed, as in Python.
- **`BUILDER.md`** is embedded with `include_str!` from `src/assistant_bridge/watch/BUILDER.md` (Python reads it from
  the package at run time). One file, two readers; a change to it needs a rebuild of the Rust bridge.
- **The social test stubs** (the canned Instagram/Threads answers of `test`) are embedded as JSON generated from the
  Python constants (`social_stub.rs`).
- **`base64`** is only a dev-dependency of the crate, and no new dependency is allowed in 2e, so `b64.rs` has its own
  encoder and the two decoders: Python 3.12's `binascii.a2b_base64`, lenient (what the keeper sends) and with
  `strict_mode` (`validate=True`, for space changes), with Python's error classes and texts (leading padding, excess
  data after padding, discontinuous padding, one leftover data character, `ValueError` for non-ASCII text).
  `tests/vectors/watch_b64.json` (13 k strings, made by `gen_b64_vectors.py` on Python 3.12.3) is checked in both modes.
- **The `/cancel` extra** (`bot.py:1055`, cancelling a running watcher through the chat's `/cancel`) is dead code in
  Python (nothing ever registers a `run_watcher`), so it is not ported.
- **The old watcher migration** (`watch/migrate.py`, `migrate_later`) is cut (owner answer Q3'). The
  `[[profiles.watchers]]` blocks still parse and are ignored; `watch/cli.py` stays Python.
- **The protect list** (`serve::protected_chats`) now reads the `peer_id` that each `telegram.new` trigger saved in
  `wt_trigger_state` (an int that is not a bool); a trigger that has not learned its chat yet makes the list
  incomplete, which the relay retries in a minute. **Stricter than Python, on purpose:** until every engine has
  synced once, the list is also incomplete while the watch database holds any `telegram.new` trigger state with a
  `peer_id` (the 2d `has_telegram_new_trigger` check, kept for the start-up window, since the engines do not know
  their triggers before the first sync); the daemon simply asks again in 60 s.
- **Atomic check-and-start.** Python's single event loop makes the social `run instagram-dms` check (busy, gap, enqueue)
  and `start_build` (builder busy, daily count, existing builder, start) atomic because nothing awaits in between; on
  Rust's threads each holds one lock across the whole sequence (`Control.social_runs`, `Engine.build_gate`).
  `sync` is serialized by `sync_lock` (Python's `run_forever` and `ui.press` could overlap two of them at an await and
  start a task set twice), and `start_tasks` stops an existing set for the name before it starts the new one.
- **Store errors**: `_mark_acting` raises in Python, so here a failed update is `Stop::Crash("StoreError: ...")` before
  the action is sent. In `_cancelled` (the bridge is stopping) Python also raises; Rust logs the error and goes on,
  so the other half of the stop is still written.
- **Strings of numbers**: `limit`/`items` of the control socket follow `int()` of a str (sign, single underscores
  between digits; `"1__0"` is an error). A truthy `space_changes` that is not an object fails the step with
  `AttributeError`, as `.items()` does.
- **Shutdown order** is Python's: bots, then every engine (`shutdown`), then the control socket, then the brokers.

**Python behaviours ported as they are (PYTHON-BUG?)**, each pinned by a contract test:

1. `watch.settings` thread parsing: `"55"`, `None` and `0` give the main chat, `True` is topic 1, any other
   non-bool int is the thread.
2. `watchers build` without a name gets no reply (Python raises, the socket closes). The same holds for
   `validate`/`test`/`propose` without a name, a non-numeric `limit` or `items`, and a `cmd` that is a list or dict.
3. `/watcher NAME` sent from a topic sends its buttons to the main chat (the plain texts stay in the topic).

**Known small differences, left as they are** (from the 2e review; none reachable in normal use):
- `lib_catalog` skips a library file named exactly `.py`, which Python's glob would list, and swallows `mkdir` and
  read errors that Python raises;
- `BUILDER.md` is embedded (above);
- `list` and `show` print zeros when reading today's counters (`db.today`, `queued_count`) fails, where Python raises
  and the reply is lost;
- `check_parked` treats an unparsable `until` as expired, where Python raises and skips that pass.

**Not ported / different, with reasons:** nothing of the watchers' behaviour is left out except the three cuts above
(`/cancel` extra, migration, `cli.py`). Times use wall-clock (civil) arithmetic as B1 does.

## 25. S22: the switch-over, 2f (overrides section 13 where it says so)

**Pieces**
- `scripts/rust-release.sh bridge` builds `ampi-bridge` and `permission-mcp` (glibc target, S15; feature `switchable`),
  checks that they need only glibc's libraries and nothing newer than the server's 2.39, and writes their lines in
  `rust/dist/manifest.txt`. There is no `social-mcp` binary: social stays Python (S7).
- `deploy/install-bridge.sh --rust DIR | --python | --status`. Order for `--rust`: verify the hashes, refuse if a run is
  going on (any child of the bridge; `--force` overrides), install to `/usr/local/lib/ampi-bridge/`, `--check` with the
  Rust binary, stop, copy the database, write the drop-in, start, watch for 30 s. A bridge whose process ends in that
  time is taken back to Python by the script. `--python` also copies the database first.
- The drop-in sets `AMPI_PYTHON` and the new `ExecStart=`. `install.sh` (an ordinary deploy) leaves it alone, so a deploy
  keeps the bridge in use; the Rust binaries change only through `install-bridge.sh`.
- The database copies are in `/root/ampi-bridge-backups/` (root only). They hold conversations: delete them after the soak.
- The runtime's blocking pool is capped at 32 threads (13.1).

**Why the other daemons accept it.** `ampi-tools` and `ampi-pkg` know the bridge by the unit's `MainPID`; the drop-in runs
the binary directly, so that is the Rust process.

**Tests**
- `tests/contract/test_switch_back.py`: Python, Rust, Python on one config and database. One conversation goes on with the
  same session id, `/model` is kept, no update is run twice, the tables do not change.
- `scripts/test-install-bridge.sh` (as root, in a mount namespace of its own): wrong hash, failed check, a bridge that
  does not stay up, no database, the switch, a run going on, the way back.
- The bridge contract files run against the release binaries, not only a debug build.

**On the server, in this order:** the regex pre-flight again (S14, 6); `install-bridge.sh --rust`; a message round trip, a
permission card and a watcher run; the soak and the switch-back drill (13.5).
