//! `FakeChannel`: an in-process [`Channel`] that records every call and answers from a script (S16, 19.4). It is a
//! real second implementation of the trait, so that bot logic is tested against the seam and not against Telegram,
//! and it runs the conformance suite ([`super::conformance`]) like any other channel.
//!
//! Behaviour (what the scripts and the rig below rely on): every conversation exists unless
//! [`FakeChannel::delete_thread`] removed it (a send to a missing thread is `Refused`, as Telegram's 400); message
//! ids count up from 1 per fake; `send_chunked` splits at [`FakeChannel::chunk_limit`] code points, preferring line
//! breaks; a send fails when [`FakeChannel::script_failure`] says so.

use std::collections::{BTreeSet, VecDeque};
use std::path::{Path, PathBuf};
use std::sync::{Arc, Mutex, MutexGuard, PoisonError};

use tokio::sync::mpsc;

use crate::channel::{Cancel, Channel, Fut, Inbox};
use crate::content::{Content, ReactionSet, SendFailed, Sent};
use crate::error::{ChannelError, ErrorKind};
use crate::ids::{ChannelId, Choice, ConvKey, MessageId, MessageRef, PressId};
use crate::inbound::{
    Attachment, ButtonPress, ConvKind, FormatToken, Inbound, Shown, TranscriptCtx,
};

/// A message the fake holds (what the "platform" shows).
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Delivered {
    /// Where it is.
    pub at: MessageRef,
    /// Its text now (after an edit, the edited text).
    pub text: String,
    /// Its buttons (empty after an edit).
    pub rows: Vec<Vec<Choice>>,
    /// Set for a file.
    pub file: Option<DeliveredFile>,
    /// It was edited.
    pub edited: bool,
    /// The formatting kept by the last edit.
    pub kept: Option<FormatToken>,
}

/// A file message.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct DeliveredFile {
    /// The file's name.
    pub name: String,
    /// Sent as a photo.
    pub as_photo: bool,
    /// Its size.
    pub len: u64,
}

/// One call, as the fake recorded it.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Call {
    /// `run` connected and announced these commands.
    Connected(Vec<String>),
    /// `send_chunked`.
    SendChunked(ConvKey, Content),
    /// `send_exact`.
    SendExact(ConvKey, String),
    /// `send_choices`.
    SendChoices(ConvKey, Content, Vec<Vec<Choice>>),
    /// `edit`.
    Edit(MessageRef, String, Option<FormatToken>),
    /// `delete`.
    Delete(MessageRef),
    /// `answer_press`.
    AnswerPress(PressId, Option<String>),
    /// `typing`.
    Typing(ConvKey),
    /// `react`.
    React(MessageRef, String),
    /// `send_file`.
    SendFile(ConvKey, PathBuf, bool),
    /// `new_thread`.
    NewThread(ConvKey, String),
    /// `fetch`.
    Fetch(String, PathBuf),
    /// `transcript`.
    Transcript(String),
}

struct Failure {
    ok_left: usize,
    error: ChannelError,
}

struct State {
    next_id: i64,
    next_thread: i64,
    gone: BTreeSet<ConvKey>,
    messages: Vec<Delivered>,
    calls: Vec<Call>,
    failure: Option<Failure>,
    transcript: Option<String>,
    fetch_bytes: Vec<u8>,
    chunk_limit: usize,
    name: Option<String>,
    events: Option<mpsc::UnboundedSender<Inbound>>,
}

/// The fake channel. Clone-free: share it with an `Arc`.
pub struct FakeChannel {
    owner: ConvKey,
    reactions: Option<ReactionSet>,
    state: Mutex<State>,
    queue: Mutex<Option<mpsc::UnboundedReceiver<Inbound>>>,
}

