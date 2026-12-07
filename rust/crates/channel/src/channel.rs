//! The [`Channel`] trait (S16, 19.4): everything bot logic needs from a chat platform, and nothing else.
//!
//! Boxed futures, no `async fn` in the trait and no `async-trait` (rule 8), so `Arc<dyn Channel>` works. Every
//! method is required: no capability flags and no `Unsupported`. A future channel that lacks one returns an error
//! and the gap is listed in S16, 19.9.

use std::future::Future;
use std::path::Path;
use std::pin::Pin;
use std::sync::Arc;

use tokio::sync::watch;

use crate::content::{Content, ReactionSet, SendFailed, Sent};
use crate::error::ChannelError;
use crate::ids::Choice;
use crate::ids::{BotCommand, ChannelId, ConvKey, MessageRef, PressId};
use crate::inbound::{Attachment, FormatToken, Inbound, TranscriptCtx};

/// A boxed future that borrows from `&'a self`.
pub type Fut<'a, T> = Pin<Box<dyn Future<Output = T> + Send + 'a>>;

/// A cancel token (S2: shutdown cancels through a token and awaits; it never aborts a task). Clone it freely.
#[derive(Clone)]
pub struct Cancel {
    rx: watch::Receiver<bool>,
    /// Keeps the sender alive for [`Cancel::never`].
    _keep: Option<Arc<watch::Sender<bool>>>,
}

/// The side that cancels. Dropping it cancels too, so that a task never outlives its owner unnoticed.
pub struct CancelHandle(watch::Sender<bool>);

/// A cancel token and the handle that fires it.
#[must_use]
pub fn cancel_pair() -> (CancelHandle, Cancel) {
    let (tx, rx) = watch::channel(false);
    (CancelHandle(tx), Cancel { rx, _keep: None })
}

impl CancelHandle {
    /// Cancels every clone of the token.
    pub fn cancel(&self) {
        self.0.send_replace(true);
    }
}

impl Cancel {
    /// A token that is never cancelled (tests).
    #[must_use]
    pub fn never() -> Self {
        let (tx, rx) = watch::channel(false);
        Self {
            rx,
            _keep: Some(Arc::new(tx)),
        }
    }

    /// Whether it was cancelled.
    #[must_use]
    pub fn is_cancelled(&self) -> bool {
        *self.rx.borrow() || self.rx.has_changed().is_err()
    }

    /// Completes when cancelled (or when the handle is dropped).
    pub async fn cancelled(&self) {
        let mut rx = self.rx.clone();
        // An error means the handle was dropped: that cancels too.
        let _ = rx.wait_for(|v| *v).await;
    }
}

/// Where a channel delivers what arrives. One event at a time: the channel awaits `on_event` before it asks for the
/// next update, and saves the poll cursor before it calls (S16, 19.6). The pre-filters of `bot.py:240-247` therefore
/// live in the bot's `on_event`, on the poll task.
pub trait Inbox: Send + Sync {
    /// Handles one event.
    fn on_event<'a>(&'a self, ev: Inbound) -> Fut<'a, ()>;

    /// The commands to announce when the channel connects (`COMMANDS`, `bot.py:60`; Telegram's `setMyCommands`,
    /// errors ignored, `bot.py:227-228`). (S16 has only `on_event` here; the list has to come from bot logic from
    /// somewhere, and the inbox is bot logic's side.)
    fn commands(&self) -> Vec<BotCommand>;
}

/// A chat platform.
///
/// **Three kinds of send, because Python has three** (S16, A1): [`Channel::send_chunked`] (`_send_text`,
/// `bot.py:969-983`), [`Channel::send_exact`] (a raw `send_message`, `approvals.py:181-187`, `info_ui.py:71`) and
/// [`Channel::send_choices`] (`send_buttons`).
pub trait Channel: Send + Sync {
    /// Which channel this is (`"telegram"`).
    fn id(&self) -> ChannelId;

    /// The bot's own name, known after connect (Telegram: `@username` without the `@`).
    fn self_name(&self) -> Option<String>;

    /// The owner's own conversation: Telegram's `min(owner_ids)` (`config.py:93`), main.
    fn owner_conversation(&self) -> ConvKey;

    /// The reactions on offer; `None` = no reactions (today's `hasattr(api, "set_message_reaction")` test,
    /// `bot.py:644`).
    fn reaction_set(&self) -> Option<&ReactionSet>;

