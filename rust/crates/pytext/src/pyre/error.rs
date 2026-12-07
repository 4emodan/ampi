//! The error type of the `re` translation.

use std::fmt;

/// Why a pattern or a match failed.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ErrorKind {
    /// Python's `re.compile` refuses the pattern too (`re.error`).
    Syntax,
    /// Python raises `OverflowError` (a repeat count of 4294967295 or more: `x{4294967295}`).
    Overflow,
    /// Python raises `ValueError` (`re.compile("a", re.L)`, `(?a)(?u)`, a repeat count of over 4300 digits).
    Value,
    /// Python raises `IndexError` (`sub` with a template that names a group the pattern lacks: `\g<x>`).
    Index,
    /// Python accepts the pattern, this translation cannot reproduce it, so it refuses rather than guess (the
    /// list is [`super::KNOWN_DIFFERENCES`]).
    Unsupported,
    /// The pattern is valid and translated, but the regex engine refused it (for example it is too large).
    Engine,
    /// `fancy-regex` gave up: the backtracking limit was reached (Python would run on, perhaps for long).
    BacktrackLimit,
    /// `sub`, `finditer` or `split` on a pattern that can match the empty string; the empty-match rules of
    /// Python 3.7+ (`must_advance`) are not reproduced.
    EmptyMatch,
}

impl ErrorKind {
    /// The Python exception that `re.compile` (or `sub`) raises for this kind of failure, when there is one:
    /// `"error"` (that is `re.error`), `"OverflowError"`, `"ValueError"` or `"IndexError"`. `None` for the kinds
    /// where Python raises nothing (it accepts the pattern, or it runs on).
    #[must_use]
    pub fn python_type(self) -> Option<&'static str> {
        match self {
            ErrorKind::Syntax => Some("error"),
            ErrorKind::Overflow => Some("OverflowError"),
            ErrorKind::Value => Some("ValueError"),
            ErrorKind::Index => Some("IndexError"),
            ErrorKind::Unsupported
            | ErrorKind::Engine
            | ErrorKind::BacktrackLimit
            | ErrorKind::EmptyMatch => None,
        }
    }
}

/// An error from compiling or running a [`super::PyRegex`].
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PyReError {
    /// What kind of failure.
    pub kind: ErrorKind,
    /// A message in the style of Python's `re.error`.
    pub message: String,
    /// Index (in code points) into the pattern, when known.
    pub position: Option<usize>,
}

impl PyReError {
    pub(crate) fn new(kind: ErrorKind, message: impl Into<String>) -> Self {
        Self {
            kind,
            message: message.into(),
            position: None,
        }
    }

    pub(crate) fn at(mut self, position: usize) -> Self {
        self.position = Some(position);
        self
    }

    /// The Python exception type that `re.compile` raises (see [`ErrorKind::python_type`]).
    #[must_use]
    pub fn python_type(&self) -> Option<&'static str> {
        self.kind.python_type()
    }
}

impl fmt::Display for PyReError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self.position {
            Some(p) => write!(f, "{} at position {p} ({:?})", self.message, self.kind),
            None => write!(f, "{} ({:?})", self.message, self.kind),
        }
    }
}

impl std::error::Error for PyReError {}
