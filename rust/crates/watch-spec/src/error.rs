//! The ways a function of `watch_spec.py` ends without a value.

use std::fmt;

/// An exception of the Python code.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Error {
    /// A `SpecError`: the spec, snapshot or answer is invalid; the text says what to fix (the exact Python text).
    Spec(String),
    /// A Python exception that is not a `SpecError` (a `KeyError` or `TypeError` on malformed input that the
    /// Python code does not guard against): the class name and `str(exception)`. Rust returns it as a value
    /// instead of crashing, so a caller decides. `parse` returns one for what `tomllib.loads` raises and
    /// `parse` does not catch (a `RecursionError` for a document nested past Python's limit, a `ValueError` for
    /// a decimal integer of more than 4300 digits) and for a `TypeError` that Python raises on a TOML datetime
    /// that reaches `json.dumps` (`Object of type datetime is not JSON serializable`).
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

    /// What Python raises when `json.dumps` (or `str` of a list or dict) fails: a `TypeError` for an object that
    /// is not JSON (a TOML datetime), else a `ValueError` (an integer of more than 4300 digits, NaN ...).
    #[must_use]
    pub fn from_dump(e: &pyjson::DumpError) -> Self {
        let class = match e {
            pyjson::DumpError::NotSerializable(_) => "TypeError",
            _ => "ValueError",
        };
        Self::crash(class, e.to_string())
    }

    /// `KeyError(key)`: the text is `repr(key)`.
    pub fn key_error(repr_of_key: impl Into<String>) -> Self {
        Self::crash("KeyError", repr_of_key)
    }

    /// `str(exception)`.
    #[must_use]
    pub fn message(&self) -> &str {
        match self {
            Error::Spec(m) => m,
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
