//! Ampi's Telegram bridge in Rust (stage 2c; design `docs/rust/stage2-bridge.md`). So far: config, store, the
//! watcher database and `--check`. Outside behaviour is the Python bridge's, byte for byte; the SQLite file is the
//! same file and a switch back to Python on it keeps working. Linux only (the bridge is a Linux service).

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
pub mod registry;
pub mod runner;
pub mod service_client;
pub mod services;
pub mod store;
pub mod urlcheck;
pub mod watchdb;
pub mod zone;

pub use error::StoreError;
