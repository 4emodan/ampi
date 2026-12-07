//! What a store call can fail with. Python lets `sqlite3.Error`, `OSError` and `ValueError` out of the store methods
//! and the bot crashes or logs; the Rust methods return these instead.

use std::fmt;

/// A failed store call.
#[derive(Debug)]
pub enum StoreError {
    /// SQLite said no (`sqlite3.Error`).
    Sqlite(rusqlite::Error),
    /// The directory of the database could not be made (`OSError`).
    Io(std::io::Error),
    /// A JSON column holds text that `json.loads` refuses (`ValueError`), or a value that `json.dumps` refuses.
    Json(String),
    /// No random bytes (`os.urandom`).
    Random(String),
    /// A timestamp that does not fit (`OverflowError`).
    Time,
}

impl fmt::Display for StoreError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Sqlite(e) => write!(f, "{e}"),
            Self::Io(e) => write!(f, "{e}"),
            Self::Json(m) => write!(f, "{m}"),
            Self::Random(m) => write!(f, "no random bytes: {m}"),
            Self::Time => f.write_str("date value out of range"),
        }
    }
}

impl std::error::Error for StoreError {}

impl From<rusqlite::Error> for StoreError {
    fn from(e: rusqlite::Error) -> Self {
        Self::Sqlite(e)
    }
}

impl From<std::io::Error> for StoreError {
    fn from(e: std::io::Error) -> Self {
        Self::Io(e)
    }
}

impl From<pyjson::LoadError> for StoreError {
    fn from(e: pyjson::LoadError) -> Self {
        Self::Json(e.to_string())
    }
}

impl From<pyjson::DumpError> for StoreError {
    fn from(e: pyjson::DumpError) -> Self {
        Self::Json(format!("{e:?}"))
    }
}
