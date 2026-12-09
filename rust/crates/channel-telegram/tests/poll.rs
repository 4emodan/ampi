//! The poll loop in virtual time (`bot.py:222-246`): a failed `getUpdates` waits 5 s and goes on, the offset is saved
//! before the event is handled, `getMe` failing ends `run` with the error, `setMyCommands` failing is ignored.
#![allow(clippy::unwrap_used, clippy::expect_used, clippy::indexing_slicing)]

use std::sync::{Arc, Mutex};
use std::time::Duration;

use channel::{
    BotCommand, Cancel, CancelHandle, Channel, ErrorKind, Fut, Inbound, Inbox, cancel_pair,
};
use channel_telegram::api::testing::ScriptedHttp;
use channel_telegram::api::{Api, ManualClock, NetworkKind};
use channel_telegram::channel::{MemoryOffsets, OffsetStore, TelegramChannel, TelegramConfig};
use serde_json::json;

struct Collect {
    seen: Mutex<Vec<Inbound>>,
    offsets: Arc<MemoryOffsets>,
    offset_at_event: Mutex<Vec<Option<i64>>>,
    stop: CancelHandle,
    after: usize,
}

impl Inbox for Collect {
    fn on_event<'a>(&'a self, ev: Inbound) -> Fut<'a, ()> {
        Box::pin(async move {
            self.offset_at_event
                .lock()
                .unwrap()
                .push(self.offsets.get());
            let n = {
                let mut s = self.seen.lock().unwrap();
                s.push(ev);
                s.len()
            };
            if n >= self.after {
                self.stop.cancel();
            }
        })
    }

    fn commands(&self) -> Vec<BotCommand> {
        vec![BotCommand {
            command: "new".into(),
            description: "New".into(),
        }]
    }
}

fn msg(id: i64, text: &str) -> serde_json::Value {
    json!({"update_id": id, "message": {"message_id": id, "date": 1, "chat": {"id": 1, "type": "private"},
        "from": {"id": 1}, "text": text}})
}

fn rig() -> (
    Arc<ScriptedHttp>,
    Arc<ManualClock>,
    Arc<MemoryOffsets>,
    TelegramChannel,
) {
    let http = Arc::new(ScriptedHttp::new());
    let clock = Arc::new(ManualClock::new());
    let offsets = Arc::new(MemoryOffsets::default());
    let cfg = TelegramConfig {
        owner_ids: vec![9, 1],
        other_bot_ids: vec![],
    };
    let ch = TelegramChannel::new(
        "555:T",
        &cfg,
        Api::new("555:T", http.clone(), clock.clone()),
        clock.clone(),
        offsets.clone(),
    );
    (http, clock, offsets, ch)
}

#[tokio::test]
async fn a_failed_poll_waits_five_seconds_then_goes_on_and_the_offset_is_saved_first() {
    let (http, clock, offsets, ch) = rig();
    http.ok(json!({"id": 555, "username": "bot_name"}));
    http.error(400, "Bad Request: nope"); // setMyCommands: ignored
    http.fail(NetworkKind::Closed); // getUpdates fails
    http.ok(json!([msg(10, "a"), msg(11, "b")]));
    let (stop, cancel) = cancel_pair();
    let inbox = Arc::new(Collect {
        seen: Mutex::new(vec![]),
        offsets: offsets.clone(),
        offset_at_event: Mutex::new(vec![]),
        stop,
        after: 2,
    });
    ch.run(inbox.clone(), cancel).await.unwrap();
    assert_eq!(clock.sleeps(), vec![Duration::from_secs(5)]);
    assert_eq!(ch.self_name().as_deref(), Some("bot_name"));
    assert_eq!(inbox.seen.lock().unwrap().len(), 2);
    assert_eq!(
        *inbox.offset_at_event.lock().unwrap(),
        vec![Some(11), Some(12)],
        "saved before each event"
    );
    let calls = http.calls();
    let names: Vec<&str> = calls.iter().map(|(m, _)| m.as_str()).collect();
    assert_eq!(
        names,
        ["getMe", "setMyCommands", "getUpdates", "getUpdates"]
    );
    assert_eq!(
        calls[1].1["commands"],
        json!([{"command": "new", "description": "New"}])
    );
    assert!(calls[2].1.get("offset").is_none(), "no saved offset yet");
    assert_eq!(calls[2].1["timeout"], 50);
    assert_eq!(ch.owner_conversation().native(), (1, 0), "min(owner_ids)");
}