impl FakeChannel {
    /// A fake whose owner conversation is `owner`; it has no reactions and a chunk limit of 3,800 code points.
    #[must_use]
    pub fn new(owner: ConvKey) -> Self {
        let (tx, rx) = mpsc::unbounded_channel();
        Self {
            owner,
            reactions: None,
            state: Mutex::new(State {
                next_id: 1,
                next_thread: 100,
                gone: BTreeSet::new(),
                messages: Vec::new(),
                calls: Vec::new(),
                failure: None,
                transcript: None,
                fetch_bytes: b"fake file".to_vec(),
                chunk_limit: 3800,
                name: Some("fake_bot".to_owned()),
                events: Some(tx),
            }),
            queue: Mutex::new(Some(rx)),
        }
    }

    /// With a reaction set (`reaction_set()` returns it).
    #[must_use]
    pub fn with_reactions(mut self, set: ReactionSet) -> Self {
        self.reactions = Some(set);
        self
    }

    /// With a different chunk limit, in code points.
    #[must_use]
    pub fn with_chunk_limit(self, limit: usize) -> Self {
        self.st().chunk_limit = limit.max(1);
        self
    }

    fn st(&self) -> MutexGuard<'_, State> {
        self.state.lock().unwrap_or_else(PoisonError::into_inner)
    }

    /// The chunk limit of `send_chunked`.
    #[must_use]
    pub fn chunk_limit(&self) -> usize {
        self.st().chunk_limit
    }

    /// Every call so far, in order.
    #[must_use]
    pub fn calls(&self) -> Vec<Call> {
        self.st().calls.clone()
    }

    /// The live messages of a conversation, oldest first.
    #[must_use]
    pub fn delivered(&self, to: &ConvKey) -> Vec<Delivered> {
        self.st()
            .messages
            .iter()
            .filter(|m| m.at.conv == *to)
            .cloned()
            .collect()
    }

    /// After `ok_sends` more successful sends (chunks, exact, choices, files), the next send fails with `error`;
    /// later sends succeed again.
    pub fn script_failure(&self, ok_sends: usize, error: ChannelError) {
        self.st().failure = Some(Failure {
            ok_left: ok_sends,
            error,
        });
    }

    /// The thread no longer exists: sends to it are `Refused` ("target gone").
    pub fn delete_thread(&self, key: &ConvKey) {
        self.st().gone.insert(*key);
    }

    /// What `transcript` answers (default `None`).
    pub fn script_transcript(&self, text: Option<String>) {
        self.st().transcript = text;
    }

    /// What `fetch` writes.
    pub fn script_fetch(&self, bytes: Vec<u8>) {
        self.st().fetch_bytes = bytes;
    }

    /// Sets the name `self_name` answers.
    pub fn set_name(&self, name: Option<String>) {
        self.st().name = name;
    }

    /// Queues an event for `run` to deliver (a no-op once `run` has ended).
    pub fn feed(&self, ev: Inbound) {
        if let Some(tx) = &self.st().events {
            let _ = tx.send(ev);
        }
    }

    /// Queues a tap on a button of `on`: a [`ButtonPress`] with the message's text as it is now.
    pub fn feed_press(&self, on: &MessageRef, choice: &str, from_owner: bool) {
        let shown = self
            .st()
            .messages
            .iter()
            .find(|m| m.at == *on)
            .map(|m| Shown {
                text: m.text.clone(),
                token: m
                    .kept
                    .clone()
                    .unwrap_or_else(|| FormatToken::from_native("[]")),
            });
        let edited = self.st().messages.iter().any(|m| m.at == *on && m.edited);
        self.feed(Inbound::Press(ButtonPress {
            id: PressId::from_native(format!("press-{}", on.id)),
            from_owner,
            conv_kind: ConvKind::Direct,
            choice: crate::ids::ChoiceId(choice.to_owned()),
            on: Some(*on),
            shown,
            edited,
        }));
    }

    fn check(&self, to: &ConvKey, method: &str) -> Result<(), ChannelError> {
        let mut st = self.st();
        if st.gone.contains(to) {
            return Err(ChannelError::new(
                ErrorKind::Refused,
                method,
                "Bad Request: message thread not found",
            ));
        }
        let fire = match &mut st.failure {
            Some(f) if f.ok_left == 0 => true,
            Some(f) => {
                f.ok_left -= 1;
                false
            }
            None => false,
        };
        match st.failure.take() {
            Some(f) if fire => Err(f.error),
            other => {
                st.failure = other;
                Ok(())
            }
        }
    }

    fn put(
        &self,
        to: &ConvKey,
        text: String,
        rows: Vec<Vec<Choice>>,
        file: Option<DeliveredFile>,
    ) -> Sent {
        let mut st = self.st();
        let id = MessageId::from_native(st.next_id);
        st.next_id += 1;
        let at = MessageRef { conv: *to, id };
        st.messages.push(Delivered {
            at,
            text: text.clone(),
            rows,
            file,
            edited: false,
            kept: None,
        });
        Sent { at, text }
    }

    fn record(&self, call: Call) {
        self.st().calls.push(call);
    }
}

