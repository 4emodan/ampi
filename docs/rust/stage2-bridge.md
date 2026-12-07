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

All in the Ampi workspace `rust/` (resolver 3, edition 2024, rust-version 1.88, `unsafe_code = forbid`,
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

Offset handling is in the bot (saved before the update is handled: at-most-once), pinned by three tests in
`test_bridge_telegram.py` (`:83`, `:96`, `:114`).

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
4. **Q8.** `social_mcp`: Option A (python shim) or B (keep in Python until stage 6; amends D-RW-8)? Recommendation: B (S7).
5. **Q9.** Confirm the binaries install to root-owned `/usr/local/lib/ampi-bridge/` (S8).
6. **Q4.** Run the regex pre-flight over the deployed watchers and tell which time zones they use, before 2e (read access to live specs, which a worker does not have).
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
others may follow. The Rust bridge therefore gets a channel layer: neutral types and a trait that the bot logic
uses, with Telegram as the only implementation. No second channel is built. The port rules stand: on Telegram
the outside behaviour is byte-identical to Python (messages, HTML, splitting, buttons, `pm:`/`ap:`/`pi:`/`wt:`
data, retry and back-off, offsets, DB contents), no new config key (plan rule 1), switch-back to Python works.
Python line numbers are `src/assistant_bridge/` at bc764a7. This is S16, the next S-item after section 18's
S1-S15; it is numbered section 19 because sections 16 and 17 exist.

### 19.1 The line: channel versus tool

Telegram appears in two roles. They stay apart.

- **Channel**: the bot the owner talks to. Everything that goes through the bot token (`TelegramAPI`,
  `telegram.py`): updates in, messages, buttons, edits, files out. In scope of S16.
- **Tool**: Telegram as something Ampi uses with the owner's own account (MTProto, tg-reader) or through the
  tools daemon. Out of scope; stays Telegram-named, untouched by the layer.

Where the line falls, case by case:

| Case | Side | Why |
|---|---|---|
| `tg_reader` (voice transcript request, `bot.py:928-944`, `tg_request`) | tool | owner's account. The bridge calls it only from the Telegram channel's attachment path (19.4): a `Transcriber` injected into `channel-telegram`, never seen by bot logic |
| `ops_telegram`, the tools daemon's telegram store, `telegram.read/send/edit/delete/mark_read` ops (`watch_spec.py:105-108`) | tool | run in the daemon as the owner's account; the bridge never executes them. They stay in `watch-spec` as vocabulary |
| `telegram.new` trigger, `kind = "telegram"` v1 watchers, `peer_id` | tool | read through tg-reader |
| watcher `notify` step (`watch_spec.py:700-714`: keys `template`/`text`/`format`, **no target**) | channel | the engine sends it with `bot._send_text(owner_chat_id, thread, ...)` (`engine.py:145-175`): to the owner, via the bot. It is "message the owner", not "write to a Telegram chat". Becomes `OwnerPort::notify` (19.7) |
| `telegram.send {chat, text}` as a watcher `adapter` step (`BUILDER.md:129`, `SENDS_OUT`, `watch_spec.py:201`) | tool | the daemon sends as the owner to a fixed chat; risk class `route=("chat",)`. Not a notify; not touched |
| `bot.notify` (`bot.py:697-702`), approval requests and notices, permission requests, `/watchers` UI | channel | all through `bot.api` |
| `watch.settings` `thread` (`engine.py:152-157`), `topic.deliver` (`topics.py:103-108`) | channel data held by the daemon | a topic number of the owner's bot chat. Daemon protocol unchanged (stage 3) |
| `telegram.protect {ids, bots}` (`approvals.py:163-175`, `main.py:100-131`) | **the one seam** | tells the tool "these chats are Ampi's own, never read or write them as the owner". Built from channel facts (bot id from the token, group ids) and from tool facts (watcher peers). It is a method of the concrete `TelegramChannel` (`tool_exposure()`), called by the wiring in `main`, not by bot logic |

Rule for any future doubt: if the bot token carries it, it is channel; if the owner's account or the daemon
carries it, it is tool.

### 19.2 Inventory

"Neutral" means the concept exists on any chat platform and only the encoding is Telegram's. "TG" means the
concept itself is Telegram's. "Goes to" names where it lives in Rust.

Transport (`telegram.py`, `bot.py:223-247`):

| Item | Cite | Concept | Goes to |
|---|---|---|---|
| `call`: 5 attempts, 30 s, back-off `min(2**n,30)`, 429 `retry_after`, 5xx, non-JSON | `telegram.py:36-74` | neutral (retry) in TG encoding | `channel-telegram::api` (old `tg-api`) |
| long poll `getUpdates`, `allowed_updates = [message, callback_query]`, timeout 50+15, 1 attempt | `:81-87` | neutral (receive loop) | `channel-telegram`, inside `Channel::run` |
| error then wait 5 s, poll again | `bot.py:233-235` | neutral | `channel-telegram` |
| `getMe`, `setMyCommands` (errors swallowed) before polling | `bot.py:224-228`, `telegram.py:78-90` | neutral (connect, announce commands) | `Channel::run` start-up; commands come from bot logic |
| `sendMessage` (thread, `parse_mode`, preview off) | `:92-104` | neutral | `Channel::send` |
| `sendMessage` with `inline_keyboard` | `:106-119` | neutral (buttons) | `Channel::send_choices` |
| `editMessageText`, always drops buttons, optional entities | `:121-129` | neutral (edit) | `Channel::edit` |
| `deleteMessage`, 2 attempts | `:146-147` | neutral (delete) | `Channel::delete` |
| `answerCallbackQuery` (the spinner stops; text up to 190) | `:131-132` | neutral (acknowledge a press) | `Channel::answer_press` |
| `sendChatAction typing`, refreshed every 4.5 s | `:134-139`, `bot.py:826-830` | neutral (typing) | `Channel::typing` |
| `setMessageReaction` | `:141-144` | neutral but optional | `Channel::react`, cap `reactions` |
| `createForumTopic` | `:149-150`, `bot.py:1024` | TG encoding of "new sub-conversation" | `Channel::new_thread`, cap `threads` |
| `getFile` + download to `.part` + rename, 120 s | `:152-170` | neutral (fetch attachment) | `Channel::fetch` |
| `sendDocument` / `sendPhoto` multipart, 300 s, 1 attempt | `:172-183` | neutral (send file) | `Channel::send_file` |

Identity:

| Item | Cite | Concept | Goes to |
|---|---|---|---|
| owner check `user.id in owner_ids`, strangers logged and dropped | `bot.py:342, 367-374` | neutral; owner list is channel config | the channel sets `Inbound.from_owner`; bot logic drops the rest |
| private versus group versus other chat type | `bot.py:345-365` | neutral (`Direct`/`Group`) | channel sets `Conversation.kind`; other types are dropped by the channel |
| group lookup by negative `chat_id` from config | `config.py:97-98, 167-169` | neutral (named group) | bot logic, key `ConvKey` |
| `message_thread_id` only when `is_topic_message` | `bot.py:377` | neutral (sub-conversation) | channel decodes to `ConvKey.thread` |
| `chat_id < 0` means group, `chat_id > 0` | `bot.py:1015, 1019, 1044` | **TG sign convention leaking** | replaced by `kind` |
| negative thread ids as watcher pseudo-topics (crc32) | `bot.py:1056, 1272-1274` | bot-internal, never sent to a channel | stays in bot logic; see 19.8 |
| bot id from the token prefix, `own_bot_ids` | `bot.py:201-203`, `main.py:183-186` | TG (token format); concept "my own id" is neutral | `TelegramChannel`; exposed as `self_ids()` |
| `owner_chat_id = min(owner_ids)` | `config.py:93-95` | TG (a private chat id equals the user id) | `TelegramChannel::owner_conversation()`; bot logic asks the channel |
| group upgrade `migrate_to_chat_id` | `bot.py:346-354` | TG-only event; effect (move keys) is neutral | `Inbound::Moved{from,to}` |
| forum topic created/edited gives a title | `bot.py:379-381` | TG | `Inbound.thread_title: Option<String>` |

Text:

| Item | Cite | Concept | Goes to |
|---|---|---|---|
| Markdown to Telegram HTML subset, `links` flag | `text.py:64-132` | TG encoding of "formatted text" | `channel-telegram::text` (old `tg-text`) |
| `split_markdown`, `CHUNK_LIMIT 3800` code points; applied also to plain text | `text.py:15-61`, `bot.py:971` | neutral (splitting) with a TG constant | `channel-telegram`; bot logic never splits |
| `TELEGRAM_LIMIT 4096` (unused in Python), `MAX_MESSAGE 4000` UTF-16, `fit`, `[:3900]`, `[:4000]` code-point slices | `text.py:8`, `approvals.py:29-43`, `info_ui.py:47`, `tgui.py:51, 97` | neutral (a budget), TG numbers | `Caps.text_limit`; bot logic derives budgets (19.5) |
| UTF-16 offsets of entities (mentions) | `bot.py:421-429` | TG | decoded inside the channel (`mentions_me`) |
| HTML-400 fallback to plain text of the same chunk | `bot.py:975-981` | TG | `Channel::send` |
| `card_text`: hand-built HTML (`<b>`, `<blockquote>`), `shown_len` | `approvals.py:86-110, 251-261` | styled text is neutral; the HTML is TG | `Content::Card`, rendered in the channel |

Interaction:

| Item | Cite | Concept | Goes to |
|---|---|---|---|
| inline keyboards; callback data `ap:`, `pm:`, `pi:`, `wt:` (64 bytes) | `approvals.py:113-124`, `permissions.py:260-263`, `info_ui.py:45`, `tgui.py:50, 85` | neutral (a choice with an opaque id) | bot logic owns the id strings (19.6); channel carries them |
| dispatch by prefix; regex on `ap:` data in the poll loop | `bot.py:679-693, 254, 273` | neutral | bot logic, on `ButtonPress.choice` |
| commands `/cmd@bot args`, only without `forward_origin`; unknown `/x` is a normal message | `bot.py:384-395` | neutral text convention; the `@bot` suffix is TG | pure function in bot logic; `target` compared with `self_name()` |
| `set_my_commands` payload | `bot.py:60-76, 228` | neutral (command menu) | bot logic provides `Vec<CommandSpec>`; channel announces |
| reactions: allowed emoji list, aliases, seen/done/failed | `reactions.py:8-13`, `bot.py:641-669` | neutral and optional, list is TG's | `ReactionSet` from channel caps; `parse` takes it |
| replies (quote, topic root is not a reply) | `bot.py:857-864, 416-418` | neutral | `Inbound.reply_to` |
| forwards (`forward_origin`), kinds, "someone else's text" | `bot.py:834-846, 1277-1315` | neutral concept (relayed), TG encoding | `Inbound.forward` with the prompt line prebuilt |
| albums `media_group_id` | `bot.py:438-440` | neutral (attachments sent together) | `Inbound.batch_key` |
| edits of the owner's earlier messages | not subscribed (`allowed_updates`) | not used | no `Edited` event |
| edit of Ampi's own message with its entities kept; `edit_date` tamper check | `approvals.py:280, 371-374`, `permissions.py:310`, `tgui.py:96`, `info_ui.py:100` | neutral (edit), TG (entities, `edit_date`) | `Channel::edit` + `FormatToken`; `ButtonPress.message_edited` |
| attachments: photo, document, voice, audio, video, video note, animation; names, 20 MB, `inbox/` | `bot.py:889-926` | neutral | channel decodes to `Attachment`; bot logic keeps the stamp, `inbox/` path, notes |
| location, contact lines | `bot.py:871-877` | TG fields | channel prebuilds the prompt lines |
| voice transcript | `bot.py:928-944` | TG feature, tool | `Transcriber` in `channel-telegram` (19.1) |
| dashboard link sent, deleted after 300 s | `info_ui.py:58-78` | neutral, needs delete | cap `delete` |
| `is_from_offline`, `date` for device-quiet | `bot.py:262-303` | TG fields | `Inbound.sent_at`, `Inbound.deferred` |
| the dashboard-key scrub over the whole raw message | `bot.py:337-338` | neutral security rule | applied by the channel to every string (19.6) |

Storage (`store.py:13-69`, `watch/db.py:37`):

| Column or key | Holds | Concept |
|---|---|---|
| `conversations(profile, chat_id, thread_id)`, `runs(chat_id, thread_id)`, `owner_messages(profile, chat_id, thread_id, message_id)`, `social_messages(chat_id, message_id)`, `wt_builders(chat_id, thread_id)` | Telegram ids | neutral (conversation, sub-conversation, message) in TG encoding |
| `offsets(profile, next_update_id)` | poll cursor | neutral (cursor) in TG encoding |
| `settings` keys `protected:{chat}:{thread\|*}`, `topic-title:..`, `react:..` | ids inside key strings | neutral |
| `runs` tag `("chat", profile, chat_id, thread_id, words)`; `runs.register`; `topic.get scope` | ids to the daemon | neutral |
| `approvals.notified/decide {message_id}` | TG message id echoed back to the daemon, which checks equality | neutral (a message reference) |

Watchers: `bot.notify` and `_notify_text` are the channel (see 19.1); `tgui` (`watch/tgui.py`) is bot logic
(`WatchUI`) that happens to build `wt:` buttons and uses `send_choices`, `edit`, `answer_press`: it needs
nothing beyond the trait. Telegram-as-tool parts are in 19.1.

### 19.3 Crates (overrides section 4 rows for `tg-api` and `tg-text`)

| Crate | Kind | Holds |
|---|---|---|
| `channel` | lib, no network, no Telegram | neutral types (19.4), the `Channel` trait and `Inbox` trait (19.5), `Caps`, `Prose`, `ChannelError`, shared helpers (`scrub_secrets`, `utf16_len`, `fit`, `budget`, the topic-fallback helper of 19.7), and `channel::testing`: `FakeChannel` plus a conformance suite |
| `channel-telegram` | lib | `api` (old `tg-api`: hyper, retry, back-off, multipart, downloads, S6.4 error enum), `text` (old `tg-text`: Markdown to HTML, chunking, UTF-16), `decode` (update JSON to `Inbound`, entities to mentions and links, forward and attachment notes), `encode` (`Content` to API calls, HTML-400 fallback, cards), `TelegramChannel: Channel`, `ReactionSet` and `Prose` for Telegram, `tool_exposure()` |
| `ampi-bridge` | bin + lib | bot logic written against `dyn Channel`; no `use channel_telegram` except in `main.rs` wiring and in the contract-test builds |

Dependencies: `channel` needs only std, serde and serde_json (the `FormatToken` payload); it has no tokio
types in its public API except `Future` boxes (19.9). `channel-telegram` carries hyper, hyper-util, hyper-rustls,
rustls-native-certs (6.1, 6.2 unchanged). `channel-telegram` depends on `channel`; nothing depends on
`channel-telegram` except `ampi-bridge`. Both are Ampi-only (not Shared). Names are fixed here because they
appear in Cargo.toml and `deny.toml`.

### 19.4 Neutral types

All in `channel`. Small on purpose: only what the Python bot actually reads.

```text
ChannelId(&'static str)                     "telegram"
ConvKey { chat: i64, thread: i64 }          Telegram's (chat_id, thread_id); thread 0 = main
Conversation { key: ConvKey, kind: Direct | Group, title: Option<String> }
MessageId(i64)                              Telegram's message_id; the daemon only compares it
MessageRef { conv: ConvKey, id: MessageId }
UserRef { id: i64, handle: Option<String> } for logs only; never a decision input
Inbound (enum):
  Message(Message)
  Press(ButtonPress)
  Moved { from: ConvKey, to: ConvKey }     group upgraded (bot.py:346-354)
Message {
  at: MessageRef, conv: Conversation, from_owner: bool, sender: UserRef,
  text: String,                            text or caption, scrubbed, not yet stripped
  sent_at: Option<i64>, deferred: bool,    date; is_from_offline
  batch_key: Option<String>,               media_group_id
  mentions_me: bool,                       @bot mention or text_mention, UTF-16 handled inside
  replies_to_me: bool,                     reply to the bot's own message, excluding the topic root
  reply: Option<Quote { id: MessageId, text: String, forward: Option<Forward>, from_me: bool, is_topic_root: bool }>,
  forward: Option<Forward { note: String, origin: User{own_bot: bool} | Anonymous | Unknown }>,
  links: Vec<String>,                      hidden link targets (text_link)
  notes: Vec<String>,                      prompt-ready lines: shared location, shared contact
  attachments: Vec<Attachment>,
  thread_title: Option<String>,            forum topic created or edited
  protected: bool                          set by bot logic after queuing (bot.py:449); not by the channel
}
Attachment { kind: Image|File|Voice|Audio|Video|VideoNote|Animation, name: String, size: Option<u64>, handle: AttachmentHandle(opaque), duration: Option<u32> }
ButtonPress {
  id: PressId(opaque), from_owner: bool, conv_kind: Direct | Group,
  choice: ChoiceId, on: MessageRef, shown: Shown { text: String, token: FormatToken },
  message_edited: bool                     edit_date present (approvals.py:280)
}
ChoiceId(String)                           the callback data, verbatim
Choice { id: ChoiceId, label: String }     rows: Vec<Vec<Choice>>
Content (enum):
  Markdown { text: String, links: bool }   Claude's reply and every message that was `markdown=True`
  Plain(String)                            `markdown=False`
  Card { card: Card, fallback: String }    approvals.py:251-261; fallback is `request_text(item)`
Sent { at: MessageRef, text: String }      text = what the platform reports as sent (see below)
FormatToken(serde_json::Value)             opaque to bot logic; TG: the bold/blockquote entities
Target { conv: ConvKey } plus optional fallback conv (19.7)
```

Decisions inside the types:

- **Content is Markdown or plain, not a rich model.** Claude's replies are Markdown (the system prompt says so,
  `bot.py:118-120`) and every owner-facing line is plain. The single richer thing is the approval card; it is a
  fixed struct (`who`, `what`, `details`, `risk`, `risks`, `reason`, `grant`), not a general document tree. A
  second channel renders the same `Card` its own way. No `RichText` model: nothing else would use it.
