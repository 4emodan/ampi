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

Runs fmt, clippy (`-D warnings`), the tests, a grep for banned Leptos features, and cargo-deny when installed.
Inside the script the shared-crates git URL is rewritten to a local checkout through `GIT_CONFIG_PARAMETERS`
(`SHARED_CRATES` overrides the path); nothing is written to any git config.

## Environment

- `AMPI_DASH_URL`: the public URL (host and origin checks).
- `AMPI_TOOLS_SOCKET`: the daemon socket, default `/run/ampi-tools/tools.sock`.
