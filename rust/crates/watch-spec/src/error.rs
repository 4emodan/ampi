//! The ways a function of `watch_spec.py` ends without a value.

use std::fmt;

/// An exception of the Python code.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Error {
    /// A `SpecError`: the spec, snapshot or answer is invalid; the text says what to fix (the exact Python text).
    Spec(String),
    /// What `parse` makes of a `tomllib.TOMLDecodeError`: `SpecError("watcher.toml: <tomllib's message>")`.
    ///
    /// The `toml` crate's wording is not tomllib's (`Invalid statement (at line 1, column 1)`), so this text is
    /// the crate's message after the same `watcher.toml: ` prefix. A caller that only refuses the document is
    /// unaffected; a caller that shows the text to a person shows a different sentence. See the crate docs.
    Toml(String),
    /// A Python exception that is not a `SpecError` (a `KeyError` or `TypeError` on malformed input that the
    /// Python code does not guard against): the class name and `str(exception)`. Rust returns it as a value
    /// instead of crashing, so a caller decides; none of these can come out of `parse` of a well-formed document
    /// except the `TypeError` of an unhashable trigger type.
    Crash {
        /// `type(exception).__name__`.
        error_type: &'static str,
        /// `str(exception)`.
        message: String,
    },
}

impl Error {
    /// A `SpecError`.
    pub fn spec(message: impl Into<String>) -> Self {
        Error::Spec(message.into())
    }

    /// A non-`SpecError` exception.
    pub fn crash(error_type: &'static str, message: impl Into<String>) -> Self {
        Error::Crash {
            error_type,
            message: message.into(),
        }
    }

    /// `KeyError(key)`: the text is `repr(key)`.
    pub fn key_error(repr_of_key: impl Into<String>) -> Self {
        Self::crash("KeyError", repr_of_key)
    }

    /// `str(exception)`.
    #[must_use]
    pub fn message(&self) -> &str {
        match self {
            Error::Spec(m) | Error::Toml(m) => m,
            Error::Crash { message, .. } => message,
        }
    }

    /// The Python class name of a non-`SpecError` exception; `None` for a refusal (`SpecError`).
    #[must_use]
    pub fn error_type(&self) -> Option<&'static str> {
        match self {
            Error::Crash { error_type, .. } => Some(error_type),
            _ => None,
        }
    }

    /// Whether Python would have raised `SpecError`.
    #[must_use]
    pub fn is_refusal(&self) -> bool {
        !matches!(self, Error::Crash { .. })
    }
}

impl fmt::Display for Error {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.message())
    }
}

impl std::error::Error for Error {}

/// `Result` with this crate's [`Error`].
pub type Result<T> = std::result::Result<T, Error>;