- **`Sent.text`**: the social-mode store records `sent.get("text") or chunk` (`bot.py:983`, `approvals.py:221`):
  Telegram's echo of the message as plain text, falling back to the chunk. The trait therefore returns it;
  `TelegramChannel` fills it from the API reply, exactly as Python does.
- **Prompt-ready lines** (`forward.note`, `notes`, `links`): where a platform feature only ever becomes a line of
  text for Claude, the channel builds the line. Byte-identity then lives in one crate with its vectors
  (`_forward_note` `bot.py:1288-1315` becomes `channel-telegram::decode::forward_note`, including the
  `https://t.me/{user}/{id}` link and `(@name)`), and bot logic never reads a platform field.
- **`from_owner` is the channel's judgement** (its config holds the owner accounts). Bot logic logs and drops
  strangers (`bot.py:367-374`). No decision anywhere uses `UserRef.handle`.
- **No `Edited` event**: Python does not subscribe to edits. Adding one would change Telegram traffic.
- **`ConvKey { chat, thread }` stays two `i64`**: today's DB columns, no schema change (19.8). Bot logic never
  does arithmetic or sign tests on them; `kind` replaces `chat_id < 0`.

### 19.5 The traits, capabilities and degradation

```text
trait Channel: Send + Sync {
  fn id(&self) -> ChannelId;
  fn caps(&self) -> &Caps;                      constant after start
  fn prose(&self) -> &Prose;
  fn self_name(&self) -> Option<String>;        @username, known after connect
  fn owner_conversation(&self) -> ConvKey;      the owner's private chat (config.py:93)
  fn run(&self, inbox: Arc<dyn Inbox>, stop: Cancel) -> Fut<Result<(), ChannelError>>;
  fn send(&self, to: &ConvKey, c: Content) -> Fut<Result<Vec<Sent>, ChannelError>>;      split inside
  fn send_choices(&self, to: &ConvKey, c: Content, rows: &[Vec<Choice>]) -> Fut<Result<Sent, ChannelError>>;
  fn edit(&self, at: &MessageRef, text: &str, keep: Option<&FormatToken>) -> Fut<Result<(), ChannelError>>;
  fn delete(&self, at: &MessageRef) -> Fut<Result<(), ChannelError>>;
  fn answer_press(&self, id: &PressId, note: Option<&str>) -> Fut<Result<(), ChannelError>>;
  fn typing(&self, to: &ConvKey) -> Fut<Result<(), ChannelError>>;
  fn react(&self, at: &MessageRef, emoji: &str) -> Fut<Result<(), ChannelError>>;
  fn send_file(&self, to: &ConvKey, path: &Path, kind: FileKind) -> Fut<Result<(), ChannelError>>;
  fn fetch(&self, a: &Attachment, dest: &Path) -> Fut<Result<Fetched, ChannelError>>;   Fetched: Saved | TooLarge{note}
  fn new_thread(&self, chat: i64, title: &str) -> Fut<Result<i64, ChannelError>>;
  fn transcript(&self, m: &Message, a: &Attachment) -> Fut<Option<String>>;
}
trait Inbox: Send + Sync { fn on_event(&self, ev: Inbound) -> Fut<()>; }
type Fut<T> = Pin<Box<dyn Future<Output = T> + Send + '_>>;
```