/// `split_markdown`'s job for the fake: strip, drop empties, cut at `limit` code points, at a line break when one
/// is in the window.
fn split(text: &str, limit: usize) -> Vec<String> {
    let mut out = Vec::new();
    let mut rest: Vec<char> = text.trim().chars().collect();
    while !rest.is_empty() {
        let take = if rest.len() <= limit {
            rest.len()
        } else {
            rest[..limit]
                .iter()
                .rposition(|&c| c == '\n')
                .filter(|&i| i > 0)
                .unwrap_or(limit)
        };
        let chunk: String = rest[..take].iter().collect();
        rest.drain(..take);
        let chunk = chunk.trim();
        if !chunk.is_empty() {
            out.push(chunk.to_owned());
        }
        while rest.first().is_some_and(|c| c.is_whitespace()) {
            rest.remove(0);
        }
    }
    out
}

fn plain_of(content: &Content) -> String {
    match content {
        Content::Markdown { text, .. } | Content::Plain(text) => text.clone(),
        Content::Card { fallback, .. } => fallback.clone(),
    }
}

impl Channel for FakeChannel {
    fn id(&self) -> ChannelId {
        ChannelId("fake")
    }

    fn self_name(&self) -> Option<String> {
        self.st().name.clone()
    }

    fn owner_conversation(&self) -> ConvKey {
        self.owner
    }

    fn reaction_set(&self) -> Option<&ReactionSet> {
        self.reactions.as_ref()
    }

