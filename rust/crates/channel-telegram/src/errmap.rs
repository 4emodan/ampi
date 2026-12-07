//! The one mapping from a Bot API failure to the neutral [`ChannelError`] (S16, 19.4).
//!
//! Python branches on `TelegramError.error_code` in eight places; each one is a predicate over the kind here, and
//! the test `every_python_branch_is_a_kind_predicate` (in `tests/errmap.rs`) checks all eight over a table of codes:
//!
//! | Python | test on the code | kind |
//! |---|---|---|
//! | `bot.py:977` (HTML refused: plain text), `permissions.py:295`, `engine.py:163` (topic gone) | `== 400` | `Refused` |
//! | `approvals.py:187, 244, 258` | `== 400` (the latter two inside the topic and card fallbacks) | `Refused` |
//! | `approvals.py:213` (permanent: do not retry every 3 s) | `400 <= code < 500 and code != 429` | `Refused` or `Denied` |
//! | `engine.py:171` (a temporary problem) | `code is None or code == 429 or code >= 500` | `Transient` |
//!
//! A reply with no `error_code`, a transport failure and a reply that is not JSON all have `code is None` in
//! Python (`telegram.py:59`), hence `Transient`. A local file error (Python's `OSError`, which `engine.py:171` also
//! calls temporary) is `Other` here: nothing on the send path of the engine reads a file.

use channel::{ChannelError, ErrorKind};

use crate::api::ApiError;

/// The kind for an error code (`None`: no code).
#[must_use]
pub fn kind_of_code(code: Option<i64>) -> ErrorKind {
    match code {
        None => ErrorKind::Transient,
        Some(400) => ErrorKind::Refused,
        Some(429) => ErrorKind::Transient,
        Some(c) if (400..500).contains(&c) => ErrorKind::Denied,
        Some(c) if c >= 500 => ErrorKind::Transient,
        Some(_) => ErrorKind::Other,
    }
}

/// Maps a client error. `Display` of the result is `"{method}: {description}"`, the same text as the error's own.
#[must_use]
pub fn map(e: &ApiError) -> ChannelError {
    match e {
        ApiError::Network { method, kind } => ChannelError {
            kind: ErrorKind::Transient,
            method: method.clone(),
            description: format!("network error: {}", kind.text()),
            retry_after: None,
        },
        ApiError::Api {
            method,
            code,
            description,
            retry_after,
        } => ChannelError {
            kind: kind_of_code(*code),
            method: method.clone(),
            description: description.clone(),
            retry_after: *retry_after,
        },
        ApiError::Io { method, what } => ChannelError {
            kind: ErrorKind::Other,
            method: method.clone(),
            description: what.clone(),
            retry_after: None,
        },
    }
}

impl From<ApiError> for ChannelError {
    fn from(e: ApiError) -> Self {
        map(&e)
    }
}
