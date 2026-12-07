//! The Telegram side of sending against a scripted Bot API: the HTML-400 plain fallback, partial chunk failure,
//! the card fallback, callback data untouched (S16, 19.4; `bot.py:969-983`, `approvals.py:249-261`).
#![allow(clippy::unwrap_used, clippy::expect_used, clippy::indexing_slicing)]

use std::sync::Arc;

use channel::{Card, Choice, Content, ConvKey, ErrorKind, RiskLevel};
use channel_telegram::api::testing::ScriptedHttp;
use channel_telegram::api::{Api, ManualClock};
use channel_telegram::encode;
use serde_json::{Value, json};

fn rig() -> (Api, Arc<ScriptedHttp>) {
    let http = Arc::new(ScriptedHttp::new());
    (
        Api::new("1:T", http.clone(), Arc::new(ManualClock::new())),
        http,
    )
}

fn msg(id: i64) -> Value {
    json!({"message_id": id})
}

fn md(text: &str) -> Content {
    Content::Markdown {
        text: text.into(),
        links: true,
    }
}

#[tokio::test]
async fn markdown_goes_out_as_html_and_the_echo_is_kept() {
    let (api, http) = rig();
    http.ok(json!({"message_id": 5, "text": "hello world"}));
    let to = ConvKey::from_native(10, 7);
    let sent = encode::send_chunked(&api, &to, &md("hello **world**"))
        .await
        .unwrap();
    assert_eq!(sent.len(), 1);
    assert_eq!(sent[0].at.id.native(), 5);
    assert_eq!(sent[0].text, "hello world");
    let calls = http.calls();
    assert_eq!(calls[0].0, "sendMessage");
    assert_eq!(calls[0].1["parse_mode"], "HTML");
    assert_eq!(calls[0].1["text"], "hello <b>world</b>");
    assert_eq!(calls[0].1["message_thread_id"], 7);
}

#[tokio::test]
async fn main_conversation_sends_no_thread() {
    let (api, http) = rig();
    http.ok(msg(1));
    encode::send_chunked(&api, &ConvKey::from_native(10, 0), &md("x"))
        .await
        .unwrap();
    assert!(http.calls()[0].1.get("message_thread_id").is_none());
}

#[tokio::test]
async fn html_400_resends_that_chunk_as_plain_text() {
    let (api, http) = rig();
    http.error(400, "Bad Request: can't parse entities");
    http.ok(msg(8));
    let sent = encode::send_chunked(&api, &ConvKey::from_native(1, 0), &md("a **b**"))
        .await
        .unwrap();
    assert_eq!(sent[0].at.id.native(), 8);
    assert_eq!(sent[0].text, "a **b**", "the chunk, not the HTML");
    let calls = http.calls();
    assert_eq!(calls.len(), 2);
    assert_eq!(calls[1].1["text"], "a **b**");
    assert!(calls[1].1.get("parse_mode").is_none());
}

#[tokio::test]
async fn plain_content_is_never_rendered() {
    let (api, http) = rig();
    http.ok(msg(2));
    encode::send_chunked(
        &api,
        &ConvKey::from_native(1, 0),
        &Content::Plain("<b>x</b> **y**".into()),
    )
    .await
    .unwrap();
    let c = &http.calls()[0].1;
    assert_eq!(c["text"], "<b>x</b> **y**");
    assert!(c.get("parse_mode").is_none());
}

#[tokio::test]
async fn a_failure_after_the_first_chunk_returns_what_was_sent() {
    let (api, http) = rig();
    let long = format!("{}\n{}", "a".repeat(3000), "b".repeat(3000));
    http.ok(msg(11));
    http.error(403, "Forbidden: bot was blocked");
    let err = encode::send_chunked(&api, &ConvKey::from_native(1, 0), &Content::Plain(long))
        .await
        .unwrap_err();
    assert_eq!(err.sent.len(), 1);
    assert_eq!(err.sent[0].at.id.native(), 11);
    assert_eq!(err.error.kind, ErrorKind::Denied);
    assert_eq!(err.to_string(), "sendMessage: Forbidden: bot was blocked");
}

#[tokio::test]
async fn a_non_400_error_on_html_stops_without_a_plain_retry() {
    let (api, http) = rig();
    http.error(403, "Forbidden");
    let err = encode::send_chunked(&api, &ConvKey::from_native(1, 0), &md("x"))
        .await
        .unwrap_err();
    assert!(err.sent.is_empty());
    assert_eq!(http.calls().len(), 1);
}