`Fut` is a boxed future, not `async fn` in the trait, so that `Arc<dyn Channel>` works and a second channel can
sit in a `Vec` without a new crate (rule 8: no `async-trait`). One allocation per call; irrelevant at chat rates.
Optional methods (`edit`, `delete`, `typing`, `react`, `new_thread`, `transcript`, `send_choices` with buttons)
have defaults that return `ChannelError::Unsupported`; the bot logic checks `caps` first and never relies on the
error.

```text
Caps { text_limit: TextLimit { unit: Utf16 | Chars, max: u32 },     Telegram: Utf16, 4096
       buttons: bool, button_id_max: u16,                           Telegram: true, 64
       edit: bool, delete: bool, typing: bool, threads: bool,
       reactions: Option<ReactionSet>,                              Telegram: today's ALLOWED and ALIASES
       voice_transcript: bool, download_limit: Option<u64> }        Telegram: Some(20 MiB)
Prose { name: "Telegram", group_noun: "Telegram group", threads_hint: "turn on topics for this bot in @BotFather." }
```

Degradation when a capability is missing (decided now, tested with the fake channel set to each state):

| Missing | What bot logic does |
|---|---|
| `buttons` | Approvals, permission requests, `/info` and `/watcher` buttons are **not offered**. The request stays pending in the daemon (approvals) or is refused as "nobody can approve" (permissions: the run is started with `NO_PERMISSIONS_PROMPT`, `bot.py:98-101`). A typed "yes" is never an approval: the nonce and message binding (`approvals.py:1-8`) is the security model. The profile needs one button channel for approvals |
| `edit` | Outcomes go as a new message. Python already does this when the edit fails (`approvals.py:375-376`) |
| `delete` | The dashboard link is not sent to this channel (it cannot be removed after 300 s); the owner is told to use a channel that can |
| `typing` | no indicator, nothing else changes |
| `reactions` | `_reacts` is false (Python already tests `hasattr(api, "set_message_reaction")`, `bot.py:644`), no `[message N]` ids in the prompt, no REACT instructions |
| `threads` | `/new` takes the reset path of `bot.py:1026-1038` and says `prose.threads_hint`; topic features of the daemon see only thread 0 |
| `text_limit` smaller | bot logic budgets are `cap - margin` (below); `send` splits at its own constant |
| `voice_transcript` | attachment note says no transcript (same line as today when `tg_socket` is unset) |

