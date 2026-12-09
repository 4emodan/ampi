//! Python 3.12.3 text semantics for Ampi's Rust port (stage 2a; design `docs/rust/stage2-bridge.md`, S5).
//!
//! * [`tables`], [`chars`]: Unicode 15.0.0 tables generated from `tests/vectors/py_unicode_tables.json` at build time,
//!   and the per-character predicates built on them (`\w`, `\s`, `\d`, `isspace`, `isalnum`, categories ...).
//! * [`strs`]: `strip`, `split`, `splitlines`, `lower`, the `str.is*` family, `permissions.visible`.
//! * [`case`]: Python's simple case mapping and the extra `re.I` equivalences.
//! * [`pyre`]: [`PyRegex`], a Python `re` pattern translated for the `regex` / `fancy-regex` crates.
//!
//! Nothing here uses `char::is_alphanumeric`, `char::is_whitespace`, `char::to_lowercase` (but for the case mapping,
//! documented at [`strs::lower`] and [`case::simple_lower`]) or the Unicode classes of the regex crates for
//! Python semantics: Rust's standard library has Unicode 16.0 and Python 3.12 has 15.0.

pub mod case;
pub mod chars;
pub mod pyre;
pub mod strs;
pub mod tables;
pub mod utf8;

pub use chars::Category;
pub use pyre::{ErrorKind, Flags, PyMatch, PyReError, PyRegex};
