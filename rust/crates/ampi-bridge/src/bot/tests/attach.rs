//! Telegram's transcript of a voice or video message (through a fake tg-reader), and the files of a quoted message in a
//! protected chat.

use std::sync::atomic::{AtomicUsize, Ordering};

use channel::{Forward, ForwardOrigin, Quote, TranscriptCtx};
use serde_json::{Value, json};

use super::tools::{Seen, fake_tools, requests};
use super::*;

/// A fake tg-reader that answers its n-th request with `replies[n]` (the last one again after that).
fn fake_reader(r: &Rig, replies: Vec<Value>) -> (std::path::PathBuf, Seen) {
    let sock = r.dir.join("tg.sock");
    let n = AtomicUsize::new(0);
    let seen = fake_tools(&sock, move |_| {
        let i = n.fetch_add(1, Ordering::SeqCst).min(replies.len() - 1);
        replies[i].clone()
    });
    (sock, seen)
}

fn ctx(peer: Option<i64>, date: Option<i64>, duration: u32) -> TranscriptCtx {
    TranscriptCtx {
        peer,
        date,
        duration,
        kind: AttachmentKind::Voice,
    }
}

async fn transcript_of(replies: Vec<Value>) -> (String, Vec<Value>) {
    let r = rig(OK_REPLY, false, 0.0);
    let (sock, seen) = fake_reader(&r, replies);
    let got = r
        .bot
        .transcript(&ctx(Some(123_456), Some(1_700_000_000), 7), &sock)
        .await
        .unwrap_or_else(|e| panic!("{e}"));
    r.bot.shutdown().await;
    (got, requests(&seen))
}

#[tokio::test]
async fn a_finished_transcript_is_the_stripped_text_and_the_request_names_chat_date_and_duration() {
    let (got, asked) = transcript_of(vec![json!({"ok": true, "text": "  hello there \n"})]).await;
    assert_eq!(got, "Telegram's transcript: hello there");
    assert_eq!(
        asked,
        [json!({"cmd": "voice", "chat": 123_456, "date": 1_700_000_000, "duration": 7})]
    );
}

#[tokio::test]
async fn an_empty_or_missing_text_is_said_to_be_empty() {
    for reply in [
        json!({"ok": true, "text": "   "}),
        json!({"ok": true, "text": null}),
        json!({"ok": true}),
    ] {
        let (got, _) = transcript_of(vec![reply]).await;
        assert_eq!(got, "(Telegram's transcript is empty)");
    }
}

#[tokio::test]
async fn an_error_is_said_cut_to_300_characters_and_without_one_it_is_failed() {
    let long = "e".repeat(400);
    let (got, _) = transcript_of(vec![json!({"ok": false, "error": long})]).await;
    assert_eq!(got, format!("(no transcript: {})", "e".repeat(300)));
    for reply in [json!({"ok": false}), json!({"ok": false, "error": ""})] {
        let (got, _) = transcript_of(vec![reply]).await;
        assert_eq!(got, "(no transcript: failed)");
    }
    // the reader is not running: its own message is the reason
    let r = rig(OK_REPLY, false, 0.0);
    let got = r
        .bot
        .transcript(&ctx(None, None, 0), &r.dir.join("none.sock"))
        .await
        .unwrap_or_default();
    assert!(
        got.starts_with("(no transcript: the Telegram reader isn't running"),
        "{got}"
    );
    r.bot.shutdown().await;
}

/// Pending answers are asked again every 3 s, for at most 60 s.
#[tokio::test(start_paused = true)]
async fn a_pending_transcript_is_asked_again_and_a_late_one_is_given_up() {
    let (got, asked) = transcript_of(vec![
        json!({"ok": true, "pending": true}),
        json!({"ok": true, "pending": true}),
        json!({"ok": true, "text": "done"}),
    ])
    .await;
    assert_eq!(got, "Telegram's transcript: done");
    assert_eq!(asked.len(), 3);

    let (got, asked) = transcript_of(vec![json!({"ok": true, "pending": true})]).await;
    assert_eq!(
        got,
        "(no transcript: Telegram hadn't finished it after 60 s)"
    );
    // asked at 0, 3, .. 60 s: the next poll would end after the 60 s
    assert_eq!(asked.len(), 21);
}