Budgets: Python uses 4000 UTF-16 (`approvals.py:29`), 3900 and 4000 code-point slices (`info_ui.py:47`,
`tgui.py:51, 97`) and 3800 code points for chunks. Bot logic takes them as `caps.text_limit.max - margin` with
margins 96, 196, 96, so on Telegram they come out as today's numbers exactly and the slice keeps Python's
code-point semantics (`cut_chars`). The chunk constant stays inside `channel-telegram`. (Python's `[:3900]` code
points can exceed 4096 UTF-16 with astral characters; that latent bug is copied and listed in the follow-ups.)

### 19.6 Rendering, splitting, callback data, scrubbing

**Rendering and splitting belong to the channel.** Bot logic hands `Content::Markdown { text, links }` or `Plain`
and gets `Vec<Sent>` back. `TelegramChannel::send` is `_send_text` (`bot.py:969-983`) verbatim: `split_markdown`
(also for plain, it strips and drops empty chunks), then per chunk `markdown_to_html` with `parse_mode HTML`;
on error code 400 resend that chunk as plain; any other error propagates; `thread_id or None`. Bot logic never
sees HTML, `4096` or `3800`. The cards: `Content::Card` renders `card_text` (HTML), uses it if `shown_len <=
4000`, else or on 400 sends `fallback` plain (`approvals.py:251-261`). `edit` with a `FormatToken` re-sends the
kept bold and blockquote entities only when the new text starts with the old one (`approvals.py:371-374`); that
test stays in bot logic (it knows `original`), the entities are the channel's token.

