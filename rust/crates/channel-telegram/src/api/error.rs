//! Errors of the Bot API client (S16 and section 6.4 of the design): a small enum whose `Display` **never** holds the
//! URL or the token. The URL carries the token (`/bot<token>/method`), and hyper's errors print it, so no hyper or
//! `io` error is ever formatted into one of these: a failure is reduced to a fixed word here.
//!
//! Python's `TelegramError` (`telegram.py:22-27`) is `"{method}: {description}"` with `error_code`; a transport
//! failure is `"{method}: network error: {e!r}"`. The tail of the `repr` cannot be reproduced and is not pinned
//! (S10: only the prefix `network error: ` and the absence of the token are).

use std::fmt;

/// Why a request got no usable answer. Each variant is a fixed word; none carries text from the failure.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum NetworkKind {
    /// Could not connect (refused, unreachable, DNS).
    Connect,
    /// The TLS handshake failed or the certificate was not accepted.
    Tls,
    /// No answer in time.
    Timeout,
    /// The connection broke while the request or the reply was in flight.
    Closed,
    /// The reply was not valid HTTP (or too large).
    Protocol,
    /// The reply was not JSON (`resp.json()` raising `ValueError`, `telegram.py:57`).
    NotJson,
}

impl NetworkKind {
    /// The words after `network error: `.
    #[must_use]
    pub const fn text(self) -> &'static str {
        match self {
            Self::Connect => "connection failed",
            Self::Tls => "TLS error",
            Self::Timeout => "timed out",
            Self::Closed => "connection closed",
            Self::Protocol => "bad reply",
            Self::NotJson => "reply was not JSON",
        }
    }
}

/// A failed Bot API call.
#[derive(Clone, Debug, PartialEq)]
pub enum ApiError {
    /// No usable answer (after the retries the call allows): `"{method}: network error: {what}"`.
    Network {
        /// The Bot API method (`sendMessage`, `download`).
        method: String,
        /// What went wrong.
        kind: NetworkKind,
    },
    /// Telegram said `ok: false` (or the download answered another status): `"{method}: {description}"`.
    Api {
        /// The Bot API method.
        method: String,
        /// `error_code`; `None` when the reply had none (and for a download that answered `HTTP <status>`).
        code: Option<i64>,
        /// `description` with the token removed.
        description: String,
        /// `parameters.retry_after` of a 429, in seconds.
        retry_after: Option<f64>,
    },
    /// A local file problem (the `.part` file, the file to upload); Python's `OSError`.
    Io {
        /// The Bot API method.
        method: String,
        /// The operating system's words (no URL, no token).
        what: String,
    },
}

impl ApiError {
    /// The Bot API method that failed.
    #[must_use]
    pub fn method(&self) -> &str {
        match self {
            Self::Network { method, .. } | Self::Api { method, .. } | Self::Io { method, .. } => {
                method
            }
        }
    }

    /// `error_code` if Telegram gave one.
    #[must_use]
    pub fn code(&self) -> Option<i64> {
        match self {
            Self::Api { code, .. } => *code,
            _ => None,
        }
    }
}

impl fmt::Display for ApiError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Self::Network { method, kind } => write!(f, "{method}: network error: {}", kind.text()),
            Self::Api {
                method,
                description,
                ..
            } => write!(f, "{method}: {description}"),
            Self::Io { method, what } => write!(f, "{method}: {what}"),
        }
    }
}

impl std::error::Error for ApiError {}
