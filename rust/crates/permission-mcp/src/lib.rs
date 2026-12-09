//! The permission MCP server of Ampi, a port of `src/assistant_bridge/permission_mcp.py` (stage 2c, design
//! `docs/rust/stage2-bridge.md` 11.1). A stdio JSON-RPC server: `claude` writes one JSON line per message to its
//! stdin and reads one line per answer from its stdout. `approve` and `install_system_packages` are forwarded to
//! the bridge over a Unix socket (`AMPI_PERMISSION_SOCKET`, one request line and one reply line per connection) and
//! wait for the owner's answer. Standard library only for I/O: blocking sockets and one thread per tool call.
//!
//! Outside behaviour is Python's, quirks included (see the contract tests `tests/contract/test_mcp_permission.py`).

pub mod bridge;
pub mod oserr;
pub mod pytypes;
pub mod server;
pub mod stdin;
pub mod utf8;

pub use server::run;