**Callback data.** The owner asked for the strings to be the Telegram encoding of a neutral "choice". The code
says something simpler and safer. All four families are `prefix:` plus fields (`ap:{id}:{nonce}:{y|n|a|x<key>}`,
`pm:{pid}:{nonce}:{y|n}`, `pi:{nonce}`, `wt:{nonce}`), built and parsed by the bot-logic modules that own the
nonces, and Discord's `custom_id`, WhatsApp's button id and Telegram's `callback_data` are all an opaque string
the platform hands back. Decision (a deviation from the brief, to be confirmed, Q-C4): `ChoiceId` is that opaque
string, **owned by bot logic** in one module `choice_id` (encoders, parsers, the 64-byte check against
`caps.button_id_max`, vectors). The channel passes it through untouched. Then "identical strings" holds because
nothing re-encodes them, and the two regexes in the poll loop (`bot.py:254, 273`) become parsers of that module
on `Press.choice`. Had the channel produced the strings, every family would exist twice (a neutral struct and a
Telegram encoder) with one more place to drift. A channel whose id space is smaller than 64 bytes would need a
lookup table inside that channel; none is planned.

**Scrub.** `DASH_KEY` (`bot.py:35, 337-338`) replaces dashboard link keys in the *whole raw message* with
same-length `x` so entity offsets stay put. Contract for any channel: every string that reaches bot logic has
passed `channel::scrub_secrets`. `TelegramChannel` runs it on the raw JSON text before decoding, as Python does,
so the result is identical by construction; the vector `text_render`-style set gets one scrub group.

