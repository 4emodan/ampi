//! The retry and back-off schedule of design section 6.3, row by row, in virtual time (a `ManualClock`: sleeps
//! return at once and are recorded) against a scripted `Http`. `telegram.py:36-74` is the reference.
#![allow(clippy::unwrap_used, clippy::expect_used, clippy::indexing_slicing)]

use std::sync::Arc;
use std::time::Duration;

use channel_telegram::api::testing::{DownloadStep, ScriptedHttp};
use channel_telegram::api::{Api, ApiError, ManualClock, NetworkKind, Params};
use serde_json::{Value, json};

fn rig() -> (Api, Arc<ScriptedHttp>, Arc<ManualClock>) {
    let http = Arc::new(ScriptedHttp::new());
    let clock = Arc::new(ManualClock::new());
    (
        Api::new("123:SECRET", http.clone(), clock.clone()),
        http,
        clock,
    )
}

fn secs(v: &[f64]) -> Vec<f64> {
    v.to_vec()
}

#[tokio::test]
async fn get_updates_is_one_attempt_with_timeout_plus_fifteen() {
    let (api, http, clock) = rig();
    http.fail(NetworkKind::Closed);
    let err = api.get_updates(Some(42), 50).await.unwrap_err();
    assert_eq!(
        err.to_string(),
        "getUpdates: network error: connection closed"
    );
    assert!(
        clock.sleeps().is_empty(),
        "no retry: the poller waits 5 s itself"
    );
    let reqs = http.requests();
    assert_eq!(reqs.len(), 1);
    assert_eq!(reqs[0].timeout, Duration::from_secs(65));
    assert_eq!(reqs[0].path, "/bot123:SECRET/getUpdates");
    assert_eq!(reqs[0].content_type, "application/json");
    let body: Value = serde_json::from_slice(&reqs[0].body).unwrap();
    assert_eq!(
        body,
        json!({"offset": 42, "timeout": 50, "allowed_updates": ["message", "callback_query"]})
    );
    // no offset: the key is left out (Python drops None)
    http.ok(json!([]));
    api.get_updates(None, 50).await.unwrap();
    let body: Value = serde_json::from_slice(&http.requests()[1].body).unwrap();
    assert!(body.get("offset").is_none());
}

#[tokio::test]
async fn transport_errors_back_off_two_four_eight_sixteen_then_give_up() {
    let (api, http, clock) = rig();
    for _ in 0..5 {
        http.fail(NetworkKind::Connect);
    }
    let err = api.send_message(1, "x", None, None).await.unwrap_err();
    assert_eq!(
        err,
        ApiError::Network {
            method: "sendMessage".into(),
            kind: NetworkKind::Connect
        }
    );
    assert_eq!(
        clock.seconds(),
        secs(&[2.0, 4.0, 8.0, 16.0]),
        "min(2**attempt, 30) after attempts 1..4"
    );
    assert_eq!(http.requests().len(), 5, "five attempts");
}

#[tokio::test]
async fn a_reply_that_is_not_json_is_treated_like_a_transport_error() {
    let (api, http, clock) = rig();
    http.raw(502, b"<html>Bad Gateway</html>");
    http.ok(json!({"message_id": 9}));
    let r = api.send_message(1, "x", None, None).await.unwrap();
    assert_eq!(r["message_id"], 9);
    assert_eq!(clock.seconds(), secs(&[2.0]));
    // and five of them end as a network error
    let (api, http, _clock) = rig();
    for _ in 0..5 {
        http.raw(200, b"not json");
    }
    let err = api.get_me().await.unwrap_err();
    assert_eq!(err.to_string(), "getMe: network error: reply was not JSON");
}

