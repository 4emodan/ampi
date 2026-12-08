//! Ampi's Telegram bridge in Rust (stage 2v; design `docs/rust/stage2-bridge.md`). So far: config, store, the
//! watcher database, `--check`, the runner, the permission broker and the bot of the vertical slice (`bot`, `serve`). Outside behaviour is the Python bridge's, byte for byte; the SQLite file is the
//! same file and a switch back to Python on it keeps working. Linux only (the bridge is a Linux service).

pub mod abilities;
pub mod bot;
pub mod chatlog;
pub mod check;
pub mod choice_id;
pub mod claude_setup;
pub mod cli;
pub mod clock;
pub mod config;
pub mod db;
pub mod error;
pub mod hardening;
pub mod logging;
pub mod pathlib;
pub mod permissions;
pub mod persona;
pub mod prompts;
pub mod reactions;
pub mod registry;
pub mod runner;
pub mod serve;
pub mod service_client;
pub mod services;
pub mod store;
pub mod tg_reader;
pub mod urlcheck;
pub mod watch;
pub mod watchdb;
pub mod zone;

pub use error::StoreError;