**Errors.** Python branches on `e.error_code` in six places (`bot.py:977`, `approvals.py:187, 213, 244, 258`,
`permissions.py:295`, `engine.py:163, 171`). `ChannelError` is `Refused` (code 400: content or target not
accepted), `Denied` (other 4xx but 429: permanent), `Transient` (429, 5xx, network; carries `retry_after`),
`Unsupported`, plus a `description` that is shown to the owner where Python shows `e.description`
(`approvals.py:216`, `bot.py:1005`). The token never appears in any variant (6.4). The mapping is one function
in `channel-telegram` with a test per Python branch.

### 19.7 Owner port and the topic fallback

Bot logic never calls `Channel::send` with `owner_chat_id` spelled out. It uses a small `OwnerPort` built in
`main` over the profile's primary channel (the first configured; today the only one):

- `notify(text)` is `bot.notify` (`bot.py:697-702`): plain, to the owner's main conversation, a failure is a
  warning, not an error.
- `notify_in(thread, content)` is the engine's `_notify_text` call and the approval and permission `_send`:
  try the thread, and on `Refused` (the topic was deleted) resend to the main conversation. Python has this
  five times with the same rule (`engine.py:158-166`, `approvals.py:181-187, 238-247`, `permissions.py:288-298`);
  the port has it once in `channel` (`send_with_fallback`), tested against the fake channel with a refused topic.

A watcher `notify` therefore goes: pipeline step, `OwnerPort::notify_in(thread from watch.settings, ...)`, the
channel. The step has no channel field, so no spec, hash or `watch_spec` vector changes.

### 19.8 Ids and the database without a schema change

Stage 2 keeps the Python schema and contents (S12, 13.4: switch-back). So `ConvKey { chat, thread }` is
`(chat_id, thread_id)` of Telegram, read and written to exactly the columns and settings keys listed in 19.2.
`MessageId` is `message_id`. The poll cursor is `offsets.next_update_id`, saved before the update is handled
(`bot.py:238-239`), through an `OffsetStore` trait that `channel-telegram` takes at construction (so the channel
crate does not depend on rusqlite). Two rules keep the layer honest:

- Bot logic treats `ConvKey` as opaque except two documented facts: `thread == 0` is the main conversation, and
  `thread < 0` is a bot-internal watcher pseudo-topic (`watcher_thread_id`, `bot.py:1272`) that no channel ever
  sees (it is only a key into the store and the logs; `Channel::send` is called with `thread 0` for watcher
  reports, `bot.py:757`).
