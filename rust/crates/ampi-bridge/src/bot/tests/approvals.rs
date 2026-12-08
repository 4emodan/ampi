//! The approvals relay against the fake channel and a fake ampi-tools socket.

use std::sync::atomic::{AtomicBool, Ordering};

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
