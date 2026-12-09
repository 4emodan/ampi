//! Device-quiet: the owner's input right after Ampi acted on its phone is held.

use serde_json::{Value, json};

use super::tools::fake_tools;
use super::*;
use crate::bot::quiet::is_reject;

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
async fn without_an_answer_and_no_phone_set_up_nothing_is_held() {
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

/// The first answer says a phone is set up and quiet; later ones are `ok: false` (the tools cannot say).
fn rig_phone_then_silence() -> Rig {
    let asked = std::sync::atomic::AtomicBool::new(false);
    rig_quiet(move |_| {
        if asked.swap(true, std::sync::atomic::Ordering::SeqCst) {
            json!({"ok": false, "error": "busy"})
        } else {
            json!({"ok": true, "configured": true, "since": 500.0, "last": now() - 500.0})
        }
    })
}

#[tokio::test]
async fn a_set_up_phone_holds_everything_without_an_answer_but_not_cancel() {
    let r = rig_phone_then_silence();
    event(&r, "first", 1).await; // answered: the phone was quiet, so it runs
    let got = texts(&r, &owner(), 1, 10).await;
    assert!(got[0].starts_with("hello"), "{got:?}");
    event(&r, "second", 2).await; // no answer now, and a phone is set up: held, told to wait the whole time
    let got = texts(&r, &owner(), 2, 5).await;
    assert_eq!(
        got[1],
        "⏸ Ignored: it was sent or arrived right after I acted on my own phone, where your Telegram is signed in, so it may not be from you. If it was you, send it again in 21 s."
    );
    event(&r, "/cancel", 3).await;
    let got = texts(&r, &owner(), 3, 5).await;
    assert_eq!(got[2], "Nothing is running here.");
    r.bot.shutdown().await;
}

#[tokio::test]
async fn a_button_is_held_the_same_way_and_the_answer_is_cut_to_190_characters() {
    let r = rig_phone_then_silence();
    event(&r, "first", 1).await;
    let _ = texts(&r, &owner(), 1, 10).await;
    let shown = r.fake.delivered(&owner()).into_iter().next().unwrap();
    let press = |id: &str, data: &str| channel::ButtonPress {
        id: PressId::from_native(id.to_owned()),
        from_owner: true,
        from_id: Some("111".to_owned()),
        conv_kind: ConvKind::Direct,
        choice: channel::ChoiceId(data.to_owned()),
        on: Some(shown.at),
        shown: None,
        edited: false,
    };
    r.bot
        .on_event(Inbound::Press(press("held", "ap:7:abc:y")))
        .await;
    let answer = |id: &str| {
        r.fake.calls().into_iter().find_map(|c| match c {
            channel::testing::Call::AnswerPress(p, text) if p.native() == id => Some(text),
            _ => None,
        })
    };
    let held = answer("held").flatten().unwrap_or_default();
    assert!(held.starts_with("⏸ Ignored: "), "{held}");
    assert!(held.chars().count() <= 190);
    // rejecting only ever stops something: it is not held (it reaches the approvals, which are not wired here, and
    // is answered as an unported button, never with the note)
    for (i, data) in ["ap:7:abc:n", "ap:7:abc:xreject"].into_iter().enumerate() {
        let id = format!("rej{i}");
        r.bot.on_event(Inbound::Press(press(&id, data))).await;
        let said = answer(&id).flatten().unwrap_or_default();
        assert!(!said.starts_with("⏸"), "{data}: {said}");
    }
    r.bot.shutdown().await;
}

#[test]
fn only_rejecting_is_exempt_from_the_hold() {
    for yes in ["ap:7:abc:n", "ap:12:n0nce7a1:n", "ap:7:abc:xreject"] {
        assert!(is_reject(yes), "{yes}");
    }
    for no in [
        "ap:7:abc:y",
        "ap:7:abc:a",
        "ap:7:abc:xgo",
        "ap:7:abc:xrejected",
        "ap:7:abc:nn",
        "ap:x:abc:n",
        "ap:7:n",
        "xap:7:abc:n",
        "ap:7:abc:n ",
    ] {
        assert!(!is_reject(no), "{no}");
    }
}
