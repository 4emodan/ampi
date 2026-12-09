//! What `tomllib.loads` raises.

use std::fmt;

/// An exception of `tomllib.loads`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum LoadError {
    /// `tomllib.TOMLDecodeError`: the document is not TOML. The text is `str(error)`:
    /// `<message> (at line L, column C)` or `<message> (at end of document)`, positions in code points.
    Decode(String),
    /// Any other exception that comes out of `loads` (the parser does not catch it): a `RecursionError` for a
    /// document nested too deep, a `ValueError` for a decimal integer of more than 4300 digits (`int(text, 0)`).
    Python {
        /// `type(exception).__name__`.
        error_type: &'static str,
        /// `str(exception)`.
        message: String,
    },
}

impl LoadError {
    /// `str(exception)`.
    #[must_use]
    pub fn message(&self) -> &str {
        match self {
            LoadError::Decode(m) => m,
            LoadError::Python { message, .. } => message,
        }
    }

    /// The Python class name of the exception.
    #[must_use]
    pub fn error_type(&self) -> &'static str {
        match self {
            LoadError::Decode(_) => "TOMLDecodeError",
            LoadError::Python { error_type, .. } => error_type,
        }
    }

    /// Whether Python raises `tomllib.TOMLDecodeError` (the one exception `watch_spec.parse` catches).
    #[must_use]
    pub fn is_decode(&self) -> bool {
        matches!(self, LoadError::Decode(_))
    }

    pub(crate) fn recursion() -> Self {
        LoadError::Python {
            error_type: "RecursionError",
            message: "maximum recursion depth exceeded".to_owned(),
        }
    }
}

impl fmt::Display for LoadError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(self.message())
    }
}

impl std::error::Error for LoadError {}

/// Result of a parser function.
pub(crate) type Res<T> = Result<T, LoadError>;