    fn run<'a>(&'a self, inbox: Arc<dyn Inbox>, stop: Cancel) -> Fut<'a, Result<(), ChannelError>> {
        Box::pin(async move {
            let rx = self
                .queue
                .lock()
                .unwrap_or_else(PoisonError::into_inner)
                .take();
            let Some(mut rx) = rx else {
                return Err(ChannelError::new(
                    ErrorKind::Other,
                    "run",
                    "already running",
                ));
            };
            let commands: Vec<String> = inbox.commands().into_iter().map(|c| c.command).collect();
            self.record(Call::Connected(commands));
            loop {
                tokio::select! {
                    () = stop.cancelled() => break,
                    ev = rx.recv() => match ev {
                        Some(ev) => inbox.on_event(ev).await,
                        None => break,
                    },
                }
            }
            // Events that arrive after the end are dropped, not queued for ever.
            self.st().events = None;
            Ok(())
        })
    }

    fn send_chunked<'a>(
        &'a self,
        to: &'a ConvKey,
        content: Content,
    ) -> Fut<'a, Result<Vec<Sent>, SendFailed>> {
        Box::pin(async move {
            self.record(Call::SendChunked(*to, content.clone()));
            let limit = self.chunk_limit();
            let mut sent = Vec::new();
            for chunk in split(&plain_of(&content), limit) {
                if let Err(error) = self.check(to, "sendMessage") {
                    return Err(SendFailed { sent, error });
                }
                sent.push(self.put(to, chunk, Vec::new(), None));
            }
            Ok(sent)
        })
    }

    fn send_exact<'a>(
        &'a self,
        to: &'a ConvKey,
        text: &'a str,
    ) -> Fut<'a, Result<Sent, ChannelError>> {
        Box::pin(async move {
            self.record(Call::SendExact(*to, text.to_owned()));
            self.check(to, "sendMessage")?;
            Ok(self.put(to, text.to_owned(), Vec::new(), None))
        })
    }

    fn send_choices<'a>(
        &'a self,
        to: &'a ConvKey,
        content: Content,
        rows: &'a [Vec<Choice>],
    ) -> Fut<'a, Result<Sent, ChannelError>> {
        Box::pin(async move {
            self.record(Call::SendChoices(*to, content.clone(), rows.to_vec()));
            self.check(to, "sendMessage")?;
            Ok(self.put(to, plain_of(&content), rows.to_vec(), None))
        })
    }

    fn edit<'a>(
        &'a self,
        at: &'a MessageRef,
        text: &'a str,
        keep: Option<&'a FormatToken>,
    ) -> Fut<'a, Result<(), ChannelError>> {
        Box::pin(async move {
            self.record(Call::Edit(*at, text.to_owned(), keep.cloned()));
            let mut st = self.st();
            match st.messages.iter_mut().find(|m| m.at == *at) {
                Some(m) => {
                    m.text = text.to_owned();
                    m.rows.clear();
                    m.edited = true;
                    m.kept = keep.cloned();
                    Ok(())
                }
                None => Err(ChannelError::new(
                    ErrorKind::Refused,
                    "editMessageText",
                    "Bad Request: message to edit not found",
                )),
            }
        })
    }

    fn delete<'a>(&'a self, at: &'a MessageRef) -> Fut<'a, Result<(), ChannelError>> {
        Box::pin(async move {
            self.record(Call::Delete(*at));
            let mut st = self.st();
            let before = st.messages.len();
            st.messages.retain(|m| m.at != *at);
            if st.messages.len() == before {
                return Err(ChannelError::new(
                    ErrorKind::Refused,
                    "deleteMessage",
                    "Bad Request: message to delete not found",
                ));
            }
            Ok(())
        })
    }

    fn answer_press<'a>(
        &'a self,
        press: &'a PressId,
        text: Option<&'a str>,
    ) -> Fut<'a, Result<(), ChannelError>> {
        Box::pin(async move {
            self.record(Call::AnswerPress(press.clone(), text.map(str::to_owned)));
            Ok(())
        })
    }

    fn typing<'a>(&'a self, to: &'a ConvKey) -> Fut<'a, Result<(), ChannelError>> {
        Box::pin(async move {
            self.record(Call::Typing(*to));
            Ok(())
        })
    }

    fn react<'a>(
        &'a self,
        at: &'a MessageRef,
        emoji: &'a str,
    ) -> Fut<'a, Result<(), ChannelError>> {
        Box::pin(async move {
            self.record(Call::React(*at, emoji.to_owned()));
            Ok(())
        })
    }

    fn send_file<'a>(
        &'a self,
        to: &'a ConvKey,
        path: &'a Path,
        as_photo: bool,
    ) -> Fut<'a, Result<(), ChannelError>> {
        Box::pin(async move {
            self.record(Call::SendFile(*to, path.to_path_buf(), as_photo));
            self.check(
                to,
                if as_photo {
                    "sendPhoto"
                } else {
                    "sendDocument"
                },
            )?;
            let io = |e: std::io::Error| {
                ChannelError::new(ErrorKind::Other, "sendDocument", e.to_string())
            };
            let len = std::fs::metadata(path).map_err(io)?.len();
            let name = path
                .file_name()
                .map_or_else(String::new, |n| n.to_string_lossy().into_owned());
            self.put(
                to,
                String::new(),
                Vec::new(),
                Some(DeliveredFile {
                    name,
                    as_photo,
                    len,
                }),
            );
            Ok(())
        })
    }

    fn new_thread<'a>(
        &'a self,
        chat: &'a ConvKey,
        title: &'a str,
    ) -> Fut<'a, Result<ConvKey, ChannelError>> {
        Box::pin(async move {
            self.record(Call::NewThread(*chat, title.to_owned()));
            let mut st = self.st();
            let thread = st.next_thread;
            st.next_thread += 1;
            Ok(ConvKey::from_native(chat.native().0, thread))
        })
    }

    fn fetch<'a>(&'a self, a: &'a Attachment, dest: &'a Path) -> Fut<'a, Result<(), ChannelError>> {
        Box::pin(async move {
            self.record(Call::Fetch(
                a.handle.native().to_owned(),
                dest.to_path_buf(),
            ));
            if a.handle.native().is_empty() {
                return Err(ChannelError::new(ErrorKind::Other, "getFile", "no file id"));
            }
            let io =
                |e: std::io::Error| ChannelError::new(ErrorKind::Other, "download", e.to_string());
            if let Some(parent) = dest.parent() {
                std::fs::create_dir_all(parent).map_err(io)?;
            }
            let bytes = self.st().fetch_bytes.clone();
            std::fs::write(dest, bytes).map_err(io)
        })
    }

    fn transcript<'a>(
        &'a self,
        _at: &'a TranscriptCtx,
        a: &'a Attachment,
    ) -> Fut<'a, Option<String>> {
        Box::pin(async move {
            self.record(Call::Transcript(a.handle.native().to_owned()));
            self.st().transcript.clone()
        })
    }
}

