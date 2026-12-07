//! The conformance suite: the behaviour any [`Channel`] must have, as functions that take a [`Rig`] (S16, 19.8).
//!
//! A `Rig` is the other side of the channel under test: it builds the channel, can show what the "platform"
//! holds, script a failure, and make events arrive. [`crate::testing::FakeRig`] is the rig of [`crate::testing::FakeChannel`];
//! `channel-telegram` has one over an in-process fake Bot API. Each test builds a fresh rig:
//!
//! ```ignore
//! conformance::run_all(|| async { MyRig::new().await }).await;
//! ```
//!
//! The suite asserts only what S16 says about the trait. It never looks at platform formatting.

use std::future::Future;
use std::sync::Arc;

use crate::channel::Channel;
use crate::content::Content;
use crate::error::{ChannelError, ErrorKind};
use crate::helpers::fallback_main;
use crate::ids::{Choice, ConvKey, MessageRef};
use crate::inbound::{ConvKind, Inbound};
use crate::testing::fake::Delivered;

/// The other side of a channel under test.
#[allow(async_fn_in_trait)]
pub trait Rig {
    /// The channel under test, already running (`run` started with an inbox the rig reads).
    fn channel(&self) -> Arc<dyn Channel>;
    /// The most code points a chunk of `send_chunked` may hold (the channel's `CHUNK_LIMIT`).
    fn chunk_limit(&self) -> usize;
    /// The live messages of a conversation, oldest first, as the platform shows them.
    fn delivered(&self, to: &ConvKey) -> Vec<Delivered>;
    /// After `ok_sends` more successful sends, the next one fails with a [`ErrorKind::Denied`] error
    /// (Telegram: 403); later ones succeed.
    fn script_failure(&self, ok_sends: usize);
    /// A thread of the owner's chat that exists.
    fn thread(&self) -> ConvKey;
    /// A thread of the owner's chat that no longer exists: sending to it must be [`ErrorKind::Refused`].
    fn gone_thread(&self) -> ConvKey;
    /// The owner (or, with `from_owner` false, a stranger) taps a button of message `on`.
    async fn press(&self, on: &MessageRef, choice: &str, from_owner: bool);
    /// The owner (or a stranger) writes `text` in the owner's conversation.
    async fn say(&self, from_owner: bool, text: &str);
    /// The next event the channel delivered, waiting a little; `None` if none came.
    async fn next_event(&self) -> Option<Inbound>;
}

/// Runs every test with a fresh rig each. Panics (an assertion) on the first failure, naming the test.
pub async fn run_all<R, Fut>(mut make: impl FnMut() -> Fut)
where
    R: Rig,
    Fut: Future<Output = R>,
{
    chunked_short_is_one_message(&make().await).await;
    chunked_markdown_is_sent(&make().await).await;
    chunked_blank_sends_nothing(&make().await).await;
    chunked_long_splits_in_order(&make().await).await;
    chunked_failure_keeps_what_was_sent(&make().await).await;
    exact_is_not_stripped_or_split(&make().await).await;
    exact_to_a_gone_thread_is_refused(&make().await).await;
    fallback_reaches_the_main_conversation(&make().await).await;
    choices_are_one_message_and_come_back(&make().await).await;
    choices_pass_ids_through_untouched(&make().await).await;
    a_press_of_a_stranger_says_so(&make().await).await;
    edit_replaces_text_and_removes_buttons(&make().await).await;
    delete_removes_the_message(&make().await).await;
    errors_display_as_method_and_description(&make().await).await;
    inbound_text_says_who_and_where(&make().await).await;
    small_calls_work(&make().await).await;
    new_thread_is_a_thread_of_the_chat(&make().await).await;
}

fn must<T>(r: Result<T, ChannelError>, what: &str) -> T {
    match r {
        Ok(v) => v,
        Err(e) => panic!("conformance: {what} failed: {e}"),
    }
}

fn squash(s: &str) -> String {
    s.chars().filter(|c| !c.is_whitespace()).collect()
}

/// A short text is one message at the conversation it was sent to.
pub async fn chunked_short_is_one_message<R: Rig>(rig: &R) {
    let ch = rig.channel();
    let to = ch.owner_conversation();
    let sent = must(
        ch.send_chunked(&to, Content::Plain("hello there".to_owned()))
            .await
            .map_err(|e| e.error),
        "send_chunked",
    );
    assert_eq!(sent.len(), 1, "a short text is one chunk");
    assert_eq!(sent[0].at.conv, to);
    assert!(
        !sent[0].text.is_empty(),
        "Sent.text is the echo or the chunk, never empty"
    );
    let held = rig.delivered(&to);
    assert_eq!(held.len(), 1);
    assert_eq!(held[0].at, sent[0].at);
    assert_eq!(held[0].text, "hello there");
}

