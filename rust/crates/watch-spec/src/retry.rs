//! The retry rules of the engine (`src/assistant_bridge/watch/engine.py:32-40, 125-143, 492-499`), mirrored
//! because a watcher's run counts as failed or retried by the words of its error text.

use crate::error::Result;
use crate::pat::Pat;

/// Seconds to wait before retry number 1, 2, 3 (`RETRY_DELAYS`).
pub const RETRY_DELAYS: [u32; 3] = [60, 300, 1800];
/// Failed runs in a row before the watcher is marked failing (`FAILS_BEFORE_FAILING`).
pub const FAILS_BEFORE_FAILING: u32 = 5;

/// `engine.TRANSIENT` (`re.I`, so flags 2 | UNICODE 32 = 34).
pub static TRANSIENT: Pat = Pat::with_flags(
    r"usage limit|rate limit|overloaded|not reachable|timed? ?out|temporar|try again|network|connection|\b(?:HTTP|status)\s*5\d\d\b",
    2,
);

/// `engine.REFUSED` (`re.I`).
pub static REFUSED: Pat = Pat::with_flags(
    r"usage policy|content[ -](?:filter|polic)|violat\w* (?:our|the|\w+'s) [\w ]*polic|stop_reason\W{0,4}refusal|\b(?:model|claude) (?:refused|declined)\b",
    2,
);

/// What the engine decides of a failed run's error text (`_failure`).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Failure {
    /// The step that failed, `""` when the whole run did (took too long).
    pub step: String,
    /// The failure is not about the content itself, so it never counts against the messages.
    pub transient: bool,
}

/// `_failure(error)` (`engine.py:133`).
///
/// # Errors
/// A regex engine error: a pattern of the fixed table fails to build (cannot happen), or a search runs out of the
/// engine's backtracking budget (it grows with the text; a megabyte of text is inside it, see `tests/limits.rs`).
pub fn failure(error: &str) -> Result<Failure> {
    let m = STEP_FAILED.match_(error)?;
    let Some(m) = m else {
        return Ok(Failure {
            step: String::new(),
            transient: true,
        });
    };
    let step = m.group(1).unwrap_or("").to_owned();
    let text = m.group(2).unwrap_or("");
    let transient = if text.starts_with("the AI call failed:") {
        !REFUSED.is_search(text)?
    } else {
        !text.starts_with("the AI's answer") && TRANSIENT.is_search(text)?
    };
    Ok(Failure { step, transient })
}

/// `re.match(r"step ([a-z][a-z0-9_]*): (.*)", error, re.S)`.
static STEP_FAILED: Pat = Pat::with_flags(r"step ([a-z][a-z0-9_]*): (.*)", 16);
/// `re.match(r"step ([a-z][a-z0-9_]*):", error)`.
static STEP_PREFIX: Pat = Pat::new(r"step ([a-z][a-z0-9_]*):");

/// `_kept_error(w, error)` (`engine.py:125`): an error as it may be stored or shown; the text of a step that read
/// Instagram/Threads can quote messages.
///
/// # Errors
/// A regex engine error: a pattern of the fixed table fails to build (cannot happen), or a search runs out of the
/// engine's backtracking budget (it grows with the text; a megabyte of text is inside it, see `tests/limits.rs`).
pub fn kept_error(social: bool, error: Option<&str>) -> Result<Option<String>> {
    let Some(error) = error.filter(|e| !e.is_empty()) else {
        return Ok(error.map(str::to_owned));
    };
    if !social {
        return Ok(Some(error.to_owned()));
    }
    Ok(Some(match STEP_PREFIX.match_(error)? {
        Some(m) => format!(
            "step {} failed (details aren't kept for a watcher that reads Instagram/Threads)",
            m.group(1).unwrap_or("")
        ),
        None => error.to_owned(),
    }))
}

/// The retry decision of `WatchEngine._finish` (`engine.py:494-499`), without the social clause.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Retry {
    /// Run again after this many seconds.
    After(u32),
    /// Eligible, but the retries are used up.
    Exhausted,
    /// Not eligible (not a failed run, no row, it acted, or not a transient error).
    NotEligible,
}

/// `status == "failed" and row is not None and st.actions == 0 and error and TRANSIENT.search(error)`, then
/// `attempts < len(RETRY_DELAYS)`. A run that acted (`actions > 0`, which includes a failed agent step that may
/// have acted) is never retried. `attempts` is `row.get("attempts", 0)`: a count that starts at 0 and only goes up
/// (hence `u32`; Python would index `RETRY_DELAYS[-1]` for a negative one, which no row ever holds).
///
/// # Errors
/// A regex engine error: a pattern of the fixed table fails to build (cannot happen), or a search runs out of the
/// engine's backtracking budget (it grows with the text; a megabyte of text is inside it, see `tests/limits.rs`).
pub fn retry_decision(
    status: &str,
    has_row: bool,
    actions: i64,
    error: Option<&str>,
    attempts: u32,
) -> Result<Retry> {
    let eligible = status == "failed"
        && has_row
        && actions == 0
        && match error {
            Some(e) if !e.is_empty() => TRANSIENT.is_search(e)?,
            _ => false,
        };
    if !eligible {
        return Ok(Retry::NotEligible);
    }
    Ok(match RETRY_DELAYS.get(attempts as usize) {
        Some(secs) => Retry::After(*secs),
        None => Retry::Exhausted,
    })
}
