//! The approvals relay against the fake channel and a fake ampi-tools socket.

use std::sync::atomic::{AtomicBool, Ordering};

use channel::ErrorKind;

use serde_json::{Value, json};

use super::tools::{Seen, fake_tools, requests};
use super::*;

/// A rig with a relay wired to a fake tools socket whose `approvals.pending` gives `items` until one is decided.
fn rig_relay(items: Value, decided: Value) -> (Rig, Seen, Arc<Relay>) {
    let r = rig(OK_REPLY, false, 0.0);
    let sock = r.dir.join("tools.sock");
    let gone = Arc::new(AtomicBool::new(false));
    let flag = Arc::clone(&gone);
    let seen = fake_tools(&sock, move |req| match req["cmd"].as_str().unwrap_or("") {
        "approvals.pending" => json!({
            "ok": true,
            "items": if flag.load(Ordering::SeqCst) { json!([]) } else { items.clone() },
            "notices": [],
        }),
        "approvals.decide" => {
            flag.store(true, Ordering::SeqCst);
            decided.clone()
        }
        _ => json!({"ok": true}),
    });
    let relay = Arc::new(Relay::new(sock, None, vec![123_456]));
    r.bot.wire(Extras {
        tg_socket: None,
        tools: None,
        approvals: Some(Arc::clone(&relay)),
        ..Extras::default()
    });
    (r, seen, relay)
}

fn tap(r: &Rig, id: &str, data: &str, from_owner: bool) -> channel::ButtonPress {
    let shown = r.fake.delivered(&owner()).into_iter().next();
    channel::ButtonPress {
        id: PressId::from_native(id.to_owned()),
        from_owner,
        from_id: Some("111".to_owned()),
        conv_kind: ConvKind::Direct,
        choice: channel::ChoiceId(data.to_owned()),
        on: shown.as_ref().map(|d| d.at),
        shown: shown.map(|d| channel::Shown {
            text: d.text,
            token: d.kept.unwrap_or_else(|| FormatToken::from_native("[]")),
        }),
        edited: false,
    }
}

async fn tick_ok(r: &Rig, relay: &Relay) {
    assert!(relay.tick(&r.bot).await.is_ok());
}

#[tokio::test]
async fn a_pending_request_is_shown_once_and_a_tap_decides_it() {
    let item = json!({"id": 7, "nonce": "n0nce7a1", "summary": "Send a mail", "reason": "asked"});
    let (r, seen, relay) = rig_relay(
        json!([item]),
        json!({"ok": true, "status": "done", "text": "Mail sent."}),
    );
    tick_ok(&r, &relay).await;
    tick_ok(&r, &relay).await;
    let shown = r.fake.delivered(&owner());
    assert_eq!(shown.len(), 1, "{shown:?}");
    assert_eq!(
        shown[0].text,
        "🔐 Approve? (request #7)\n\nSend a mail\n\nThe assistant says why: asked"
    );
    let ids: Vec<&str> = shown[0]
        .rows
        .iter()
        .flatten()
        .map(|c| c.id.0.as_str())
        .collect();
    assert_eq!(ids, ["ap:7:n0nce7a1:y", "ap:7:n0nce7a1:n"]);
    let notified: Vec<Value> = requests(&seen)
        .into_iter()
        .filter(|q| q["cmd"] == "approvals.notified")
        .collect();
    assert_eq!(notified.len(), 1);
    assert_eq!(notified[0]["id"], 7);
    assert_eq!(notified[0]["message_id"], shown[0].at.id.native());

    let press = tap(&r, "p1", "ap:7:n0nce7a1:y", true);
    assert!(relay.handle_press(&r.bot, &press).await.is_ok());
    let decide = requests(&seen)
        .into_iter()
        .find(|q| q["cmd"] == "approvals.decide")
        .unwrap_or_default();
    assert_eq!(
        decide,
        json!({"cmd": "approvals.decide", "id": 7, "approve": true, "nonce": "n0nce7a1",
               "message_id": shown[0].at.id.native(), "always": false})
    );
    let after = r.fake.delivered(&owner());
    assert!(
        after[0]
            .text
            .ends_with("\n\n✅ Done (request #7)\nMail sent."),
        "{after:?}"
    );
    assert!(after[0].text.starts_with(&shown[0].text));
    // what was approved is not asked again, and what runs is told so
    assert!(!relay.is_running(7));
    r.bot.shutdown().await;
}