/// Markdown is accepted (what the platform shows of it is its business).
pub async fn chunked_markdown_is_sent<R: Rig>(rig: &R) {
    let ch = rig.channel();
    let to = ch.owner_conversation();
    for links in [true, false] {
        let c = Content::Markdown {
            text: "**bold** and `code` and [a link](https://example.com/x)".to_owned(),
            links,
        };
        let sent = must(
            ch.send_chunked(&to, c).await.map_err(|e| e.error),
            "send_chunked markdown",
        );
        assert_eq!(sent.len(), 1);
    }
    assert_eq!(rig.delivered(&to).len(), 2);
}

/// Text that is empty after stripping sends nothing and is not an error (`split_markdown` returns `[]`).
pub async fn chunked_blank_sends_nothing<R: Rig>(rig: &R) {
    let ch = rig.channel();
    let to = ch.owner_conversation();
    for text in ["", "  \n\t ", "\n\n"] {
        let sent = must(
            ch.send_chunked(&to, Content::Plain(text.to_owned()))
                .await
                .map_err(|e| e.error),
            "send_chunked blank",
        );
        assert!(sent.is_empty(), "{text:?}");
    }
    assert!(rig.delivered(&to).is_empty());
}

/// A text over the limit goes out as several messages, in order, none empty, none over the limit, nothing lost.
pub async fn chunked_long_splits_in_order<R: Rig>(rig: &R) {
    let ch = rig.channel();
    let to = ch.owner_conversation();
    let limit = rig.chunk_limit();
    let mut text = String::new();
    let mut n = 0;
    while text.chars().count() < limit * 2 + 200 {
        text.push_str(&format!("line {n:05} of the long reply with a few words\n"));
        n += 1;
    }
    let sent = must(
        ch.send_chunked(&to, Content::Plain(text.clone()))
            .await
            .map_err(|e| e.error),
        "send_chunked long",
    );
    assert!(
        sent.len() >= 3,
        "{} chunks for {} code points",
        sent.len(),
        text.chars().count()
    );
    let held = rig.delivered(&to);
    assert_eq!(held.len(), sent.len());
    for (s, h) in sent.iter().zip(&held) {
        assert_eq!(s.at, h.at, "returned in the order sent");
        assert!(!h.text.trim().is_empty());
        assert!(h.text.chars().count() <= limit, "a chunk over the limit");
    }
    assert!(held.windows(2).all(|w| w[0].at.id != w[1].at.id));
    let all: String = held.iter().map(|h| h.text.as_str()).collect();
    assert_eq!(squash(&all), squash(&text), "nothing lost, nothing added");
}

/// When a later chunk fails, the chunks already sent come back with the error (S16, A2).
pub async fn chunked_failure_keeps_what_was_sent<R: Rig>(rig: &R) {
    let ch = rig.channel();
    let to = ch.owner_conversation();
    let limit = rig.chunk_limit();
    let mut text = String::new();
    let mut n = 0;
    while text.chars().count() < limit * 2 + 200 {
        text.push_str(&format!("line {n:05} of the long reply with a few words\n"));
        n += 1;
    }
    rig.script_failure(1);
    let Err(failed) = ch.send_chunked(&to, Content::Plain(text)).await else {
        panic!("conformance: the second chunk was scripted to fail");
    };
    assert_eq!(
        failed.sent.len(),
        1,
        "chunk 1 did go out and must be reported"
    );
    assert_eq!(failed.error.kind, ErrorKind::Denied);
    assert_eq!(rig.delivered(&to).len(), 1);
    assert_eq!(failed.sent[0].at, rig.delivered(&to)[0].at);
}

/// `send_exact` is one plain message, not stripped, not split, nothing formatted.
pub async fn exact_is_not_stripped_or_split<R: Rig>(rig: &R) {
    let ch = rig.channel();
    let to = ch.owner_conversation();
    let text = "  **not bold** <b>x</b> [a](https://e.com)  \n";
    let sent = must(ch.send_exact(&to, text).await, "send_exact");
    assert_eq!(rig.delivered(&to)[0].text, text);
    assert_eq!(sent.at, rig.delivered(&to)[0].at);
    let long = "y".repeat(3900);
    must(ch.send_exact(&to, &long).await, "send_exact of 3900");
    let held = rig.delivered(&to);
    assert_eq!(
        held.len(),
        2,
        "one message, however long (up to the platform's limit)"
    );
    assert_eq!(held[1].text, long);
}