- The sign test on `chat_id` is gone; `Conversation.kind` replaces it.

What a second channel needs, as a **follow-up after 2f** (switch-back ends, a schema change is then allowed):
a `channel TEXT NOT NULL DEFAULT 'telegram'` column in `conversations`, `runs`, `owner_messages`,
`social_messages`, `wt_builders` and `offsets`, primary keys rebuilt to include it, the `settings` keys
(`protected:`, `react:`, `topic-title:`) prefixed or split, and `runs.register`, `topic.get` and the chat-log
directory names (`chatlog.py:19-27`) given the channel. Ids that are not integers (WhatsApp message ids are
strings) need `message_id` to become TEXT, which also touches the daemon's `approvals.notified/decide`
(`approvals.py:226, 314`), a stage 3 matter. Until then no second channel can be added; that is intended, and
the trait does not pretend otherwise.

### 19.9 Async shape, back-pressure, supervision

- tokio as in 12. Each channel is one task: `Channel::run(inbox, stop)` owns connect (`getMe`, then
  `setMyCommands` with errors ignored, `bot.py:224-228`) and the poll loop (error then 5 s wait, `:233-235`).
- **Events are delivered one at a time, in order, by awaiting `inbox.on_event`.** There is no queue between the
  channel and the bot. Python does the same: the loop body awaits `_already_running` and `_typed_on_ampis_phone`
  (which call the network, up to 3 s for `device.quiet`) before it spawns the handler (`bot.py:240-247`). Those
  two filters therefore live in the bot's `on_event`, run on the poll task, and spawn the handler task. The
  offset is saved by the channel before `on_event` is called. The back-pressure is that the next `getUpdates`
  is not sent until `on_event` returns, exactly as now. A bounded channel would move the filters to another
  task and change the order of `answerCallbackQuery` and the device-quiet notes; not done.
- Per-conversation order is the bot's locks (`_locks`, `_running`, batching timers), unchanged.
- Supervision (S10): the `run` future of each channel is one of the supervised tasks named `poll-<profile>`;
  if it ends, the bridge stops (`main.py:253-257`); shutdown cancels it through `stop`, then awaits (S2 style:
  never abort). The restart message to pending batches goes through `OwnerPort`'s channel, 5 s each
  (`bot.py:324-332`), after the pollers are cancelled.
- **Several channels at once** is allowed by this shape, not built: a profile would own a `Vec<Arc<dyn
  Channel>>`, spawn one `run` per channel with the same `Inbox`, and `Inbound` would carry the `ChannelId`.
  What it does not yet have (and 19.8 lists) is store support; so the code has exactly one channel per profile
  and a test that the profile constructor refuses two.

### 19.10 Config

Today's keys do not change and no key is added (rule 1). `bot_token_env`, `owner_ids`, `[[profiles.groups]]`
and the top-level `telegram_api` (`config.py:78-80, 113-127, 167-183, 299-340`) are read as before; in Rust
they build `TelegramCfg` and the profile's presence of a token means "the Telegram channel is enabled". The
validation errors (exit 2, empty stdout, the same texts, including "Telegram chat ID" and "Telegram user IDs")
stay byte-identical, so the config code keeps Telegram wording; it is a config of the Telegram channel.