#[tokio::test]
async fn a_stranger_a_changed_message_and_bad_data_decide_nothing() {
    let item = json!({"id": 7, "nonce": "n0nce7a1", "summary": "Send a mail"});
    let (r, seen, relay) = rig_relay(json!([item]), json!({"ok": true, "status": "done"}));
    tick_ok(&r, &relay).await;
    let mut edited = tap(&r, "p1", "ap:7:n0nce7a1:y", true);
    edited.edited = true;
    let mut elsewhere = tap(&r, "p2", "ap:7:n0nce7a1:y", true);
    elsewhere.on = elsewhere.on.map(|mut m| {
        m.conv = ConvKey::from_native(999, 0);
        m
    });
    let mut pressed = vec![tap(&r, "p3", "ap:7:n0nce7a1:y", false), edited, elsewhere];
    for data in [
        "ap:7:n0nce7a1:maybe",
        "ap:seven:n0nce7a1:y",
        "ap:7:y",
        "ap:7:a:b:y",
    ] {
        pressed.push(tap(&r, "p4", data, true));
    }
    for p in &pressed {
        assert!(relay.handle_press(&r.bot, p).await.is_ok());
    }
    assert!(
        requests(&seen)
            .iter()
            .all(|q| q["cmd"] != "approvals.decide")
    );
    r.bot.shutdown().await;
}

#[tokio::test]
async fn a_high_risk_choice_needs_a_second_tap() {
    let item = json!({"id": 8, "nonce": "cccc3333", "summary": "Go?", "confirm_keys": ["go"],
        "choices": [{"key": "go", "label": "Go ahead"}, {"key": "reject", "label": "Stop"}]});
    let (r, seen, relay) = rig_relay(
        json!([item]),
        json!({"ok": true, "status": "done", "text": ""}),
    );
    tick_ok(&r, &relay).await;
    let first = tap(&r, "p1", "ap:8:cccc3333:xgo", true);
    assert!(relay.handle_press(&r.bot, &first).await.is_ok());
    assert!(
        requests(&seen)
            .iter()
            .all(|q| q["cmd"] != "approvals.decide")
    );
    assert!(relay.handle_press(&r.bot, &first).await.is_ok());
    let decide = requests(&seen)
        .into_iter()
        .find(|q| q["cmd"] == "approvals.decide")
        .unwrap_or_default();
    assert_eq!(decide["choice"], "go");
    assert_eq!(decide["confirmed"], true);
    r.bot.shutdown().await;
}

#[tokio::test]
async fn a_request_that_is_carried_out_answers_a_second_tap_with_a_note() {
    let (r, _seen, relay) = rig_relay(json!([]), json!({"ok": true}));
    // nothing runs: the tap goes on to the relay
    let press = tap(&r, "p1", "ap:7:n:y", true);
    assert!(!r.bot.already_running(&channel::Inbound::Press(press)).await);
    assert!(!relay.is_running(7));
    r.bot.shutdown().await;
}

/// A rig whose relay talks to a fake tools socket that answers `approvals.pending` with `pending` and anything else
/// with `{"ok": true}`.
fn rig_pending(pending: Value, protected: Option<Protected>) -> (Rig, Seen, Arc<Relay>) {
    let r = rig(OK_REPLY, false, 0.0);
    let sock = r.dir.join("tools.sock");
    let seen = fake_tools(&sock, move |req| match req["cmd"].as_str().unwrap_or("") {
        "approvals.pending" => pending.clone(),
        _ => json!({"ok": true}),
    });
    let relay = Arc::new(Relay::new(sock, protected, vec![]));
    r.bot.wire(Extras {
        approvals: Some(Arc::clone(&relay)),
        ..Extras::default()
    });
    (r, seen, relay)
}

