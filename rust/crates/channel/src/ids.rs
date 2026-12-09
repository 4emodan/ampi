//! Opaque ids (S16, section 19.3): a conversation, a message, a button press, a choice.
//!
//! [`ConvKey`] and [`MessageId`] are **opaque to bot logic**: it compares, hashes, stores and prints them, and
//! never does arithmetic on them or tests their sign (Python's `chat_id < 0` is a Telegram convention, `bot.py:1015,
//! 1019, 1044`; the neutral layer has [`crate::ConvKind`] instead). They are built and read only by a channel and
//! by that channel's id conversion (`channel_telegram::ids`), through [`ConvKey::from_native`] and
//! [`ConvKey::native`], whose names say so. This stage keeps Python's schema (S16, 19.7), so the native form is
//! the pair of integers Telegram uses; a later channel maps its own ids into integers (19.7, option 2).

use std::fmt;

/// A conversation: the chat and, inside it, a thread (a Telegram forum topic). Thread 0 is the main conversation
/// of the chat. Python's `Key = (chat_id, thread_id)` (`bot.py:191`).
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, PartialOrd, Ord)]
pub struct ConvKey {
    chat: i64,
    thread: i64,
}

impl ConvKey {
    /// Built by a channel (or its id conversion) from its own ids; bot logic never calls this.
    #[must_use]
    pub const fn from_native(chat: i64, thread: i64) -> Self {
        Self { chat, thread }
    }

    /// The ids a channel built this key from; for that channel's id conversion only.
    #[must_use]
    pub const fn native(&self) -> (i64, i64) {
        (self.chat, self.thread)
    }

    /// Whether this is the main conversation of its chat (no thread): `thread_id == 0`.
    #[must_use]
    pub const fn is_main(&self) -> bool {
        self.thread == 0
    }

    /// The `topic-N` name of a thread (the suffix of chat-log directories, `chatlog.py:23`, and the thread of the
    /// daemon's topic scope); `None` for the main conversation.
    #[must_use]
    pub fn thread_label(&self) -> Option<String> {
        if self.thread == 0 {
            None
        } else {
            Some(format!("topic-{}", self.thread))
        }
    }

    /// The main conversation of the same chat (what `fallback_main` falls back to).
    #[must_use]
    pub(crate) const fn main_of(&self) -> Self {
        Self {
            chat: self.chat,
            thread: 0,
        }
    }
}

impl fmt::Display for ConvKey {
    /// `chat` for the main conversation, `chat/thread` for a thread; for logs.
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        if self.thread == 0 {
            write!(f, "{}", self.chat)
        } else {
            write!(f, "{}/{}", self.chat, self.thread)
        }
    }
}

/// A message inside a conversation (Telegram's `message_id`).
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash, PartialOrd, Ord)]
pub struct MessageId(i64);

impl MessageId {
    /// Built by a channel from its own id.
    #[must_use]
    pub const fn from_native(id: i64) -> Self {
        Self(id)
    }

    /// The id a channel built this from.
    #[must_use]
    pub const fn native(&self) -> i64 {
        self.0
    }
}

impl fmt::Display for MessageId {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{}", self.0)
    }
}

/// A message in a conversation: where it is and which it is.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub struct MessageRef {
    /// The conversation. For a message an owner's tap came from this is the chat's main conversation (Python
    /// compares only the chat id there, `approvals.py:277`).
    pub conv: ConvKey,
    /// The message.
    pub id: MessageId,
}

/// Which channel: `"telegram"`.
#[derive(Clone, Copy, Debug, PartialEq, Eq, Hash)]
pub struct ChannelId(pub &'static str);

/// What identifies a button press so that it can be answered (Telegram's `callback_query.id`).
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub struct PressId(String);

impl PressId {
    /// Built by a channel.
    #[must_use]
    pub fn from_native(id: impl Into<String>) -> Self {
        Self(id.into())
    }

    /// The channel's own text of the id.
    #[must_use]
    pub fn native(&self) -> &str {
        &self.0
    }
}

/// The id of a button, an opaque string **owned by bot logic** (S16, 19.5: `ap:{id}:{nonce}:{y|n|a|x<key>}` and the
/// other families). A channel passes it through untouched and has no length check: Python has none either (an
/// over-long id is a 400 that becomes the "couldn't be shown" notice, `approvals.py:213-217`).
#[derive(Clone, Debug, PartialEq, Eq, Hash)]
pub struct ChoiceId(pub String);

/// One button: its id and the text on it.
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct Choice {
    /// What comes back in [`crate::ButtonPress::choice`].
    pub id: ChoiceId,
    /// The label (Python cuts approval labels to 40 characters itself, `approvals.py:60`).
    pub label: String,
}

impl Choice {
    /// A button.
    #[must_use]
    pub fn new(id: impl Into<String>, label: impl Into<String>) -> Self {
        Self {
            id: ChoiceId(id.into()),
            label: label.into(),
        }
    }
}

/// A command the bot announces (`setMyCommands`, `bot.py:60-76`).
#[derive(Clone, Debug, PartialEq, Eq)]
pub struct BotCommand {
    /// Without the slash.
    pub command: String,
    /// What it does.
    pub description: String,
}

/// How a store reads and writes ids in today's columns (S16, 19.7: stage 2 keeps the Python schema). A channel
/// supplies one; bot logic and the store never look inside a [`ConvKey`] or a [`MessageId`] themselves. The same
/// conversion builds the daemon's `scope` strings (`topic:{profile}/{place}/{thread}`, the thread being the second
/// column) and the `settings` keys that embed ids (`protected:{chat}:{thread|*}`, `topic-title:..`, `react:..`).
pub trait ColumnCodec: Send + Sync {
    /// `(chat_id, thread_id)` columns of a conversation.
    fn conv_to_columns(&self, key: &ConvKey) -> (i64, i64);
    /// The conversation of a pair of columns.
    fn conv_from_columns(&self, chat: i64, thread: i64) -> ConvKey;
    /// The `message_id` column of a message.
    fn message_to_column(&self, id: &MessageId) -> i64;
    /// The message of a `message_id` column.
    fn message_of_column(&self, v: i64) -> MessageId;
}
