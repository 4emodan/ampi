//! Errors of a channel (S16, 19.4).
//!
//! Python's `TelegramError` (`telegram.py:22-27`) carries a method, a description and the HTTP-like error code, and
//! the callers branch on the code (`bot.py:977`, `approvals.py:187, 213, 244, 258`, `permissions.py:295`,
//! `engine.py:163, 171`). The neutral form keeps the branches and drops the number: [`ErrorKind`].

use std::fmt;

/// What a caller does with a failure.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub enum ErrorKind {
    /// "The content or the target was not accepted" (Telegram: 400). **This also covers a target that is gone**, for
    /// example a deleted topic: Telegram answers 400 for both, and the topic fallbacks (`fallback_main`) work on
    /// this kind. A channel must map "target gone" to `Refused`. It is also what makes an HTML message fall back to
    /// plain text (`bot.py:977`).
    Refused,
    /// Refused for good for another reason (other 4xx except 429): retrying does not help (`approvals.py:213`).
    Denied,
    /// Worth trying again later: rate limited (429), a server error (5xx), the network, a reply that was not an
    /// answer, or a failure without a code (`engine.py:170-173`).
    Transient,
    /// Anything else.
    Other,
}

/// A failed call to a channel.
#[derive(Clone, Debug, PartialEq)]
pub struct ChannelError {
    /// How a caller should treat it.
    pub kind: ErrorKind,
    /// The platform method that failed (Telegram: `sendMessage`, `getMe`, `download`).
    pub method: String,
    /// What the platform said. Never holds a secret: a channel removes its token before it builds this.
    pub description: String,
    /// Seconds the platform asked to wait (429 only).
    pub retry_after: Option<f64>,
}

impl ChannelError {
    /// An error without a retry hint.
    #[must_use]
    pub fn new(kind: ErrorKind, method: impl Into<String>, description: impl Into<String>) -> Self {
        Self {
            kind,
            method: method.into(),
            description: description.into(),
            retry_after: None,
        }
    }
}

impl fmt::Display for ChannelError {
    /// `"{method}: {description}"` (`telegram.py:24`). This text reaches the database (`engine.py:175`,
    /// `pipeline.py:189`) and the output of `--check` (`main.py:92`).
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{}: {}", self.method, self.description)
    }
}

impl std::error::Error for ChannelError {}

/// Anything that carries an [`ErrorKind`]; what [`crate::fallback_main`] needs to see.
pub trait HasKind {
    /// The kind of the failure.
    fn kind(&self) -> ErrorKind;
}

impl HasKind for ChannelError {
    fn kind(&self) -> ErrorKind {
        self.kind
    }
}