/// A gone target is `Refused` (S16: "target gone" is `Refused`, so the topic fallbacks work).
pub async fn exact_to_a_gone_thread_is_refused<R: Rig>(rig: &R) {
    let ch = rig.channel();
    let gone = rig.gone_thread();
    let e = ch.send_exact(&gone, "x").await.err();
    assert_eq!(e.map(|e| e.kind), Some(ErrorKind::Refused));
    let e = ch
        .send_chunked(&gone, Content::Plain("x".to_owned()))
        .await
        .err();
    assert_eq!(e.map(|e| e.error.kind), Some(ErrorKind::Refused));
    let e = ch
        .send_choices(
            &gone,
            Content::Plain("x".to_owned()),
            &[vec![Choice::new("a", "A")]],
        )
        .await
        .err();
    assert_eq!(e.map(|e| e.kind), Some(ErrorKind::Refused));
}

/// `fallback_main` on a gone thread sends to the main conversation, once.
pub async fn fallback_reaches_the_main_conversation<R: Rig>(rig: &R) {
    let ch = rig.channel();
    let gone = rig.gone_thread();
    let main = ch.owner_conversation();
    let chan = ch.clone();
    let sent = must(
        fallback_main(&gone, move |k| {
            let chan = chan.clone();
            async move { chan.send_exact(&k, "to the main chat").await }
        })
        .await,
        "fallback_main",
    );
    assert_eq!(sent.at.conv, main);
    assert_eq!(rig.delivered(&main).len(), 1);
    assert!(rig.delivered(&gone).is_empty());
}

/// Choices are one message with the buttons; a tap comes back with the same id and the message it was under.
pub async fn choices_are_one_message_and_come_back<R: Rig>(rig: &R) {
    let ch = rig.channel();
    let to = ch.owner_conversation();
    let rows = vec![
        vec![
            Choice::new("ap:12:0123abcd:y", "Approve"),
            Choice::new("ap:12:0123abcd:n", "Reject"),
        ],
        vec![Choice::new("ap:12:0123abcd:a", "Always")],
    ];
    let sent = must(
        ch.send_choices(&to, Content::Plain("Approve?".to_owned()), &rows)
            .await,
        "send_choices",
    );
    let held = rig.delivered(&to);
    assert_eq!(held.len(), 1);
    assert_eq!(held[0].rows, rows, "buttons shown as given, in order");
    assert_eq!(held[0].text, "Approve?");
    rig.press(&sent.at, "ap:12:0123abcd:n", true).await;
    let Some(Inbound::Press(p)) = rig.next_event().await else {
        panic!("conformance: a tap must arrive as Inbound::Press");
    };
    assert_eq!(p.choice.0, "ap:12:0123abcd:n");
    assert!(p.from_owner);
    assert_eq!(p.on.map(|m| m.id), Some(sent.at.id));
    assert_eq!(p.on.map(|m| m.conv.native().0), Some(to.native().0));
    assert!(!p.edited);
    assert_eq!(p.conv_kind, ConvKind::Direct);
    assert_eq!(p.shown.as_ref().map(|s| s.text.as_str()), Some("Approve?"));
}

/// The channel does not change ids (no length check, no re-encoding): colons, digits, letters, up to 64 bytes.
pub async fn choices_pass_ids_through_untouched<R: Rig>(rig: &R) {
    let ch = rig.channel();
    let to = ch.owner_conversation();
    let id = format!("wt:{}:x:y{}", "0123456789", "a".repeat(64 - 17));
    assert_eq!(id.len(), 64);
    let sent = must(
        ch.send_choices(
            &to,
            Content::Plain("pick".to_owned()),
            &[vec![Choice::new(id.clone(), "One")]],
        )
        .await,
        "send_choices",
    );
    rig.press(&sent.at, &id, true).await;
    let Some(Inbound::Press(p)) = rig.next_event().await else {
        panic!("conformance: no press arrived");
    };
    assert_eq!(p.choice.0, id);
}

/// A tap by someone who is not the owner says `from_owner = false` and is still delivered (bot logic decides).
pub async fn a_press_of_a_stranger_says_so<R: Rig>(rig: &R) {
    let ch = rig.channel();
    let to = ch.owner_conversation();
    let sent = must(
        ch.send_choices(
            &to,
            Content::Plain("q".to_owned()),
            &[vec![Choice::new("pm:1:ab:y", "Y")]],
        )
        .await,
        "send_choices",
    );
    rig.press(&sent.at, "pm:1:ab:y", false).await;
    let Some(Inbound::Press(p)) = rig.next_event().await else {
        panic!("conformance: no press arrived");
    };
    assert!(!p.from_owner);
}