    /// Connects (`getMe`, then announces the inbox's commands; errors of the second are ignored) and delivers events
    /// until `stop` fires or the channel fails. A poll failure is waited out (5 s) and retried, never returned.
    /// Returns `Err` only when it could not connect. Supervised by the bridge: if it ends, the bridge stops
    /// (`main.py:253-257`).
    fn run<'a>(&'a self, inbox: Arc<dyn Inbox>, stop: Cancel) -> Fut<'a, Result<(), ChannelError>>;

    /// `_send_text` (`bot.py:969-983`): split the content into chunks (also plain text; each chunk stripped,
    /// empties dropped), send each in order. Markdown chunks go out formatted; if the platform refuses a
    /// formatted chunk with a `Refused`, that chunk goes out as plain text; other errors stop the send. The chunks
    /// already sent are returned even on failure ([`SendFailed::sent`]). A [`Content::Card`] is sent as its
    /// `fallback`, plain.
    fn send_chunked<'a>(
        &'a self,
        to: &'a ConvKey,
        content: Content,
    ) -> Fut<'a, Result<Vec<Sent>, SendFailed>>;

    /// Exactly one message, plain, not split, not stripped, no formatting: approval notices (cut by `fit` first)
    /// and `/dashboard`.
    fn send_exact<'a>(
        &'a self,
        to: &'a ConvKey,
        text: &'a str,
    ) -> Fut<'a, Result<Sent, ChannelError>>;

    /// Exactly one message with buttons, never split. [`Content::Card`] is its styled form if short enough, else (or
    /// if the platform refuses it) its `fallback`; [`Content::Plain`] is plain; [`Content::Markdown`] is formatted
    /// and, if refused, plain (Python never sends that, so this is the natural reading).
    fn send_choices<'a>(
        &'a self,
        to: &'a ConvKey,
        content: Content,
        rows: &'a [Vec<Choice>],
    ) -> Fut<'a, Result<Sent, ChannelError>>;

    /// Replaces a message's text and removes its buttons (`editMessageText`); `keep` is the formatting of what
    /// the message showed, to keep it (`approvals.py:371-374`).
    fn edit<'a>(
        &'a self,
        at: &'a MessageRef,
        text: &'a str,
        keep: Option<&'a FormatToken>,
    ) -> Fut<'a, Result<(), ChannelError>>;

    /// Deletes a message. Two attempts (`telegram.py:146`).
    fn delete<'a>(&'a self, at: &'a MessageRef) -> Fut<'a, Result<(), ChannelError>>;

    /// Answers a button press, optionally with a short text (the platform limit is the caller's business:
    /// `bot.py:299` cuts to 190). One attempt.
    fn answer_press<'a>(
        &'a self,
        press: &'a PressId,
        text: Option<&'a str>,
    ) -> Fut<'a, Result<(), ChannelError>>;

    /// Shows "typing" in a conversation (bot logic repeats it every 4.5 s, `bot.py:826-830`). One attempt.
    fn typing<'a>(&'a self, to: &'a ConvKey) -> Fut<'a, Result<(), ChannelError>>;

    /// Sets one reaction on a message; `""` removes it. One attempt.
    fn react<'a>(&'a self, at: &'a MessageRef, emoji: &'a str)
    -> Fut<'a, Result<(), ChannelError>>;

    /// Sends a file; `as_photo` is bot logic's choice (`bot.py:1001`). One attempt, 300 s.
    fn send_file<'a>(
        &'a self,
        to: &'a ConvKey,
        path: &'a Path,
        as_photo: bool,
    ) -> Fut<'a, Result<(), ChannelError>>;

    /// Creates a new thread (a forum topic) in a chat and returns its conversation (`createForumTopic`; the title
    /// is cut to 128 characters, `telegram.py:150`).
    fn new_thread<'a>(
        &'a self,
        chat: &'a ConvKey,
        title: &'a str,
    ) -> Fut<'a, Result<ConvKey, ChannelError>>;

    /// Downloads an attachment to `dest` (through `<dest>.part`, then renamed; the parent directories are made).
    fn fetch<'a>(&'a self, a: &'a Attachment, dest: &'a Path) -> Fut<'a, Result<(), ChannelError>>;

    /// The platform's own transcript of a voice or video message (Telegram: asked of tg-reader, the owner's account
    /// as a tool, `bot.py:928-944`), as the text Python puts in the prompt (`Telegram's transcript: ..`, or a
    /// `(no transcript: ..)` line). `None` if the channel has no such thing.
    fn transcript<'a>(
        &'a self,
        at: &'a TranscriptCtx,
        a: &'a Attachment,
    ) -> Fut<'a, Option<String>>;
}