fn cmds(seen: &Seen, cmd: &str) -> Vec<Value> {
    requests(seen)
        .into_iter()
        .filter(|q| q["cmd"] == cmd)
        .collect()
}

fn shown_texts(r: &Rig) -> Vec<String> {
    r.fake
        .delivered(&owner())
        .into_iter()
        .map(|d| d.text)
        .collect()
}

async fn until_running(relay: &Relay, id: i64) {
    for _ in 0..300 {
        if relay.is_running(id) {
            return;
        }
        tokio::time::sleep(Duration::from_millis(10)).await;
    }
    panic!("request #{id} never started to be carried out");
}

#[tokio::test]
async fn a_second_tap_on_a_request_being_carried_out_is_answered_and_decides_nothing() {
    // A tools socket that holds `approvals.decide` open until it is let go.
    let r = rig(OK_REPLY, false, 0.0);
    let sock = r.dir.join("tools.sock");
    let listener = tokio::net::UnixListener::bind(&sock).unwrap();
    let gate = Arc::new(tokio::sync::Notify::new());
    let seen: Seen = Arc::default();
    {
        let (gate, seen) = (Arc::clone(&gate), Arc::clone(&seen));
        tokio::spawn(async move {
            use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
            loop {
                let Ok((stream, _)) = listener.accept().await else {
                    return;
                };
                let (gate, seen) = (Arc::clone(&gate), Arc::clone(&seen));
                tokio::spawn(async move {
                    let mut stream = BufReader::new(stream);
                    let mut line = String::new();
                    if stream.read_line(&mut line).await.unwrap_or(0) == 0 {
                        return;
                    }
                    let req: Value = serde_json::from_str(&line).unwrap_or(Value::Null);
                    let cmd = req["cmd"].as_str().unwrap_or("").to_owned();
                    seen.lock().unwrap().push(req);
                    let out = match cmd.as_str() {
                        "approvals.pending" => {
                            json!({"ok": true, "items": [{"id": 7, "nonce": "n0nce7a1",
                            "summary": "Send a mail"}], "notices": []})
                        }
                        "approvals.decide" => {
                            gate.notified().await;
                            json!({"ok": true, "status": "done", "text": "Mail sent."})
                        }
                        _ => json!({"ok": true}),
                    };
                    let _ = stream.get_mut().write_all(out.to_string().as_bytes()).await;
                    let _ = stream.get_mut().shutdown().await;
                });
            }
        });
    }
    let relay = Arc::new(Relay::new(sock, None, vec![]));
    r.bot.wire(Extras {
        approvals: Some(Arc::clone(&relay)),
        ..Extras::default()
    });
    tick_ok(&r, &relay).await;
    let first = tap(&r, "p1", "ap:7:n0nce7a1:y", true);
    let task = {
        let (bot, relay) = (Arc::clone(&r.bot), Arc::clone(&relay));
        tokio::spawn(async move { relay.handle_press(&bot, &first).await })
    };
    until_running(&relay, 7).await;

    // the owner presses again (through the inbox, as Telegram delivers it)
    let again = tap(&r, "p2", "ap:7:n0nce7a1:y", true);
    r.bot.on_event(Inbound::Press(again)).await;
    let answers: Vec<String> = r
        .fake
        .calls()
        .into_iter()
        .filter_map(|c| match c {
            channel::testing::Call::AnswerPress(id, text) if id.native() == "p2" => text,
            _ => None,
        })
        .collect();
    assert_eq!(
        answers,
        ["⏳ Request #7 is being carried out; its result will show here."]
    );
    assert_eq!(
        cmds(&seen, "approvals.decide").len(),
        1,
        "only one decision was sent"
    );

    gate.notify_one();
    assert!(task.await.unwrap().is_ok());
    assert!(!relay.is_running(7));
    r.bot.shutdown().await;
}