/// `edit` replaces the text and removes the buttons; an edited message is reported `edited` on a later tap's
/// press only if the platform says so (not asserted here).
pub async fn edit_replaces_text_and_removes_buttons<R: Rig>(rig: &R) {
    let ch = rig.channel();
    let to = ch.owner_conversation();
    let sent = must(
        ch.send_choices(
            &to,
            Content::Plain("before".to_owned()),
            &[vec![Choice::new("ap:1:ab:y", "Y")]],
        )
        .await,
        "send_choices",
    );
    must(ch.edit(&sent.at, "after the edit", None).await, "edit");
    let held = rig.delivered(&to);
    assert_eq!(held.len(), 1);
    assert_eq!(held[0].text, "after the edit");
    assert!(held[0].rows.is_empty(), "an edit removes the buttons");
    let gone = MessageRef {
        conv: to,
        id: crate::ids::MessageId::from_native(999_999),
    };
    assert!(
        ch.edit(&gone, "x", None).await.is_err(),
        "a message that does not exist cannot be edited"
    );
}

/// `delete` removes a message.
pub async fn delete_removes_the_message<R: Rig>(rig: &R) {
    let ch = rig.channel();
    let to = ch.owner_conversation();
    let sent = must(ch.send_exact(&to, "bye").await, "send_exact");
    must(ch.delete(&sent.at).await, "delete");
    assert!(rig.delivered(&to).is_empty());
}

/// `Display` is `"{method}: {description}"` (`telegram.py:24`).
pub async fn errors_display_as_method_and_description<R: Rig>(rig: &R) {
    let ch = rig.channel();
    let gone = rig.gone_thread();
    let Err(e) = ch.send_exact(&gone, "x").await else {
        panic!("conformance: a gone thread must fail");
    };
    assert_eq!(e.to_string(), format!("{}: {}", e.method, e.description));
    assert!(!e.method.is_empty() && !e.description.is_empty());
}

/// An inbound text names who wrote it and where, and does not strip it.
pub async fn inbound_text_says_who_and_where<R: Rig>(rig: &R) {
    let ch = rig.channel();
    let owner = ch.owner_conversation();
    rig.say(true, "  hello bot ").await;
    let Some(Inbound::Message(m)) = rig.next_event().await else {
        panic!("conformance: a text must arrive as Inbound::Message");
    };
    assert!(m.from_owner);
    assert_eq!(m.conv.kind, ConvKind::Direct);
    assert_eq!(m.conv.key, owner);
    assert_eq!(m.note_to.native().0, owner.native().0);
    assert_eq!(m.text, "  hello bot ", "unstripped");
    assert!(!m.text_is_caption);
    rig.say(false, "who am I").await;
    let Some(ev) = rig.next_event().await else {
        panic!("conformance: the stranger's message must arrive too");
    };
    assert!(!ev.from_owner());
}

/// The calls that return nothing: typing, answering a tap, a reaction, a file.
pub async fn small_calls_work<R: Rig>(rig: &R) {
    let ch = rig.channel();
    let to = ch.owner_conversation();
    must(ch.typing(&to).await, "typing");
    let sent = must(ch.send_exact(&to, "react to me").await, "send_exact");
    must(ch.react(&sent.at, "👍").await, "react");
    must(ch.react(&sent.at, "").await, "react (remove)");
    let sent2 = must(
        ch.send_choices(
            &to,
            Content::Plain("q".to_owned()),
            &[vec![Choice::new("pi:ab", "x")]],
        )
        .await,
        "send_choices",
    );
    rig.press(&sent2.at, "pi:ab", true).await;
    let Some(Inbound::Press(p)) = rig.next_event().await else {
        panic!("conformance: no press arrived");
    };
    must(
        ch.answer_press(&p.id, Some("Removed")).await,
        "answer_press with a text",
    );
    must(ch.answer_press(&p.id, None).await, "answer_press");
}

/// A new thread is in the same chat, is not the main conversation, and can be sent to.
pub async fn new_thread_is_a_thread_of_the_chat<R: Rig>(rig: &R) {
    let ch = rig.channel();
    let to = ch.owner_conversation();
    let t = must(ch.new_thread(&to, "A new topic").await, "new_thread");
    assert_eq!(t.native().0, to.native().0);
    assert!(!t.is_main());
    assert!(t.thread_label().is_some());
    must(
        ch.send_exact(&t, "in the thread").await,
        "send_exact to the new thread",
    );
    assert_eq!(rig.delivered(&t).len(), 1);
}