Follow-up only, not for stage 2: a profile would list channels, `[[profiles.channels]]` with `type =
"telegram"` (taking today's keys), `type = "discord"` and so on, and the flat keys would stay accepted for one
Telegram channel indefinitely as a shorthand. `owner_ids` would become per-channel owner accounts of one
owner (Q-C1). Groups become per-channel. `[tools] approvals` already requires exactly one owner
(`config.py:355`), which fits.

### 19.11 Revised sub-stages (overrides the 2b row of S1, and adds to 2v, 2d, 2e)

| Sub-stage | Content | Gate | Size |
|---|---|---|---|
| 2b | `channel` (types, traits, `Caps`, helpers, `FakeChannel`, conformance suite) and `channel-telegram` (`api`, `text`, `decode`, `encode`, `TelegramChannel`), harness cert fix | as before: unit tests, `text_render`, `text_hashes` and new text vectors, retry and back-off in virtual time against an in-process fake, cert fix on its own (Python green before and after). New: trait-level tests with `FakeChannel` (below), decode vectors, the 19.6 error-mapping test | XL (was L) |
| 2c | unchanged. Config keeps the Telegram wording; the profile holds `TelegramCfg` | as S1 | XL |
| 2v | adds: `main` builds `TelegramChannel`, `OwnerPort`, passes `Arc<dyn Channel>` to the bot; plain message path, `/cancel`, `pm:` buttons, restart message, supervision run against the **trait**, with Telegram behind it | contract tests as S1: still run on Telegram through the fake Bot API | L |
| 2d | the rest of the bot against `dyn Channel`; `choice_id`; degradation tests; the attachment path calls `fetch` (naming and `inbox/` stay in bot logic); approvals, `/info`, `tgui` stubs use `send_choices` | contract tests on Telegram; plus the same bot tests re-run with `FakeChannel` in each degraded state (no buttons, no edit, no threads) | XL |
| 2e | watcher engine uses `OwnerPort::notify_in`; the `telegram.protect` list is built by `TelegramChannel::tool_exposure()` plus the watchers' peers | as S1 | XL |

Trait-level tests of 2b, in-process, no sockets:

1. The conformance suite (about a dozen cases, a generic function taking any `Channel` and a scripted peer):
   `send` splits and keeps order; fences stay balanced; `Refused` is returned for a rejected target;
   `send_with_fallback` falls back once; `Sent.text` is returned; `edit` without buttons; `answer_press` is
   called once per press; `run` saves the cursor before `on_event`; a failing `on_event` does not stop the loop;
   `stop` ends `run` without aborting a send in flight. Run against `FakeChannel` in 2b and against
   `TelegramChannel` over the in-process fake HTTP server in 2b; a future channel runs the same suite.
2. `scrub_secrets`, `fit`, `budget` and `cut_chars` vectors from Python (`DASH_KEY`, `fit` at the UTF-16 limit,
   the three Python budgets).
3. `OwnerPort` with a refused topic.
4. Decode vectors: Telegram update JSON to `Inbound` (mentions with astral characters before the mention,
   `text_mention`, the topic-root reply, forward kinds, albums, each attachment name and size rule, location
   and contact lines). They are the A3 vectors of section 9, now owned by `channel-telegram`.

Contract tests: none change. `tests/contract/test_bridge_*.py` run unchanged against the Rust binary through
the fake Telegram. That is the proof that the layer adds no outside difference. Python has no channel layer and
gets none (port rule 5: no features in the process being ported).

Re-estimate (replaces the 2b, 2d and total rows of section 14 for the layer only). 2b: Rust 2,200 becomes about
3,800 (the layer: types and helpers 700, `FakeChannel` and conformance 500; `decode` and `encode` 700, which
move out of 2d); tests and vectors 1,800 becomes about 3,300; elapsed 1.5 weeks becomes 2.5-3. 2d: Rust 5,500
becomes about 5,100 (the message decoding, `_send_text`, `_deliver` file handling and forward notes left; the
neutral types, `choice_id`, `OwnerPort` and degraded paths came in), tests 3,000 becomes about 3,600 (the
degraded-state re-runs); elapsed unchanged at 2-3 weeks. Net over the whole stage: about +1,200 Rust, +1,700
test and vector lines, about +1 week for one person (12-15 weeks single, 6-8 with two workers). The risk of
the layer is not the Rust; it is the extra review surface of 2b, which is why the conformance suite exists.

### 19.12 Risks and owner questions

Risks, short:

1. Over-abstraction: a trait with 15 methods is easy to get wrong without a second implementation. Mitigation:
   only what Python calls; `FakeChannel` is a real second implementation in 2b; no `Edited`, no rich model, no
   multi-channel store.
2. Prose in argv: the system prompt and `PERMISSIONS_PROMPT` say "Telegram" (`bot.py:103, 118-119, 148, 807`)
   and travel into claude's argv, which must stay byte-identical. They are built with `Prose.name` and checked
   against the Python golden (A4). Lines that name Telegram as a tool (`bot.py:128, 156-160`) stay literal.
3. Drift between `decode` and what Python reads from the raw dict: mitigated by the decode vectors from
   Python's own update fixtures, including the odd cases of `_tagged`, `_for_ampi` and `_withheld_forward`.

Questions (all recommended, **none blocks 2b**):

- **Q-C1 identity.** Is the owner one person on all channels? Recommend yes: one owner per profile, each channel
  lists the owner's accounts on it (`[tools] approvals` already demands one owner). Not blocking: 2b has one
  channel.
- **Q-C2 where notifications go.** Watcher `notify`, approval requests, permission requests and restart notes
  go to the profile's primary channel (the first configured), not to all. Recommend yes; a per-watcher choice
  would be a new spec field and so a new hash, so not now. Not blocking.
- **Q-C3 approvals on a channel without buttons.** Recommend: not offered, never accepted as typed text
  (19.5). Not blocking; matters when a second channel is designed.
- **Q-C4 choice ids owned by bot logic** (19.6, a deviation from "the channel encodes `pm:`/`ap:`"). Recommend
  keeping it; reversing it costs about 80 lines and a second set of vectors. Not blocking, but it fixes the
  shape of `ButtonPress`, so please answer before 2b starts if you disagree.
- **Q-C5 schema change.** Agree that the `channel` column and key rebuild are a follow-up after 2f, when
  switch-back ends, and that no second channel is attempted before it. Not blocking.
- **Q-C6 wording.** Per-channel system prompts (what Claude is told about where it talks) are a follow-up; stage
  2 keeps the Telegram wording. Not blocking.