/// An [`Inbox`] that keeps what it is given, for tests: `next` waits for an event.
#[derive(Default)]
pub struct EventLog {
    events: Mutex<VecDeque<Inbound>>,
    commands: Vec<crate::ids::BotCommand>,
    wake: tokio::sync::Notify,
}

impl EventLog {
    /// An empty log that announces `commands`.
    #[must_use]
    pub fn new(commands: Vec<crate::ids::BotCommand>) -> Self {
        Self {
            events: Mutex::new(VecDeque::new()),
            commands,
            wake: tokio::sync::Notify::new(),
        }
    }

    /// The next event, waiting up to two seconds; `None` if none came.
    pub async fn next(&self) -> Option<Inbound> {
        let deadline = tokio::time::Instant::now() + std::time::Duration::from_secs(2);
        loop {
            let notified = self.wake.notified();
            if let Some(ev) = self
                .events
                .lock()
                .unwrap_or_else(PoisonError::into_inner)
                .pop_front()
            {
                return Some(ev);
            }
            if tokio::time::timeout_at(deadline, notified).await.is_err() {
                return self
                    .events
                    .lock()
                    .unwrap_or_else(PoisonError::into_inner)
                    .pop_front();
            }
        }
    }
}

impl Inbox for EventLog {
    fn on_event<'a>(&'a self, ev: Inbound) -> Fut<'a, ()> {
        Box::pin(async move {
            self.events
                .lock()
                .unwrap_or_else(PoisonError::into_inner)
                .push_back(ev);
            self.wake.notify_one();
        })
    }

    fn commands(&self) -> Vec<crate::ids::BotCommand> {
        self.commands.clone()
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn split_strips_drops_empties_and_cuts_at_lines() {
        assert!(split("  \n ", 10).is_empty());
        assert_eq!(split(" hi ", 10), vec!["hi"]);
        assert_eq!(split("aaaa\nbbbb\ncccc", 9), vec!["aaaa", "bbbb\ncccc"]);
        assert_eq!(split("abcdefghij", 4), vec!["abcd", "efgh", "ij"]);
    }
}
