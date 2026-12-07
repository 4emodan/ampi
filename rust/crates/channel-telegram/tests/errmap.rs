//! Every Python branch on `TelegramError.error_code` is a predicate over [`ErrorKind`] (S16, 19.4).
#![allow(clippy::unwrap_used, clippy::expect_used)]

use channel::ErrorKind;
use channel_telegram::api::{ApiError, NetworkKind};
use channel_telegram::errmap::{kind_of_code, map};

fn api(code: Option<i64>) -> ApiError {
    ApiError::Api {
        method: "sendMessage".into(),
        code,
        description: "Bad Request: x".into(),
        retry_after: None,
    }
}

#[test]
fn every_python_branch_is_a_kind_predicate() {
    let codes: [Option<i64>; 15] = [
        None,
        Some(0),
        Some(200),
        Some(302),
        Some(400),
        Some(401),
        Some(403),
        Some(404),
        Some(409),
        Some(429),
        Some(499),
        Some(500),
        Some(502),
        Some(503),
        Some(599),
    ];
    for code in codes {
        let kind = map(&api(code)).kind;
        assert_eq!(kind, kind_of_code(code));
        let refused = kind == ErrorKind::Refused;
        let denied = kind == ErrorKind::Denied;
        // bot.py:977, permissions.py:295, engine.py:163, approvals.py:187/244/258: `code == 400`
        assert_eq!(refused, code == Some(400), "{code:?}");
        // approvals.py:213: `400 <= code < 500 and code != 429`
        let permanent = matches!(code, Some(c) if (400..500).contains(&c) && c != 429);
        assert_eq!(refused || denied, permanent, "{code:?}");
        // engine.py:171: `code is None or code == 429 or code >= 500`
        let temporary = code.is_none() || code == Some(429) || matches!(code, Some(c) if c >= 500);
        assert_eq!(kind == ErrorKind::Transient, temporary, "{code:?}");
    }
}

#[test]
fn transport_failures_are_transient_and_display_is_unchanged() {
    for kind in [
        NetworkKind::Connect,
        NetworkKind::Tls,
        NetworkKind::Timeout,
        NetworkKind::Closed,
        NetworkKind::Protocol,
        NetworkKind::NotJson,
    ] {
        let e = ApiError::Network {
            method: "getUpdates".into(),
            kind,
        };
        let m = map(&e);
        assert_eq!(m.kind, ErrorKind::Transient);
        assert_eq!(m.to_string(), e.to_string());
    }
    let e = api(Some(400));
    assert_eq!(map(&e).to_string(), e.to_string());
    assert_eq!(map(&e).to_string(), "sendMessage: Bad Request: x");
}

#[test]
fn retry_after_is_carried_and_local_errors_are_other() {
    let e = ApiError::Api {
        method: "m".into(),
        code: Some(429),
        description: "Too Many Requests".into(),
        retry_after: Some(7.0),
    };
    assert_eq!(map(&e).retry_after, Some(7.0));
    let io = ApiError::Io {
        method: "sendFile".into(),
        what: "file not readable".into(),
    };
    assert_eq!(map(&io).kind, ErrorKind::Other);
}
