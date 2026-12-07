# ampi-dash

The Ampi dashboard in Rust: server-rendered Leptos (`ssr` only, no hydrate, no islands, no server functions),
behind the same systemd socket as the Python `dash.py`. Linux only (it takes its socket from systemd).

## Direct dependencies (exact)

| crate | version | features |
|---|---|---|
| axum | 0.8 (0.8.9 locked) | default-features off |
| http | 1 | |
| hyper | 1 | http1, server |
| hyper-util | 0.1 | tokio, server, service |
| leptos | =0.8.23 | ssr, default-features off |
| log | 0.4 | |
| serde | 1 | derive |
| serde_json | 1 | |
| serde_urlencoded | 0.7 | |
| tokio | 1 | rt, net, time, sync, macros (current_thread only) |
| unix-rpc | git rev 631f34c4978346679902d4010dcabe3a72999854 | tokio |
| web-session | git rev 631f34c4978346679902d4010dcabe3a72999854 | |

Dev-dependencies: scraper 0.23 (HTML parser for the page tests), tokio (io-util added), tower 0.5 (util).

## Checks

    scripts/rust-check.sh

Runs fmt, clippy (`-D warnings`), the tests, the Leptos checks and cargo-deny when installed. The Leptos checks
are a grep for banned things in the source and the stylesheet (it fails if a path is missing or grep itself
fails, instead of passing) and a look at what `cargo metadata --locked` says Leptos is built with: only `ssr`
and what `ssr` itself implies; `hydrate`, `csr` and `islands` fail the check. Inside the script the
shared-crates git URL is rewritten to a local checkout through `GIT_CONFIG_PARAMETERS` (`SHARED_CRATES`
overrides the path); nothing is written to any git config.

## Release

    scripts/rust-release.sh

The owner runs this (in WSL or on Linux), then commits `rust/dist/manifest.txt`. It builds
`cargo build --release --locked --target x86_64-unknown-linux-musl`, copies the binary to `rust/dist/ampi-dash`
(not committed) and writes the manifest, the line `SHA256  ampi-dash` that
`deploy/install-dash.sh --rust PATH_TO_BINARY` checks the binary against before installing it. If the musl
target is missing the script prints `rustup target add x86_64-unknown-linux-musl` and stops; it never installs
it. The same binary must be the one that is copied to the server, as the hash is of these bytes.

## The daemon's replies (P18) and memory

`src/rpc.rs` is the crate's own `ask`: it connects, writes the request line with unix-rpc's framing writer,
reads the reply to end of stream into bytes (at most `MAX_REPLY`, 1 MiB, with the same timeouts as
`unix_rpc::client::ask_async`), and deserialises those bytes straight into the page's struct. No
`serde_json::Value` tree is built. The `{"ok", "error"}` envelope is read first (skipping every other field);
"signed out" and "this link" refusals still sign the page out. The failures are unix-rpc's `AskError`
(Connect, Timeout, TooLarge, Empty, BadJson, Io) as before, and a POST is never retried. Only the command and
the error category are logged, never serde's text (it quotes the daemon's data).
*Follow-up:* this moves into unix-rpc as a typed `ask` when the shared crates are open for change.

Two caps keep a hostile or broken reply small: the reply is at most 1 MiB, and no list in it has more than
1000 items (`model::MAX_LIST`; the log's page is 60 rows). Without the list cap a reply of tiny objects
(`{}`, 3 bytes) becomes a struct of about 200 bytes each. What real replies need: the largest is the log, 60
rows (`hub.activity` in `src/ampi_tools/hub_data.py`: `args_summary` 600, `result` 200, a few `detail` lines),
a few hundred KB at most; the other pages are tens of KB.

All the asks of one request (a page asks up to three times, a phone write twice) share one 45 s budget, below
the 60 s a connection may last. When it runs out the request is answered as a daemon that did not answer in time
(a write: "may or may not have happened").

Measured with `scripts/rust-memory.py` (a fake daemon, the release binary started the way systemd does,
12 concurrent requests of the log page, inside `systemd-run --user --scope -p MemoryMax=96M`, the service's
own limit; WSL, x86_64 gnu release build):

| reply | peak RSS (VmHWM) | answer |
|---|---|---|
| idle (after one request) | 3.3 MB | |
| 60 rows of 3 KB (a real log page), 12 at once | 5.9 MB | 200 |
| 950 rows of 0.85 KB (810 KB, just inside both caps), 12 at once | 19.4 MB | 200 |
| 1 MB of `{}` (list cap), 12 at once | 9.3 MB | 502 |
| 1 MB of rows (list cap), 12 at once | 11.4 MB | 502 |
| 4 MiB of `{"id":1}` or `{}` (over the byte cap) | 9.7 to 10 MB | 502 |

For comparison, the first typed version (4 MiB cap, no list cap) with the same 4 MiB replies sat at the
96 MB limit (98 MB peak, VmHWM; the page took 72 s or did not answer in 60 s) and without that limit it would have been far higher (estimated from the struct size, about 200 bytes per {},\nat about 1 GB; not measured). That is why the caps are 1 MiB and 1000 items.

## Not in the dashboard

hyper's own answers to a malformed request (its 400 for a request it cannot parse, its 431 for a head that is
too large) are made before any handler runs and carry no `Content-Security-Policy` or other security header.
nginx stands in front of the dashboard (`deploy/nginx-ampi.conf`) and is what a browser talks to.

## Environment

- `AMPI_DASH_URL`: the public URL (host and origin checks).
- `AMPI_TOOLS_SOCKET`: the daemon socket, default `/run/ampi-tools/tools.sock`.
