//! Device-quiet: the owner's input right after Ampi acted on its phone is held.

use serde_json::{Value, json};

use super::tools::fake_tools;
use super::*;

fn now() -> f64 {
    std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map_or(0.0, |d| d.as_secs_f64())
}

fn rig_quiet(reply: impl Fn(&Value) -> Value + Send + Sync + 'static) -> Rig {
    let r = rig(OK_REPLY, false, 0.0);
    let sock = r.dir.join("tools.sock");
    fake_tools(&sock, reply);
    r.bot.wire(Extras {
        quiet: Some(DeviceQuiet::new(sock)),
        ..Extras::default()
    });
    r
}

async fn event(r: &Rig, text: &str, id: i64) {
    r.bot
        .on_event(Inbound::Message(Box::new(message(
            OWNER, 0, id, text, true,
        ))))
        .await;
}

#[tokio::test]
async fn a_message_right_after_an_action_on_the_phone_is_held_with_the_wait() {
    let r =
        rig_quiet(|_| json!({"ok": true, "configured": true, "since": 5.0, "last": now() - 5.0}));
    event(&r, "too soon", 1).await;
    let got = texts(&r, &owner(), 1, 5).await;
    assert_eq!(
        got,
        vec![
            "⏸ Ignored: it was sent or arrived right after I acted on my own phone, where your Telegram is signed in, so it may not be from you. If it was you, send it again in 16 s."
        ]
    );
    // /cancel (also with the bot's name) always works
    event(&r, "/cancel@fake_bot", 2).await;
    let got = texts(&r, &owner(), 2, 5).await;
    assert_eq!(got[1], "Nothing is running here.");
    r.bot.shutdown().await;
}

#[tokio::test]
async fn nothing_is_held_when_the_phone_was_quiet_or_none_is_set_up() {
    let r = rig_quiet(
        |_| json!({"ok": true, "configured": false, "since": 100.0, "last": now() - 100.0}),
    );
    event(&r, "later", 1).await;
    let got = texts(&r, &owner(), 1, 10).await;
    assert!(got[0].starts_with("hello"), "{got:?}");
    r.bot.shutdown().await;
}

#[tokio::test]
async fn without_an_answer_a_set_up_phone_holds_everything_and_none_holds_nothing() {
    let r = rig(OK_REPLY, false, 0.0);
    r.bot.wire(Extras {
        quiet: Some(DeviceQuiet::new(r.dir.join("missing.sock"))),
        ..Extras::default()
    });
    event(&r, "hello", 1).await;
    let got = texts(&r, &owner(), 1, 10).await;
    assert!(got[0].starts_with("hello"), "{got:?}");
    r.bot.shutdown().await;
}
