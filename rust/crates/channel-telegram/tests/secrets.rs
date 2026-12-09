//! The token never leaves in an error or a log line (design 6.4). The URL holds the token (`/bot<token>/method`),
//! so a hyper error (which prints the URL) must never be formatted into one of ours.
#![allow(clippy::unwrap_used, clippy::expect_used, clippy::indexing_slicing)]

use std::sync::{Arc, Mutex};

use channel_telegram::api::testing::ScriptedHttp;
use channel_telegram::api::{Api, ApiError, HyperHttp, ManualClock, NetworkKind, Roots};
use serde_json::json;

const TOKEN: &str = "987654321:AAH-secret_token-value";

struct Capture(Mutex<Vec<String>>);

impl log::Log for Capture {
    fn enabled(&self, _: &log::Metadata<'_>) -> bool {
        true
    }
    fn log(&self, r: &log::Record<'_>) {
        self.0
            .lock()
            .unwrap()
            .push(format!("{} {}", r.level(), r.args()));
    }
    fn flush(&self) {}
}

static LOG: Capture = Capture(Mutex::new(Vec::new()));

fn logs() -> String {
    LOG.0.lock().unwrap().join("\n")
}

fn no_secret(text: &str) {
    assert!(!text.contains(TOKEN), "token in {text:?}");
    assert!(
        !text.contains("AAH-secret"),
        "part of the token in {text:?}"
    );
    assert!(!text.contains("/bot987"), "the URL path in {text:?}");
}

#[tokio::test]
async fn errors_and_logs_never_hold_the_token_or_the_url() {
    log::set_logger(&LOG).ok();
    log::set_max_level(log::LevelFilter::Trace);

    // 1. a real transport failure: connect to a closed port; hyper's own error would print the URL
    let http = Arc::new(
        HyperHttp::new(
            "http://127.0.0.1:1",
            &Roots::Pem(CERT_FIXTURE.to_vec()),
            true,
        )
        .unwrap(),
    );
    let clock = Arc::new(ManualClock::new());
    let api = Api::new(TOKEN, http, clock.clone());
    let err = api.get_me().await.unwrap_err();
    assert!(
        matches!(
            err,
            ApiError::Network {
                kind: NetworkKind::Connect,
                ..
            }
        ),
        "{err:?}"
    );
    let text = err.to_string();
    no_secret(&text);
    assert!(!text.contains("127.0.0.1"), "{text}");
    assert_eq!(text, "getMe: network error: connection failed");
    assert!(!clock.sleeps().is_empty(), "it did retry (virtual time)");

    // 2. a 400 whose description echoes the token
    let http = Arc::new(ScriptedHttp::new());
    let api = Api::new(TOKEN, http.clone(), Arc::new(ManualClock::new()));
    http.error(
        400,
        &format!(
            "Bad Request: wrong file identifier in https://api.telegram.org/bot{TOKEN}/getFile"
        ),
    );
    let err = api.get_file("x").await.unwrap_err();
    no_secret(&err.to_string());
    assert!(err.to_string().contains("<token>"));
    match &err {
        ApiError::Api { description, .. } => no_secret(description),
        other => panic!("{other:?}"),
    }
    // the description may be a non-string
    http.reply(
        200,
        &json!({"ok": false, "error_code": 400, "description": {"echo": TOKEN}}),
    );
    no_secret(&api.get_file("x").await.unwrap_err().to_string());

    // 3. the mapped channel error and everything logged
    http.fail(NetworkKind::Tls);
    http.error(401, &format!("Unauthorized {TOKEN}"));
    let e = api.get_me().await.unwrap_err();
    let ce = channel_telegram::errmap::map(&e);
    no_secret(&ce.to_string());
    no_secret(&ce.description);
    no_secret(&logs());
    assert!(
        !logs().is_empty(),
        "the retries were logged, without secrets"
    );
}

/// Any valid PEM will do: the client is built but never reaches TLS (plain http to a closed port).
const CERT_FIXTURE: &[u8] = include_bytes!("fixtures/ca.pem");
