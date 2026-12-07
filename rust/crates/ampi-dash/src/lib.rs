//! Ampi's dashboard on the web, server-rendered. See `docs/rust/stage1b-dashboard.md` (section 11 wins).
//!
//! `model`, `util` and `view` are plain data and text and build everywhere; the daemon client, the
//! routes and the server are Linux (the socket, systemd activation) and are gated.

pub mod logger;
pub mod model;
pub mod util;
pub mod view;

#[cfg(target_os = "linux")]
pub mod app;
#[cfg(target_os = "linux")]
pub mod rpc;
#[cfg(target_os = "linux")]
pub mod server;
