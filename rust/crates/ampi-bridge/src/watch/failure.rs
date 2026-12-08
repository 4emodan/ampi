//! What the engine decides of a failed run, and its constants: port of `engine.py` `_failure`, `_kept_error`, the
//! retry rule of `_finish`, `TRANSIENT`, `REFUSED`, `RETRY_DELAYS` and the counters.
//!
//! The rules themselves live in `watch-spec` (`retry.rs`, mirrored there for the approval text); these wrappers take
//! the values the way the Python functions are called (an error may be a str, `None` or, by a bug, anything).

use pyjson::Value;
use watch_spec::py;
use watch_spec::retry;

use super::PyError;

pub use watch_spec::retry::{FAILS_BEFORE_FAILING, Failure, REFUSED, RETRY_DELAYS, TRANSIENT};

/// `TRIGGER_FAILS_BEFORE_NOTICE` (`engine.py:37`): failed checks in a row before the owner is told.
pub const TRIGGER_FAILS_BEFORE_NOTICE: u32 = 3;
/// `SOCIAL_FAILS` (`engine.py:47`): a social watcher's failed runs in a row, waiting ones included.
pub const SOCIAL_FAILS: u32 = 40;
/// `SYNC_EVERY` (`engine.py:35`): seconds between syncs with the keeper.
pub const SYNC_EVERY: u32 = 60;
/// `PARKED_EVERY` (`engine.py:36`): seconds between looks at parked runs.
pub const PARKED_EVERY: u32 = 20;
/// `RUNS_KEEP_DAYS` (`engine.py:51`).
pub const RUNS_KEEP_DAYS: u32 = 60;
/// `BUILDS_PER_DAY` (`engine.py:52`).
pub const BUILDS_PER_DAY: u32 = 10;
/// `TESTS_PER_DAY` (`engine.py:53`).
pub const TESTS_PER_DAY: u32 = 30;

/// The `TypeError` of `re.match(pattern, x)` for an `x` that is no str.
fn not_text(v: &Value) -> PyError {
    PyError::type_error(format!(
        "expected string or bytes-like object, got '{}'",
        v.type_name()
    ))
}

/// `WatchEngine._failure(error)` (`engine.py:133`): which step failed and whether it counts as a failure of the
/// outside (`transient: true`) or of the content itself. The whole run taking too long has no step prefix.
///
/// # Errors
/// `TypeError` for an `error` that is no str.
pub fn failure(error: &Value) -> Result<Failure, PyError> {
    let Value::Str(text) = error else {
        return Err(not_text(error));
    };
    Ok(retry::failure(&py::searchable(text))?)
}

/// `WatchEngine._kept_error(w, error)` (`engine.py:125`): an error as it may be stored or shown: the text of a step
/// that read Instagram/Threads can quote messages, so only the step is kept. `social` is `w.spec.social`.
///
/// # Errors
/// `TypeError` for a social watcher's truthy `error` that is no str.
pub fn kept_error(social: bool, error: &Value) -> Result<Value, PyError> {
    if !py::truthy(error) || !social {
        return Ok(error.clone());
    }
    let Value::Str(text) = error else {
        return Err(not_text(error));
    };
    let hay = py::searchable(text);
    match retry::kept_error(true, Some(&hay))? {
        Some(kept) if kept != *hay => Ok(Value::str(&kept)),
        _ => Ok(error.clone()),
    }
}

/// The retry rule of `WatchEngine._finish` (`engine.py:494`): `st.actions == 0 and error and
/// TRANSIENT.search(error)`.
///
/// # Errors
/// `TypeError` for a truthy `error` that is no str.
pub fn should_retry(actions: i64, error: &Value) -> Result<bool, PyError> {
    if actions != 0 || !py::truthy(error) {
        return Ok(false);
    }
    let Value::Str(text) = error else {
        return Err(not_text(error));
    };
    Ok(TRANSIENT.is_search_py(text)?)
}