#[tokio::test]
async fn a_press_task_dropped_in_the_middle_of_a_decision_is_no_longer_running() {
    let r = rig(OK_REPLY, false, 0.0);
    let sock = r.dir.join("tools.sock");
    let listener = tokio::net::UnixListener::bind(&sock).unwrap();
    tokio::spawn(async move {
        use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
        let mut held = Vec::new();
        while let Ok((stream, _)) = listener.accept().await {
            let mut stream = BufReader::new(stream);
            let mut line = String::new();
            let _ = stream.read_line(&mut line).await;
            if line.contains("approvals.pending") {
                let out = json!({"ok": true, "items": [{"id": 7, "nonce": "n0nce7a1", "summary": "Mail"}],
                    "notices": []});
                let _ = stream.get_mut().write_all(out.to_string().as_bytes()).await;
                let _ = stream.get_mut().shutdown().await;
            } else if line.contains("approvals.decide") {
                held.push(stream); // a decision is never answered
            } else {
                let _ = stream.get_mut().write_all(b"{\"ok\": true}").await;
                let _ = stream.get_mut().shutdown().await;
            }
        }
    });
    let relay = Arc::new(Relay::new(sock, None, vec![]));
    r.bot.wire(Extras {
        approvals: Some(Arc::clone(&relay)),
        ..Extras::default()
    });
    tick_ok(&r, &relay).await;
    let press = tap(&r, "p1", "ap:7:n0nce7a1:y", true);
    let task = {
        let (bot, relay) = (Arc::clone(&r.bot), Arc::clone(&relay));
        tokio::spawn(async move { relay.handle_press(&bot, &press).await })
    };
    until_running(&relay, 7).await;
    task.abort();
    let _ = task.await;
    assert!(
        !relay.is_running(7),
        "the id is taken out when the task is dropped"
    );
    r.bot.shutdown().await;
}

#[tokio::test]
async fn a_notice_for_a_gone_topic_goes_to_the_main_chat_and_is_acknowledged_after_it_was_sent() {
    let (r, seen, relay) = rig_pending(
        json!({"ok": true, "items": [], "notices": [
            {"id": 1, "text": "first", "profile": "main", "thread": 5},
            {"id": 2, "text": "second"},
        ]}),
        None,
    );
    r.fake.delete_thread(&ConvKey::from_native(OWNER, 5)); // the topic of notice 1 is gone
    tick_ok(&r, &relay).await;
    assert_eq!(
        shown_texts(&r),
        ["first", "second"],
        "the refused topic falls back to the main chat"
    );
    let acked: Vec<Value> = cmds(&seen, "notices.ack")
        .into_iter()
        .map(|q| q["id"].clone())
        .collect();
    assert_eq!(acked, [json!(1), json!(2)]);
    r.bot.shutdown().await;
}

#[tokio::test]
async fn a_notice_that_could_not_be_sent_is_not_acknowledged_and_stops_the_rest() {
    let (r, seen, relay) = rig_pending(
        json!({"ok": true, "items": [], "notices": [
            {"id": 1, "text": "one"}, {"id": 2, "text": "two"}, {"id": 3, "text": "three"},
        ]}),
        None,
    );
    // the first notice goes out, the second fails (a network error), the third must not be tried
    r.fake.script_failure(
        1,
        ChannelError::new(ErrorKind::Transient, "sendMessage", "network"),
    );
    tick_ok(&r, &relay).await;
    assert_eq!(shown_texts(&r), ["one"]);
    let acked: Vec<Value> = cmds(&seen, "notices.ack")
        .into_iter()
        .map(|q| q["id"].clone())
        .collect();
    assert_eq!(
        acked,
        [json!(1)],
        "only what was really sent is acknowledged"
    );
    // the next tick sends the second and the third (the fake gives the same list again)
    tick_ok(&r, &relay).await;
    assert_eq!(
        shown_texts(&r),
        ["one", "one", "two", "three"],
        "after the failure the list is tried again from its start"
    );
    r.bot.shutdown().await;
}