#[tokio::test]
async fn a_saved_offset_is_asked_for() {
    let (http, _clock, offsets, ch) = rig();
    offsets.set(77).unwrap();
    http.ok(json!({"id": 555, "username": "b"}));
    http.ok(json!(true));
    http.ok(json!([msg(77, "x")]));
    let (stop, cancel) = cancel_pair();
    let inbox = Arc::new(Collect {
        seen: Mutex::new(vec![]),
        offsets: offsets.clone(),
        offset_at_event: Mutex::new(vec![]),
        stop,
        after: 1,
    });
    ch.run(inbox, cancel).await.unwrap();
    assert_eq!(http.calls()[2].1["offset"], 77);
    assert_eq!(offsets.get(), Some(78));
}

fn collector(offsets: &Arc<MemoryOffsets>, after: usize) -> (Arc<Collect>, Cancel) {
    let (stop, cancel) = cancel_pair();
    let inbox = Arc::new(Collect {
        seen: Mutex::new(vec![]),
        offsets: offsets.clone(),
        offset_at_event: Mutex::new(vec![]),
        stop,
        after,
    });
    (inbox, cancel)
}

fn start(http: &ScriptedHttp) {
    http.ok(json!({"id": 555, "username": "b"}));
    http.ok(json!(true));
}