#[tokio::test]
async fn send_exact_is_one_plain_message() {
    let (api, http) = rig();
    http.ok(msg(3));
    let s = encode::send_exact(&api, &ConvKey::from_native(4, 9), "a *b*")
        .await
        .unwrap();
    assert_eq!(s.at.id.native(), 3);
    let c = &http.calls()[0].1;
    assert_eq!(c["text"], "a *b*");
    assert!(c.get("parse_mode").is_none());
    http.error(400, "Bad Request: message thread not found");
    let e = encode::send_exact(&api, &ConvKey::from_native(4, 9), "x")
        .await
        .unwrap_err();
    assert_eq!(e.kind, ErrorKind::Refused);
}

fn card() -> Card {
    Card {
        id: "7".into(),
        who: "w".into(),
        what: "x".into(),
        details: "d".into(),
        level: RiskLevel::Low,
        risks: vec![],
        reason: None,
        grant_label: None,
    }
}

fn rows() -> Vec<Vec<Choice>> {
    vec![
        vec![
            Choice::new("ap:7:abc:y", "Yes"),
            Choice::new("ap:7:abc:n", "No"),
        ],
        vec![Choice::new(&"z".repeat(100), "long id")],
    ]
}

#[tokio::test]
async fn callback_data_goes_through_untouched_even_over_64_bytes() {
    let (api, http) = rig();
    http.ok(msg(1));
    let c = Content::Card {
        card: card(),
        fallback: "plain card".into(),
    };
    encode::send_choices(&api, &ConvKey::from_native(1, 0), &c, &rows())
        .await
        .unwrap();
    let call = &http.calls()[0].1;
    assert_eq!(call["parse_mode"], "HTML");
    let kb = &call["reply_markup"]["inline_keyboard"];
    assert_eq!(
        kb[0][0],
        json!({"text": "Yes", "callback_data": "ap:7:abc:y"})
    );
    assert_eq!(kb[1][0]["callback_data"].as_str().unwrap().len(), 100);
}

#[tokio::test]
async fn a_card_rejected_with_400_goes_out_as_its_plain_fallback() {
    let (api, http) = rig();
    http.error(400, "Bad Request: can't parse entities");
    http.ok(msg(4));
    let c = Content::Card {
        card: card(),
        fallback: "plain card".into(),
    };
    let s = encode::send_choices(&api, &ConvKey::from_native(1, 0), &c, &rows())
        .await
        .unwrap();
    assert_eq!(s.text, "plain card");
    let calls = http.calls();
    assert_eq!(calls[1].1["text"], "plain card");
    assert!(calls[1].1.get("parse_mode").is_none());
    assert_eq!(calls[1].1["reply_markup"], calls[0].1["reply_markup"]);
}

#[tokio::test]
async fn a_card_that_shows_more_than_4000_units_is_sent_plain_at_once() {
    let (api, http) = rig();
    http.ok(msg(4));
    let mut big = card();
    big.details = "x".repeat(4100);
    let c = Content::Card {
        card: big,
        fallback: "plain card".into(),
    };
    encode::send_choices(&api, &ConvKey::from_native(1, 0), &c, &rows())
        .await
        .unwrap();
    let calls = http.calls();
    assert_eq!(calls.len(), 1);
    assert!(calls[0].1.get("parse_mode").is_none());
    assert_eq!(calls[0].1["text"], "plain card");
}

#[tokio::test]
async fn choices_with_a_second_error_report_it() {
    let (api, http) = rig();
    http.error(400, "bad");
    http.error(400, "BUTTON_DATA_INVALID");
    let c = Content::Card {
        card: card(),
        fallback: "plain".into(),
    };
    let e = encode::send_choices(&api, &ConvKey::from_native(1, 0), &c, &rows())
        .await
        .unwrap_err();
    assert_eq!(e.kind, ErrorKind::Refused);
    assert_eq!(e.to_string(), "sendMessage: BUTTON_DATA_INVALID");
}

#[tokio::test]
async fn new_thread_reads_the_thread_id() {
    let (api, http) = rig();
    http.ok(json!({"message_thread_id": 55, "name": "t"}));
    let k = encode::new_thread(&api, &ConvKey::from_native(-100, 0), "title")
        .await
        .unwrap();
    assert_eq!(k.native(), (-100, 55));
    http.ok(json!({}));
    assert!(
        encode::new_thread(&api, &ConvKey::from_native(-100, 0), "t")
            .await
            .is_err()
    );
}