/// `getUpdates` reads its reply as `json.loads` does: none of these is "not JSON", and the value arrives as Python
/// has it (S16, 19.3).
#[tokio::test]
async fn get_updates_reads_what_python_reads() {
    for (body, what) in [
        (
            r#"{"ok":true,"result":[{"a":"\ud800x"}]}"#,
            "lone high surrogate",
        ),
        (
            r#"{"ok":true,"result":[{"a":"\udc00"}]}"#,
            "lone low surrogate",
        ),
        (r#"{"ok":true,"result":[{"a":1e400}]}"#, "overflowing float"),
        (r#"{"ok":true,"result":[{"a":NaN}]}"#, "NaN"),
        (
            r#"{"ok":true,"result":[{"a":100000000000000000000,"b":-0}]}"#,
            "big integer and minus zero",
        ),
    ] {
        let (api, http, clock) = rig();
        http.raw(200, body.as_bytes());
        let got = api
            .get_updates(None, 50)
            .await
            .unwrap_or_else(|e| panic!("{what}: {e}"));
        let pyjson::Value::List(l) = &got else {
            panic!("{what}: not a list")
        };
        assert_eq!(l.len(), 1, "{what}");
        assert!(clock.sleeps().is_empty(), "{what}: no retry");
    }
    // the exact values: the integer keeps its digits and `-0` stays the integer 0
    let (api, http, _clock) = rig();
    http.raw(
        200,
        br#"{"ok":true,"result":[{"a":100000000000000000000,"b":-0}]}"#,
    );
    let got = api.get_updates(None, 50).await.unwrap();
    let text = pyjson::dumps(&got, &pyjson::DumpOptions::default()).unwrap();
    assert_eq!(text, r#"[{"a": 100000000000000000000, "b": 0}]"#);
}

/// A `null` description is Python's `None`; an `error_code` of `502.0` is 502 (a retry, as for an int).
#[tokio::test]
async fn a_null_description_and_a_float_error_code_are_read_as_python_reads_them() {
    let (api, http, _clock) = rig();
    http.raw(200, br#"{"ok":false,"error_code":400,"description":null}"#);
    let err = api.get_me().await.unwrap_err();
    assert_eq!(err.to_string(), "getMe: None");
    let (api, http, clock) = rig();
    http.raw(
        200,
        br#"{"ok":false,"error_code":502.0,"description":"Bad Gateway"}"#,
    );
    http.ok(json!({"id": 1}));
    api.get_me().await.unwrap();
    assert_eq!(clock.seconds(), secs(&[2.0]), "502.0 >= 500: retried");
}

#[tokio::test]
async fn a_5xx_backs_off_like_a_transport_error() {
    let (api, http, clock) = rig();
    http.error(502, "Bad Gateway");
    http.error(503, "Service Unavailable");
    http.ok(json!({"message_id": 3}));
    let r = api.send_message(1, "x", None, None).await.unwrap();
    assert_eq!(r["message_id"], 3);
    assert_eq!(clock.seconds(), secs(&[2.0, 4.0]));
    // five 5xx: the last one is the error, with its code and description
    let (api, http, clock) = rig();
    for _ in 0..5 {
        http.error(500, "Internal Server Error");
    }
    let err = api.send_message(1, "x", None, None).await.unwrap_err();
    assert_eq!(err.code(), Some(500));
    assert_eq!(err.to_string(), "sendMessage: Internal Server Error");
    assert_eq!(clock.seconds(), secs(&[2.0, 4.0, 8.0, 16.0]));
}

#[tokio::test]
async fn the_back_off_is_capped_at_thirty_seconds() {
    let (api, http, clock) = rig();
    for _ in 0..8 {
        http.fail(NetworkKind::Timeout);
    }
    let err = api
        .call(
            "sendMessage",
            Params::new(),
            None,
            Duration::from_secs(30),
            8,
        )
        .await
        .unwrap_err();
    assert_eq!(err.to_string(), "sendMessage: network error: timed out");
    assert_eq!(
        clock.seconds(),
        secs(&[2.0, 4.0, 8.0, 16.0, 30.0, 30.0, 30.0])
    );
}

#[tokio::test]
async fn a_429_sleeps_retry_after_uncapped_and_repeats_the_same_request() {
    let (api, http, clock) = rig();
    http.too_many(json!(1));
    http.too_many(json!(120));
    http.too_many(json!("2.5"));
    http.ok(json!({"message_id": 5}));
    let r = api
        .send_message(7, "same", Some(3), Some("HTML"))
        .await
        .unwrap();
    assert_eq!(r["message_id"], 5);
    assert_eq!(
        clock.seconds(),
        secs(&[1.0, 120.0, 2.5]),
        "retry_after as given, not capped"
    );
    let reqs = http.requests();
    assert_eq!(reqs.len(), 4);
    assert!(
        reqs.iter().all(|r| r.body == reqs[0].body),
        "same request, same parse mode"
    );
    let body: Value = serde_json::from_slice(&reqs[0].body).unwrap();
    assert_eq!(body["parse_mode"], "HTML");
    assert_eq!(body["message_thread_id"], 3);
}

#[tokio::test]
async fn retry_after_on_the_last_attempt_is_the_error() {
    let (api, http, clock) = rig();
    for _ in 0..5 {
        http.too_many(json!(1));
    }
    let err = api.send_message(1, "x", None, None).await.unwrap_err();
    assert_eq!(err.code(), Some(429));
    assert_eq!(clock.seconds(), secs(&[1.0, 1.0, 1.0, 1.0]));
    match err {
        ApiError::Api { retry_after, .. } => assert_eq!(retry_after, Some(1.0)),
        other => panic!("{other:?}"),
    }
}

#[tokio::test]
async fn a_400_is_not_retried() {
    let (api, http, clock) = rig();
    http.error(400, "Bad Request: can't parse entities");
    let err = api
        .send_message(1, "<b>", None, Some("HTML"))
        .await
        .unwrap_err();
    assert_eq!(err.code(), Some(400));
    assert_eq!(
        err.to_string(),
        "sendMessage: Bad Request: can't parse entities"
    );
    assert!(clock.sleeps().is_empty());
    assert_eq!(http.requests().len(), 1);
}

#[tokio::test]
async fn an_error_without_a_code_or_description_is_not_retried() {
    let (api, http, clock) = rig();
    http.reply(200, &json!({"ok": false}));
    let err = api.get_me().await.unwrap_err();
    assert_eq!(err.to_string(), "getMe: unknown error");
    assert_eq!(err.code(), None);
    assert!(clock.sleeps().is_empty());
}

#[tokio::test]
async fn one_attempt_methods_do_not_retry_even_a_5xx() {
    let (api, http, clock) = rig();
    http.error(500, "boom");
    assert!(api.answer_callback_query("cb1", Some("hi")).await.is_err());
    http.error(500, "boom");
    assert!(api.send_chat_action(1, "typing", None).await.is_err());
    http.error(500, "boom");
    assert!(api.set_message_reaction(1, 2, "\u{1F44D}").await.is_err());
    http.fail(NetworkKind::Connect);
    let path = std::env::temp_dir().join("retry-rs-file.txt");
    std::fs::write(&path, b"x").unwrap();
    assert!(api.send_file(1, &path, None, false).await.is_err());
    std::fs::remove_file(&path).ok();
    assert!(clock.sleeps().is_empty());
    assert_eq!(http.requests().len(), 4, "one request each");
}

#[tokio::test]
async fn delete_message_has_two_attempts() {
    let (api, http, clock) = rig();
    http.error(500, "boom");
    http.ok(json!(true));
    api.delete_message(1, 2).await.unwrap();
    assert_eq!(clock.seconds(), secs(&[2.0]));
    let (api, http, clock) = rig();
    http.error(500, "boom");
    http.error(500, "boom");
    assert!(api.delete_message(1, 2).await.is_err());
    assert_eq!(clock.seconds(), secs(&[2.0]));
    assert_eq!(http.requests().len(), 2);
}

#[tokio::test]
async fn other_calls_have_five_attempts_and_thirty_seconds() {
    let (api, http, clock) = rig();
    for _ in 0..5 {
        http.fail(NetworkKind::Connect);
    }
    assert!(api.get_file("abc").await.is_err());
    assert_eq!(http.requests().len(), 5);
    assert!(
        http.requests()
            .iter()
            .all(|r| r.timeout == Duration::from_secs(30))
    );
    assert_eq!(clock.seconds(), secs(&[2.0, 4.0, 8.0, 16.0]));
}

#[tokio::test]
async fn send_file_is_one_attempt_with_a_300_second_timeout_and_multipart() {
    let (api, http, _clock) = rig();
    let path = std::env::temp_dir().join("retry-rs-photo.png");
    std::fs::write(&path, b"PNGDATA").unwrap();
    http.ok(json!({"message_id": 1}));
    api.send_file(-100, &path, Some(9), true).await.unwrap();
    std::fs::remove_file(&path).ok();
    let r = &http.requests()[0];
    assert_eq!(r.path, "/bot123:SECRET/sendPhoto");
    assert_eq!(r.timeout, Duration::from_secs(300));
    assert!(r.content_type.starts_with("multipart/form-data; boundary="));
    let body = String::from_utf8_lossy(&r.body).into_owned();
    let chat = body.find("name=\"chat_id\"").unwrap();
    let thread = body.find("name=\"message_thread_id\"").unwrap();
    let file = body
        .find("name=\"photo\"; filename=\"retry-rs-photo.png\"")
        .unwrap();
    assert!(
        chat < thread && thread < file,
        "fields first, in order, then the file"
    );
    assert!(
        body.contains("\r\n\r\n-100\r\n")
            && body.contains("\r\n\r\n9\r\n")
            && body.contains("PNGDATA")
    );
    assert!(body.contains("Content-Type: image/png"));
}

#[tokio::test]
async fn downloads_go_to_a_part_file_and_are_renamed() {
    let (api, http, _clock) = rig();
    let dir = std::env::temp_dir().join(format!("retry-rs-dl-{}", std::process::id()));
    let dest = dir.join("sub").join("pic.jpg");
    http.download_step(DownloadStep::Reply(200, b"BYTES".to_vec()));
    api.download_file("photos/file_1.jpg", &dest).await.unwrap();
    assert_eq!(std::fs::read(&dest).unwrap(), b"BYTES");
    assert!(!dest.with_file_name("pic.jpg.part").exists());
    assert_eq!(
        http.download_paths(),
        vec!["/file/bot123:SECRET/photos/file_1.jpg".to_owned()]
    );

    // a status other than 200: `download: HTTP 404`, nothing left behind
    http.download_step(DownloadStep::Reply(404, b"no".to_vec()));
    let other = dir.join("sub").join("gone.jpg");
    let err = api.download_file("x", &other).await.unwrap_err();
    assert_eq!(err.to_string(), "download: HTTP 404");
    assert!(!other.exists() && !other.with_file_name("gone.jpg.part").exists());

    // a connection that breaks half-way: no half file, a network error, the old file is untouched
    http.download_step(DownloadStep::BreakAfter(b"HALF".to_vec()));
    let err = api.download_file("x", &dest).await.unwrap_err();
    assert_eq!(
        err.to_string(),
        "download: network error: connection closed"
    );
    assert_eq!(std::fs::read(&dest).unwrap(), b"BYTES");
    assert!(!dest.with_file_name("pic.jpg.part").exists());
    std::fs::remove_dir_all(&dir).ok();
}