/// What Python's `json.loads` takes and a strict parser refuses (a lone surrogate, `NaN`, `1e400`, a huge integer)
/// must reach decode as Python reads it: the whole batch is **not** "not JSON", the offset moves, the events come.
#[tokio::test]
async fn updates_python_reads_are_read_and_the_offset_moves() {
    let (http, _clock, offsets, ch) = rig();
    start(&http);
    let m = |id: i64, text_json: &str, extra: &str| {
        format!(
            r#"{{"update_id":{id},"message":{{"message_id":{id},"date":1,"chat":{{"id":1,"type":"private"}},"from":{{"id":1}},"text":{text_json}{extra}}}}}"#
        )
    };
    let body = format!(
        r#"{{"ok":true,"result":[{},{},{},{},{}]}}"#,
        m(10, r#""a\ud800x""#, ""),
        m(11, r#""\udc00""#, ""),
        m(12, r#""c""#, r#","pad":1e400"#),
        m(13, r#""d""#, r#","pad":NaN,"big":100000000000000000000"#),
        m(
            14,
            r#""e""#,
            r#","location":{"latitude":-0,"longitude":100000000000000000000}"#
        ),
    );
    http.raw(200, body.as_bytes());
    let (inbox, cancel) = collector(&offsets, 5);
    ch.run(inbox.clone(), cancel).await.unwrap();
    let seen = inbox.seen.lock().unwrap();
    assert_eq!(seen.len(), 5, "every update was decoded");
    assert_eq!(offsets.get(), Some(15));
    let texts: Vec<String> = seen
        .iter()
        .map(|e| match e {
            Inbound::Message(m) => m.text.clone(),
            other => panic!("not a message: {other:?}"),
        })
        .collect();
    assert_eq!(texts[0], "a\u{FFFD}x");
    assert_eq!(texts[1], "\u{FFFD}");
    assert_eq!(&texts[2..4], ["c", "d"]);
    // Python's `str(-0)` is "0" (an int) and the big integer keeps all its digits: in the prompt line
    let Inbound::Message(last) = &seen[4] else {
        panic!("message")
    };
    assert_eq!(
        last.notes,
        vec!["[Shared location: 0, 100000000000000000000]".to_owned()]
    );
}

/// An update that decodes to nothing still moves the offset (`bot.py:237`): else the same update comes back for ever.
#[tokio::test]
async fn an_update_that_decodes_to_nothing_still_moves_the_offset() {
    let (http, _clock, offsets, ch) = rig();
    start(&http);
    http.ok(json!([{"update_id": 20, "channel_post": {"message_id": 1}}]));
    http.ok(json!([msg(21, "x")]));
    let (inbox, cancel) = collector(&offsets, 1);
    ch.run(inbox.clone(), cancel).await.unwrap();
    let calls = http.calls();
    assert!(calls[2].1.get("offset").is_none());
    assert_eq!(
        calls[3].1["offset"], 21,
        "asked past the update that said nothing"
    );
    assert_eq!(offsets.get(), Some(22));
}

/// Python's `update["update_id"]` raises on an update without one, which ends the poller and so the bridge
/// (`main.py:253-257`): here `run` returns an error, once, with no second `getUpdates` (no hot loop).
#[tokio::test]
async fn an_update_without_an_id_ends_run_without_a_hot_loop() {
    let (http, clock, offsets, ch) = rig();
    start(&http);
    http.ok(json!([{"message": {"message_id": 1}}]));
    http.ok(json!([msg(1, "never asked for")]));
    let (inbox, cancel) = collector(&offsets, 1);
    let e = ch.run(inbox.clone(), cancel).await.unwrap_err();
    assert_eq!(e.kind, ErrorKind::Other);
    assert_eq!(e.to_string(), "getUpdates: an update has no update_id");
    let names: Vec<String> = http.calls().into_iter().map(|(m, _)| m).collect();
    assert_eq!(names, ["getMe", "setMyCommands", "getUpdates"]);
    assert!(inbox.seen.lock().unwrap().is_empty());
    assert!(clock.sleeps().is_empty());
}

struct RefusingStore;

impl OffsetStore for RefusingStore {
    fn get(&self) -> Option<i64> {
        None
    }

    fn set(&self, _offset: i64) -> Result<(), String> {
        Err("disk full".to_owned())
    }
}

/// A store that cannot save ends `run` before the event is handled, as a raising `set_offset` ends Python's poller.
#[tokio::test]
async fn a_store_that_cannot_save_ends_run_before_the_event() {
    let http = Arc::new(ScriptedHttp::new());
    let clock = Arc::new(ManualClock::new());
    let cfg = TelegramConfig::default();
    let ch = TelegramChannel::new(
        "555:T",
        &cfg,
        Api::new("555:T", http.clone(), clock.clone()),
        clock,
        Arc::new(RefusingStore),
    );
    start(&http);
    http.ok(json!([msg(5, "x")]));
    let (inbox, cancel) = collector(&Arc::new(MemoryOffsets::default()), 1);
    let e = ch.run(inbox.clone(), cancel).await.unwrap_err();
    assert_eq!(e.kind, ErrorKind::Other);
    assert_eq!(
        e.to_string(),
        "getUpdates: the offset could not be saved: disk full"
    );
    assert!(inbox.seen.lock().unwrap().is_empty());
}

#[tokio::test]
async fn get_me_failing_is_the_error_of_run() {
    let (http, clock, _offsets, ch) = rig();
    for _ in 0..5 {
        http.fail(NetworkKind::Connect);
    }
    let (stop, cancel): (CancelHandle, Cancel) = cancel_pair();
    let inbox = Arc::new(Collect {
        seen: Mutex::new(vec![]),
        offsets: Arc::new(MemoryOffsets::default()),
        offset_at_event: Mutex::new(vec![]),
        stop,
        after: 1,
    });
    let e = ch.run(inbox, cancel).await.unwrap_err();
    assert_eq!(e.kind, ErrorKind::Transient);
    assert_eq!(e.to_string(), "getMe: network error: connection failed");
    assert_eq!(
        clock.seconds(),
        vec![2.0, 4.0, 8.0, 16.0],
        "getMe retries as any call does"
    );
}

/// A handler that never finishes (a long `/cancel` wait, a slow send) must not keep the poller alive past a stop, and
/// the updates after it in the same batch are neither handled nor acknowledged (Python cancels the poller task).
struct Stuck {
    seen: Mutex<usize>,
    stop: CancelHandle,
}

impl Inbox for Stuck {
    fn on_event<'a>(&'a self, _ev: Inbound) -> Fut<'a, ()> {
        Box::pin(async move {
            *self.seen.lock().unwrap() += 1;
            self.stop.cancel();
            std::future::pending::<()>().await;
        })
    }

    fn commands(&self) -> Vec<BotCommand> {
        vec![]
    }
}

#[tokio::test]
async fn a_stop_ends_the_poller_in_the_middle_of_a_batch() {
    let (http, _clock, offsets, ch) = rig();
    start(&http);
    http.ok(json!([msg(10, "a"), msg(11, "b"), msg(12, "c")]));
    let (stop, cancel) = cancel_pair();
    let inbox = Arc::new(Stuck {
        seen: Mutex::new(0),
        stop,
    });
    tokio::time::timeout(Duration::from_secs(5), ch.run(inbox.clone(), cancel))
        .await
        .expect("the poller ends at the stop")
        .unwrap();
    assert_eq!(
        *inbox.seen.lock().unwrap(),
        1,
        "the later updates are not handled"
    );
    assert_eq!(
        offsets.get(),
        Some(11),
        "the handled one was saved first, the others not"
    );
}
