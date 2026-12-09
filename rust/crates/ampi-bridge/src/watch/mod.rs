//! The watcher engine's pure parts (stage 2e-B1): a port of `src/assistant_bridge/watch/triggers.py`, the pure
//! helpers of `watch/pipeline.py` and the failure rules of `watch/engine.py`, held to the Python-generated vectors
//! `tests/vectors/watch_{triggers,time,poll,pipeline,failure}.json` (docs/rust/stage2-bridge.md section 23).
//!
//! * [`triggers`]: `poll` of every trigger kind, `_fresh`, `_filter_lines`, `_every`, `_at`, `describe_item`.
//! * [`pydt`]: the little of Python's `datetime` and `timedelta` that `_every` and `_at` use (civil wall-clock
//!   arithmetic, `fromisoformat`, `isoformat(timespec="seconds")`, `int()` of text).
//! * [`helpers`]: `_clip`, `untrusted`, `_unlink`, `_defang`, the two system prompts, `approval_until`.
//! * [`failure`]: `_failure`, `_kept_error`, the retry rule and the constants of `engine.py`.
//!
//! Triggers, state, replies and items are [`pyjson::Value`]s in Python's shape and key order: the state is stored as
//! JSON and carries over from the Python bridge, so what Python would have written is the contract. Where Python
//! raises, the Rust function returns a [`PyError`] with the exception's class name and `str(exception)`; the engine
//! (B2) turns it into the same failure text.

pub mod b64;
pub mod control;
pub mod engine;
pub mod engine_ops;
pub mod failure;
pub mod helpers;
pub mod pipeline;
pub mod pydt;
pub mod social_stub;
pub mod triggers;
pub mod ui;

use std::fmt;
use std::future::Future;
use std::pin::Pin;

use pyjson::Value;

/// A boxed future (the askers are used as trait objects).
pub type BoxFuture<'a, T> = Pin<Box<dyn Future<Output = T> + Send + 'a>>;

/// A Python exception that ended a function: `type(e).__name__` and `str(e)`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PyError {
    /// The class name: `TriggerError`, `KeyError`, `TypeError`, `ValueError`, `OverflowError`, `error` (that is
    /// `re.error`), `ServiceError` (raised by an asker) ...
    pub error_type: String,
    /// `str(exception)`. A lone surrogate in the text is U+FFFD.
    pub message: String,
}

impl PyError {
    /// An exception of the given class.
    pub fn new(error_type: impl Into<String>, message: impl Into<String>) -> Self {
        Self {
            error_type: error_type.into(),
            message: message.into(),
        }
    }

    /// `TriggerError(message)` (`triggers.py:30`): a check that failed on the outside (the reply said so).
    pub fn trigger(message: impl Into<String>) -> Self {
        Self::new("TriggerError", message)
    }

    /// `TypeError(message)`.
    pub fn type_error(message: impl Into<String>) -> Self {
        Self::new("TypeError", message)
    }

    /// `ValueError(message)`.
    pub fn value_error(message: impl Into<String>) -> Self {
        Self::new("ValueError", message)
    }

    /// `OverflowError(message)`.
    pub fn overflow(message: impl Into<String>) -> Self {
        Self::new("OverflowError", message)
    }

    /// `KeyError(key)`: the text is `repr(key)`.
    #[must_use]
    pub fn key_error(key: &str) -> Self {
        Self::new("KeyError", watch_spec::py::repr(key))
    }

    /// Whether this is a `TriggerError` (the engine counts those as "the check failed", other exceptions as
    /// crashes).
    #[must_use]
    pub fn is_trigger_error(&self) -> bool {
        self.error_type == "TriggerError"
    }
}

impl fmt::Display for PyError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.message)
    }
}

impl std::error::Error for PyError {}

impl From<watch_spec::Error> for PyError {
    fn from(e: watch_spec::Error) -> Self {
        match e {
            watch_spec::Error::Spec(m) => Self::new("SpecError", m),
            watch_spec::Error::Crash {
                error_type,
                message,
            } => Self::new(error_type, message),
        }
    }
}

impl From<pytext::PyReError> for PyError {
    /// What `re.compile` or a search raised: `re.error` has `at position N` in its text. A pattern Python accepts and
    /// the translation cannot run (or a search that ran out of its step budget) has no Python equivalent: its
    /// class is `UnsupportedPattern`.
    fn from(e: pytext::PyReError) -> Self {
        match e.python_type() {
            Some(t) => Self::new(
                t,
                match e.position {
                    Some(p) => format!("{} at position {p}", e.message),
                    None => e.message,
                },
            ),
            None => Self::new("UnsupportedPattern", e.to_string()),
        }
    }
}

/// One `ampi-tools` request through the trusted bridge path (`Ask`, `triggers.py:21`): `{"cmd": "run", "ops": [...]}`
/// in, the reply dict out. An error is what the asker raised in Python (`ServiceError`, `TimeoutError` ...).
pub trait Ask: Send + Sync {
    /// Sends `request`, returns the reply.
    fn ask(&self, request: Value) -> BoxFuture<'_, Result<Value, PyError>>;
}

/// One tg-reader request (`AskTg`, `triggers.py:22`).
pub trait AskTg: Send + Sync {
    /// Sends `request`, returns the reply.
    fn ask_tg(&self, request: Value) -> BoxFuture<'_, Result<Value, PyError>>;
}

/// Reads a page's text (`Browse`, `triggers.py:23`): `{"ok": true, "text": ...}` or `{"ok": false, "error": ...}`.
pub trait Browse: Send + Sync {
    /// Reads the page at `url` (the trigger's `url` value as it is).
    fn browse(&self, url: Value) -> BoxFuture<'_, Result<Value, PyError>>;
}