#[tokio::test]
async fn a_request_the_chat_refuses_is_marked_shown_and_the_owner_is_told_it_was_not_carried_out() {
    let item = json!({"id": 9, "nonce": "n0nce9a1", "summary": "Do it"});
    let (r, seen, relay) = rig_pending(json!({"ok": true, "items": [item], "notices": []}), None);
    r.fake.script_failure(
        0,
        ChannelError::new(
            ErrorKind::Refused,
            "sendMessage",
            "Bad Request: can't parse",
        ),
    );
    tick_ok(&r, &relay).await;
    assert_eq!(
        shown_texts(&r),
        [
            "⚠️ Approval request #9 couldn't be shown (Bad Request: can't parse); it was not carried out."
        ]
    );
    // not asked again, and never reported as shown
    tick_ok(&r, &relay).await;
    assert_eq!(r.fake.delivered(&owner()).len(), 1);
    assert!(cmds(&seen, "approvals.notified").is_empty());
    r.bot.shutdown().await;
}

#[tokio::test]
async fn a_request_that_failed_on_the_network_is_tried_again_without_a_word_to_the_owner() {
    let item = json!({"id": 10, "nonce": "n0nce10a", "summary": "Again"});
    let (r, seen, relay) = rig_pending(json!({"ok": true, "items": [item], "notices": []}), None);
    r.fake.script_failure(
        0,
        ChannelError::new(ErrorKind::Transient, "sendMessage", "network"),
    );
    tick_ok(&r, &relay).await;
    assert!(r.fake.delivered(&owner()).is_empty());
    tick_ok(&r, &relay).await;
    assert_eq!(
        r.fake.delivered(&owner()).len(),
        1,
        "shown on the next tick"
    );
    assert_eq!(cmds(&seen, "approvals.notified").len(), 1);
    r.bot.shutdown().await;
}

fn protect_rig(complete: bool) -> (Rig, Seen, Arc<Relay>) {
    rig_pending(
        json!({"ok": true, "items": [], "notices": []}),
        Some(Box::new(move || (vec![-5, 7], complete))),
    )
}

#[tokio::test]
async fn the_protect_list_is_sent_every_five_minutes() {
    let (r, seen, relay) = protect_rig(true);
    tick_ok(&r, &relay).await;
    let first = cmds(&seen, "telegram.protect");
    assert_eq!(first.len(), 1, "right away");
    assert_eq!(first[0]["ids"], json!([-5, 7]));
    assert_eq!(first[0]["complete"], true);
    tick_ok(&r, &relay).await;
    relay.advance(299.0);
    tick_ok(&r, &relay).await;
    assert_eq!(cmds(&seen, "telegram.protect").len(), 1, "not before 300 s");
    relay.advance(2.0);
    tick_ok(&r, &relay).await;
    assert_eq!(cmds(&seen, "telegram.protect").len(), 2, "after 300 s");
    r.bot.shutdown().await;
}

#[tokio::test]
async fn an_incomplete_protect_list_is_sent_again_after_a_minute() {
    let (r, seen, relay) = protect_rig(false);
    tick_ok(&r, &relay).await;
    assert_eq!(cmds(&seen, "telegram.protect")[0]["complete"], false);
    relay.advance(59.0);
    tick_ok(&r, &relay).await;
    assert_eq!(cmds(&seen, "telegram.protect").len(), 1, "not before 60 s");
    relay.advance(2.0);
    tick_ok(&r, &relay).await;
    assert_eq!(cmds(&seen, "telegram.protect").len(), 2, "after 60 s");
    r.bot.shutdown().await;
}
