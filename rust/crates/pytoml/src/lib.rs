//! Python 3.12.3's `tomllib.loads` for Ampi's Rust port (stage 2a; design `docs/rust/stage2-bridge.md`, 7.3 and 18).
//!
//! A port, function by function, of CPython 3.12's `Lib/tomllib/_parser.py`, `_re.py` and `_types.py`. `tomllib`
//! was derived from [`tomli`](https://github.com/hukkin/tomli) by Taneli Hukkinen (MIT licence,
//! SPDX-FileCopyrightText 2021 Taneli Hukkinen; licensed to the PSF under a Contributor Agreement). The grammar
//! is the one `tomllib` has (TOML 1.0, with its decisions), not that of the `toml` crate (TOML 1.1 and other
//! messages), so that
//!
//! * the same documents are accepted and refused,
//! * a refusal has the same text and the same `(at line L, column C)` position (code points, `end of document`
//!   past the last character),
//! * integers are exact (`0x` / `0o` / `0b` of any size, decimal up to the 4300 digits `int(text, 0)` allows),
//! * floats are what `float()` reads (`inf`, `nan`, `-0.0`, underscores),
//! * tables keep insertion order, and the "cannot overwrite a value", "cannot declare ... twice", "cannot
//!   redefine namespace" and "cannot mutate immutable namespace" rules are `tomllib`'s.
//!
//! [`loads`] returns [`Value`]s typed as Python's objects (a date, time or datetime is a [`Datetime`]); call
//! [`Value::to_json`] to get a [`pyjson::Value`].
//!
//! `tomllib` is recursive, and a document nested deeper than Python's recursion limit ends in a
//! `RecursionError`, which is [`LoadError::Python`] here; the parser counts the Python frames each construct
//! takes (`RECURSION_LIMIT`, 1000 frames), so the same documents fail and the Rust stack stays small. Input is linear
//! except for `0x`/`0o`/`0b` literals, which are converted to decimal digits with Karatsuba multiplication
//! (subquadratic, tens of milliseconds for 256 KB in release).
//!
//! `parse_float` is not offered: the default (`float`) is the only one Ampi uses.

mod bignum;
mod datetime;
mod error;
mod flags;
mod nest;
mod numbers;
mod parser;
mod pyrepr;
mod strings;
mod structure;
mod value;
mod values;

pub use datetime::{Date, Datetime, Time};
pub use error::LoadError;
pub use parser::RECURSION_LIMIT;
pub use value::{Table, Value};

/// `tomllib.loads(text)` called from a function that the interpreter's first frame (`<module>`) called: one
/// Python frame is below `loads` ([`loads_at`] with 1).
///
/// # Errors
/// [`LoadError::Decode`] where `tomllib` raises `TOMLDecodeError` (the text is `str(error)`);
/// [`LoadError::Python`] for the other exceptions that come out of it.
pub fn loads(text: &str) -> Result<Table, LoadError> {
    loads_at(text, 1)
}

/// `tomllib.loads(text)` called with `caller_frames` Python frames on the stack (`1` is a call from module
/// level): the number matters only to a document nested near the recursion limit.
///
/// # Errors
/// As [`loads`].
pub fn loads_at(text: &str, caller_frames: usize) -> Result<Table, LoadError> {
    // The spec allows converting "\r\n" to "\n", even in string literals.
    let mut src: Vec<char> = Vec::with_capacity(text.len());
    let mut chars = text.chars().peekable();
    while let Some(c) = chars.next() {
        if c == '\r' && chars.peek() == Some(&'\n') {
            continue;
        }
        src.push(c);
    }
    let mut parser = parser::Parser::new(src, caller_frames);
    parser.parse_document()?;
    Ok(parser.into_root())
}
