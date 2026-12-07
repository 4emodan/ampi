//! Errors of `loads` and `dumps`.

use std::fmt;

/// What went wrong in `loads`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum LoadErrorKind {
    /// A `json.JSONDecodeError`: the text is not JSON (message, line, column and char position as Python's).
    Decode,
    /// Python raises `RecursionError`: the nesting is deeper than [`crate::MAX_DEPTH`].
    Recursion,
    /// Python raises `ValueError`: an integer of more than 4300 digits.
    IntDigits,
}

/// An error from [`crate::loads`]. For [`LoadErrorKind::Decode`] the `Display` text is exactly
/// `str(JSONDecodeError)`: `Expecting value: line 1 column 1 (char 0)`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct LoadError {
    /// The kind.
    pub kind: LoadErrorKind,
    /// `JSONDecodeError.msg` (or the text of the other exception).
    pub msg: String,
    /// `JSONDecodeError.pos`, a code point index (0 for the other kinds).
    pub pos: usize,
    /// `JSONDecodeError.lineno` (1-based).
    pub lineno: usize,
    /// `JSONDecodeError.colno` (1-based).
    pub colno: usize,
}

impl fmt::Display for LoadError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self.kind {
            LoadErrorKind::Decode => {
                write!(
                    f,
                    "{}: line {} column {} (char {})",
                    self.msg, self.lineno, self.colno, self.pos
                )
            }
            _ => f.write_str(&self.msg),
        }
    }
}

impl std::error::Error for LoadError {}

/// What went wrong in `dumps`.
#[derive(Debug, Clone, PartialEq)]
pub enum DumpError {
    /// `allow_nan` is off and a float is NaN or infinite (`ValueError`), without the value. No longer produced:
    /// [`DumpError::NonFiniteFloat`] carries the value Python's message ends with. Kept so existing matches build.
    OutOfRangeFloat,
    /// `allow_nan` is off and this float is NaN or infinite (`ValueError`; the message ends with its `repr`).
    NonFiniteFloat(f64),
    /// An integer of more than 4300 digits (`ValueError`, `str(int)` refuses it).
    IntDigits,
    /// The output holds a lone surrogate (`ensure_ascii` off) and was asked for as a Rust `String`: Python would
    /// build the text but could not encode it as UTF-8. Use [`crate::dumps_py`] to get the `PyStr`.
    LoneSurrogate,
    /// Nesting deeper than [`crate::MAX_DEPTH`] (Python raises `RecursionError`).
    Recursion,
    /// `TypeError: Object of type <name> is not JSON serializable` (a [`crate::Value::Foreign`]: `datetime`,
    /// `date` or `time`).
    NotSerializable(&'static str),
}

impl fmt::Display for DumpError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            DumpError::OutOfRangeFloat => f.write_str("Out of range float values are not JSON compliant"),
            DumpError::NonFiniteFloat(x) => write!(
                f,
                "Out of range float values are not JSON compliant: {}",
                crate::float::repr(*x)
            ),
            DumpError::IntDigits => f.write_str(
                "Exceeds the limit (4300 digits) for integer string conversion; use sys.set_int_max_str_digits() to increase the limit",
            ),
            DumpError::LoneSurrogate => f.write_str("the text holds a lone surrogate and cannot be UTF-8"),
            DumpError::Recursion => f.write_str("maximum recursion depth exceeded while encoding a JSON object"),
            DumpError::NotSerializable(name) => {
                write!(f, "Object of type {name} is not JSON serializable")
            }
        }
    }
}

impl std::error::Error for DumpError {}
