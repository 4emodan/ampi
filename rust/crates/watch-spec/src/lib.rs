//! Ampi's watcher spec, in Rust: a port of `ampi_tools/watch_spec.py` and the rules the engine and pipeline
//! mirror from it, with exact parity (same hashes, same identities, same error texts) to Python 3.12.3.
//!
//! # Design
//!
//! * Triggers, steps and manifest entries are [`pyjson::Value`] dicts in Python's shape and key order: the
//!   owner's approval, the keeper and the JSON files compare and store them as JSON, so their shape is the
//!   contract. Everything else (names, limits, the snapshot) is typed.
//! * Python-internal crashes (a `KeyError` on a hand-built entry, a `TypeError` for a list where a text was
//!   expected) are [`Error::Crash`] with Python's exception type and text; a refusal of the spec is
//!   [`Error::Spec`] with Python's `SpecError` text.
//! * TOML is read with the `toml` crate (TOML 1.0, as `tomllib`). Where the documents differ the crate's error
//!   wording differs from `tomllib`'s: that is [`Error::Toml`], which a caller treats as "not valid TOML" only.
//!   A TOML date or time becomes a one-key table (see [`toml_value::DATETIME_KEY`]); integers are 64 bit.
//! * Every regular expression goes through `pytext::PyRegex`, never `regex` directly.

pub mod check;
pub mod consts;
pub mod describe;
pub mod error;
pub mod manifest;
pub mod parse;
pub mod pat;
pub mod permissions;
pub mod py;
pub mod retry;
pub mod schema;
pub mod step;
pub mod template;
pub mod toml_value;
pub mod trigger;

pub use check::{
    Files, check_path, check_path_py, check_path_value, check_snapshot, snapshot_hash,
};
pub use describe::{describe, trigger_text};
pub use error::{Error, Result};
pub use manifest::{grant_list, manifest, risk, route_allowed, targets};
pub use parse::{Limits, Spec, parse};
pub use schema::{check_output, check_schema, json_from_text, json_schema_for, schema_prompt};
pub use template::{check_when, condition, has_template, lookup, refs_in, render};
pub use trigger::trigger_identity;
