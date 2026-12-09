//! A Python `re` pattern, compiled once on first use, with the method Python's code calls.
//!
//! Every pattern of `watch_spec.py` and of the engine rules goes through `pytext::PyRegex` (never `regex`
//! directly, never `char::is_*`): the source text is Python's own, flags are Python's integer values.

use std::sync::OnceLock;

use pyjson::PyStr;
use pytext::{Flags, PyMatch, PyReError, PyRegex};

use crate::error::{Error, Result};
use crate::py::searchable;

/// A pattern as Python source text, compiled on first use.
pub struct Pat {
    src: &'static str,
    bits: u32,
    cell: OnceLock<std::result::Result<PyRegex, PyReError>>,
}

fn crash(e: &PyReError) -> Error {
    Error::crash("re.error", e.to_string())
}

impl Pat {
    /// `re.compile(src)`.
    #[must_use]
    pub const fn new(src: &'static str) -> Self {
        Self::with_flags(src, 0)
    }

    /// `re.compile(src, flags)` with the integer value of the flags (`re.I | re.S` is 18).
    #[must_use]
    pub const fn with_flags(src: &'static str, bits: u32) -> Self {
        Self {
            src,
            bits,
            cell: OnceLock::new(),
        }
    }

    /// The pattern text, as `re.compile(...).pattern`.
    #[must_use]
    pub fn source(&self) -> &'static str {
        self.src
    }

    /// The flags as the integer `re.compile(...).flags` has (`re.UNICODE` 32 is always set for a str pattern).
    #[must_use]
    pub fn flag_bits(&self) -> u32 {
        self.bits | 32
    }

    /// The compiled pattern.
    ///
    /// # Errors
    /// The pattern is refused by the translation (a bug in the table of patterns, caught by the tests).
    pub fn regex(&self) -> Result<&PyRegex> {
        self.cell
            .get_or_init(|| PyRegex::from_flag_bits(self.src, self.bits))
            .as_ref()
            .map_err(crash)
    }

    /// `pattern.fullmatch(text)`.
    ///
    /// # Errors
    /// See [`Pat::regex`].
    pub fn full<'t>(&self, text: &'t str) -> Result<Option<PyMatch<'t>>> {
        self.regex()?.fullmatch(text).map_err(|e| crash(&e))
    }

    /// `pattern.search(text)`.
    ///
    /// # Errors
    /// See [`Pat::regex`].
    pub fn search<'t>(&self, text: &'t str) -> Result<Option<PyMatch<'t>>> {
        self.regex()?.search(text).map_err(|e| crash(&e))
    }

    /// `pattern.match(text)`.
    ///
    /// # Errors
    /// See [`Pat::regex`].
    pub fn match_<'t>(&self, text: &'t str) -> Result<Option<PyMatch<'t>>> {
        self.regex()?.match_(text).map_err(|e| crash(&e))
    }

    /// `pattern.finditer(text)`, collected.
    ///
    /// # Errors
    /// See [`Pat::regex`].
    pub fn finditer<'t>(&self, text: &'t str) -> Result<Vec<PyMatch<'t>>> {
        self.regex()?.finditer(text).map_err(|e| crash(&e))
    }

    /// `pattern.fullmatch(text) is not None`.
    ///
    /// # Errors
    /// See [`Pat::regex`].
    pub fn is_full(&self, text: &str) -> Result<bool> {
        Ok(self.full(text)?.is_some())
    }

    /// `pattern.search(text) is not None`.
    ///
    /// # Errors
    /// See [`Pat::regex`].
    pub fn is_search(&self, text: &str) -> Result<bool> {
        Ok(self.search(text)?.is_some())
    }

    /// `pattern.fullmatch(text) is not None` for a str that may hold a lone surrogate.
    ///
    /// # Errors
    /// See [`Pat::regex`].
    pub fn is_full_py(&self, text: &PyStr) -> Result<bool> {
        self.is_full(&searchable(text))
    }

    /// `pattern.search(text) is not None` for a str that may hold a lone surrogate.
    ///
    /// # Errors
    /// See [`Pat::regex`].
    pub fn is_search_py(&self, text: &PyStr) -> Result<bool> {
        self.is_search(&searchable(text))
    }
}

/// `re.compile(pattern)` of text from a watcher (the `ignore` list): `Ok(())` when Python accepts it too.
///
/// # Errors
/// The text of Python's `re.error` (`message` and, when known, ` at position N`) as `Err(Ok(text))`; a pattern
/// that Python accepts but that cannot be translated is `Err(Err(text))`.
pub fn compile_check(pattern: &str) -> std::result::Result<(), CompileFailure> {
    match PyRegex::new(pattern, Flags::NONE) {
        Ok(_) => Ok(()),
        Err(e) => match e.kind {
            pytext::ErrorKind::Syntax => Err(CompileFailure::Python(match e.position {
                Some(p) => format!("{} at position {p}", e.message),
                None => e.message,
            })),
            _ => Err(CompileFailure::Unsupported(e.to_string())),
        },
    }
}

/// Why [`compile_check`] failed.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum CompileFailure {
    /// Python's `re.compile` refuses it too: `str(re.error)`.
    Python(String),
    /// Python would accept it; this program cannot run it faithfully, so it refuses the watcher.
    Unsupported(String),
}
