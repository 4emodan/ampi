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
    offsets.set(77);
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
