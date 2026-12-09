//! Python 3.12.3's `json` module for Ampi's Rust port (stage 2a; design `docs/rust/stage2-bridge.md`, S13 b).
//!
//! Only what reaches watcher rendering and the database text columns: [`loads`] (what `json.loads` accepts and
//! says), [`dumps`] (`json.dumps` byte for byte: `, ` and `: `, `ensure_ascii`, `sort_keys`, float `repr`), the
//! value type with exact integers and insertion-ordered dicts ([`Value`]), a string type that can hold lone
//! surrogates ([`PyStr`]) and the float text of f-strings ([`float::repr`], [`float::format_g`]).
//! `serde_json` stays for Telegram and tools-socket envelopes; it cannot do any of this (it turns a big integer
//! into a lossy float, refuses lone surrogates and has its own float text).
//!
//! [`Dict`] is `indexmap::IndexMap` on purpose, and is part of the public API: Python dicts keep insertion order
//! and so does the map, and callers use its methods (`insert`, `get`, `iter`, `shift_remove`, ...) directly. It is
//! not wrapped, so the `indexmap` version of this crate is the one callers see.

mod dumps;
mod error;
pub mod float;
mod loads;
mod pystr;
mod value;

pub use dumps::{DumpOptions, dumps, dumps_py};
pub use error::{DumpError, LoadError, LoadErrorKind};
pub use loads::{MAX_DEPTH, loads};
pub use pystr::{CodePoints, PyStr};
pub use value::{Dict, Foreign, MAX_INT_DIGITS, PyInt, Value};

/// `watch_spec._as_text` (`src/ampi_tools/watch_spec.py:435`): what a `{{ref}}` inserts for a value.
/// `None` is empty, a str is itself, a bool is `yes` / `no`, an int is `str(int)`, a float is `f"{v:g}"`, and a
/// list or dict is `json.dumps(v, ensure_ascii=False)`.
///
/// # Errors
/// [`DumpError::IntDigits`] for an int of more than 4300 digits (`str(int)` raises in Python), and the errors of
/// [`dumps_py`].
pub fn as_text(v: &Value) -> Result<PyStr, DumpError> {
    Ok(match v {
        Value::Null => PyStr::new(),
        Value::Str(s) => s.clone(),
        Value::Bool(b) => PyStr::from(if *b { "yes" } else { "no" }),
        Value::Int(n) => {
            if n.digits().len() > MAX_INT_DIGITS {
                return Err(DumpError::IntDigits);
            }
            PyStr::from(n.to_string())
        }
        Value::Float(f) => PyStr::from(float::format_g(*f)),
        // (a datetime is not JSON serializable: `NotSerializable`, Python's TypeError)
        Value::List(_) | Value::Dict(_) | Value::Foreign(_) => {
            dumps_py(v, &DumpOptions::no_ascii())?
        }
    })
}

/// `f"{v:g}"` of an int (`format(int, "g")` converts to a float first); `None` where Python raises
/// `OverflowError` (the int does not fit a float).
#[must_use]
pub fn format_g_int(n: &PyInt) -> Option<String> {
    n.to_f64().map(float::format_g)
}