#[tokio::test]
async fn a_voice_message_gets_its_transcript_under_the_saved_file_in_the_prompt() {
    let r = rig(
        &format!("cat > \"$PWD/prompt.txt\"; {OK_REPLY}"),
        false,
        0.0,
    );
    let (sock, _seen) = fake_reader(&r, vec![json!({"ok": true, "text": "buy milk"})]);
    r.bot.wire(Extras {
        tg_socket: Some(sock),
        ..Extras::default()
    });
    let mut m = message(OWNER, 0, 1, "", true);
    m.attachments = vec![Attachment {
        kind: AttachmentKind::Voice,
        name: "voice_x.ogg".to_owned(),
        size: Some(10),
        duration: Some(3),
        handle: AttachmentHandle::from_native("h"),
        transcript: Some(ctx(Some(123_456), Some(1_700_000_000), 3)),
    }];
    r.bot.on_event(Inbound::Message(Box::new(m))).await;
    assert_eq!(texts(&r, &owner(), 1, 10).await.len(), 1);
    let prompt =
        std::fs::read_to_string(r.dir.join("workspace").join("prompt.txt")).unwrap_or_default();
    assert!(
        prompt.ends_with("_voice_x.ogg (voice message)\n  Telegram's transcript: buy milk"),
        "{prompt}"
    );
    r.bot.shutdown().await;
}

// --- the files of a quoted message in a protected chat -------------------------------------------------------------

fn old_photo() -> Attachment {
    Attachment {
        kind: AttachmentKind::Image,
        name: "old.jpg".to_owned(),
        size: Some(10),
        duration: None,
        handle: AttachmentHandle::from_native("old"),
        transcript: None,
    }
}

fn quote(tweak: impl FnOnce(&mut Quote)) -> Quote {
    let mut q = Quote {
        id: MessageId::from_native(50),
        text: "see this".to_owned(),
        forward: None,
        attachments: vec![old_photo()],
        sent_at: Some(1_699_999_000),
        conv_kind: ConvKind::Direct,
        from_bot: false,
        from_own_bot: false,
        starts_topic: false,
        is_thread_root: false,
    };
    tweak(&mut q);
    q
}

/// The prompt of a message that tags Ampi and quotes `q`, in a chat that is protected or not.
async fn prompt_quoting(q: Quote, protect: bool) -> String {
    let r = rig(
        &format!("cat > \"$PWD/prompt.txt\"; {OK_REPLY}"),
        false,
        0.0,
    );
    if protect {
        say(&r, OWNER, 0, 1, "/protect").await;
        texts(&r, &owner(), 1, 5).await;
    }
    let mut m = message(OWNER, 0, 3, "@fake_bot look", true);
    m.mentions_me = true;
    m.reply = Some(q);
    r.bot.on_event(Inbound::Message(Box::new(m))).await;
    let want = if protect { 2 } else { 1 };
    assert_eq!(texts(&r, &owner(), want, 15).await.len(), want);
    let prompt =
        std::fs::read_to_string(r.dir.join("workspace").join("prompt.txt")).unwrap_or_default();
    r.bot.shutdown().await;
    prompt
}

#[tokio::test]
async fn the_files_of_a_quoted_message_are_saved_in_a_protected_chat() {
    let prompt = prompt_quoting(quote(|_| {}), true).await;
    assert!(prompt.starts_with("[Replying to: see this]\n\n@fake_bot look\n\n[Attachments saved in your working directory:]\n- inbox/"), "{prompt}");
    assert!(prompt.ends_with("_old.jpg (image)"), "{prompt}");
}

#[tokio::test]
async fn the_files_of_a_quoted_message_are_not_fetched_in_an_unprotected_chat() {
    // (they were fetched when they came, if they were for Ampi)
    let prompt = prompt_quoting(quote(|_| {}), false).await;
    assert!(!prompt.contains("Attachments"), "{prompt}");
}

#[tokio::test]
async fn the_files_of_ampis_own_bot_are_not_fetched_from_a_quote() {
    let prompt = prompt_quoting(quote(|q| q.from_own_bot = true), true).await;
    assert!(!prompt.contains("Attachments"), "{prompt}");
}

#[tokio::test]
async fn the_files_of_a_withheld_forward_are_not_fetched_from_a_quote() {
    let fwd = |origin| Forward {
        note: "[Forwarded from someone]".to_owned(),
        origin,
    };
    for origin in [
        ForwardOrigin::Unknown,
        ForwardOrigin::User { own_bot: true },
    ] {
        let prompt = prompt_quoting(quote(|q| q.forward = Some(fwd(origin))), true).await;
        assert!(!prompt.contains("Attachments"), "{origin:?}: {prompt}");
    }
}
